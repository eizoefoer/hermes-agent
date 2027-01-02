from argparse import Namespace
from datetime import timedelta
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from hermes_cli import factory_review, private_preview
from tests.cli.test_factory_budget import NOW, receipt
from tests.cli.test_factory_join import _generated_join, _snapshot, join
from tests.cli.test_factory_outcome import _BATCH, _IMAGE, _INITIAL, _digest, _encode, _fixture


FIRST = "test_example.ExampleTests.test_first"
SECOND = "test_example.ExampleTests.test_second"


def _transcript(*, failed, failed_case=SECOND):
    lines = []
    for name, case in (("test_first", FIRST), ("test_second", SECOND)):
        result = "FAIL" if failed and case == failed_case else "ok"
        lines.append(f"{name} ({case}) ... {result}")
    lines.append("")
    if failed:
        name = failed_case.rsplit(".", 1)[1]
        lines += ["=" * 70, f"FAIL: {name} ({failed_case})", "-" * 70,
                  "AssertionError: synthetic failure", ""]
    lines += ["-" * 70, "Ran 2 tests in 0.001s", "",
              "FAILED (failures=1)" if failed else "OK", ""]
    return "\n".join(lines).encode()


def _local_inspections(files, scenario):
    for slot in ("left", "right"):
        if scenario == "one_worker" and slot == "right":
            continue
        directory = f"generation/{slot}"
        prompt = files[f"{directory}/prompt.txt"].decode()
        if scenario == "wrong_prompt" and slot == "left":
            prompt = "A different synthetic prompt."
        args = [
            "-i", "PATH=/usr/bin:/bin", "HOME=/tmp",
            "LD_LIBRARY_PATH=/opt/llama-b12552:/opt/debian/usr/lib/aarch64-linux-gnu",
            "/opt/llama-b12552/llama-completion", "-m", "/opt/qwen-model.gguf",
            "-p", prompt, "-n", "192", "-c", "2048", "-t", "2", "--temp", "0",
            "--single-turn", "--no-display-prompt", "--simple-io",
        ]
        for kind in ("inspect", "after"):
            path = f"{directory}/generation.{kind}.json"
            inspected, = json.loads(files[path])
            inspected.update(
                Path="/usr/bin/env", Args=args, Mounts=[],
                Config=dict(Image=_IMAGE, Entrypoint=["/usr/bin/env"], User="65534:65534", Cmd=args),
                NetworkSettings=dict(Networks={"none": {}}),
            )
            inspected["HostConfig"].update(
                ReadonlyRootfs=True, PidMode="", IpcMode="private", CapDrop=["ALL"],
                CapAdd=None, Binds=None, Mounts=None, VolumesFrom=None, Devices=[], DeviceRequests=None,
                Privileged=False, SecurityOpt=["no-new-privileges"], Memory=2**31,
                NanoCpus=2_000_000_000, PidsLimit=32,
                Tmpfs={"/tmp": "rw,nosuid,nodev,noexec,size=64m"},
            )
            if scenario == "host_mount" and slot == "right" and kind == "after":
                inspected["Mounts"] = [
                    dict(Type="bind", Source="/synthetic/shared", Destination="/shared", RW=False),
                ]
            files[path] = _encode([inspected])


def _worker_apps(files, *, fence_right=True):
    initial_batch = json.loads(files[_INITIAL])
    batch = json.loads(files[_BATCH])
    sources = {}
    apps = {}
    for arm in json.loads(files["plan"])["arms"]:
        slot, name = arm["slot"], arm["path"]
        directory = f"generation/{slot}"
        sources[name] = arm["source"].encode()
        output = files[f"{directory}/generation.stdout"]
        apps[name] = sources[name] + b"\n\n" + output
        if slot == "right" and fence_right:
            # Preserve the producer's fenced response and runtime suffix in the evidence.
            output = b"```python\n" + output + b"```\n [end of text]\n\n\n"
            files[f"{directory}/generation.stdout"] = output
            worker = json.loads(files[f"{directory}/result.json"])
            worker["output_sha256"] = _digest(output)
            files[f"{directory}/result.json"] = _encode(worker)
            initial_batch["jobs"][slot]["value"] = worker
            batch["jobs"][slot]["value"] = worker
    files[_INITIAL] = _encode(initial_batch)
    batch["initial_sha256"] = _digest(files[_INITIAL])
    files[_BATCH] = _encode(batch)
    return sources, apps


@pytest.fixture
def command(tmp_path, request):
    files = _fixture()
    scenario = getattr(request, "param", "")
    continuity = scenario.startswith("continuity")
    first_join = _generated_join(request.getfixturevalue("join")) if continuity else None
    if scenario:
        _local_inspections(files, scenario)
    unchanged_suite = b"# synthetic frozen suite\n"
    apps = {"left.py": b"# original left\n", "right.py": b"# original right\n",
            "test_example.py": unchanged_suite}
    context = apps
    if scenario.startswith("worker_files") or continuity:
        context, apps = _worker_apps(files, fence_right=not continuity)
        context["test_example.py"] = apps["test_example.py"] = unchanged_suite
        for slot in ("left", "right"):
            if scenario == f"worker_files_mismatch_{slot}":
                apps[f"{slot}.py"] += b"# independent change\n"
        corrected = {**apps, "left.py": apps["left.py"].replace(b"return 0", b"return 2")}
    else:
        corrected = {**apps, "left.py": b"# corrected left\n"}
    workers = {}
    for slot in ("left", "right"):
        inspected = json.loads(files[f"generation/{slot}/generation.after.json"])[0]
        generated = json.loads(files[f"generation/{slot}/result.json"])
        workers[slot] = dict(
            container=inspected["Id"], image=inspected["Image"],
            output_sha256=generated["output_sha256"], seconds=generated["seconds"],
            **{name: inspected["State"][name] for name in ("StartedAt", "FinishedAt", "ExitCode")},
        )
    files["workers.json"] = _encode({"jobs": workers})
    files.update({f"app/{name}": content for name, content in apps.items()})
    files.update({f"correction/app/{name}": content for name, content in corrected.items()})
    files.update({
        "join/joined.patch": b"synthetic original patch\n",
        "correction/join/joined.patch": b"synthetic corrected patch\n",
        "correction/brief.json": _encode({"instruction": "Correct the left output."}),
        "frozen.sha256": f"{_digest(unchanged_suite)}  fixture/seed/test_example.py\n".encode(),
        "initial-tests.log": _transcript(failed=True),
        "initial-tests.exit": b"1\n",
        "tests.log": _transcript(failed=False),
        "tests.exit": b"0\n",
    })
    offline = dict(candidate_executed=False, tests_executed=False)
    joined = dict(
        task_id="synthetic-task", base="b" * 40, brief_sha256="c" * 64,
        generation_batch_sha256=_digest(files[_BATCH]),
        context_files_sha256={name: _digest(content) for name, content in context.items()},
        assignments={"left": ["left.py"], "right": ["right.py"]},
        review_plan={"tests": {"selected": ["test_example.py"], "full_suite": False, "unmapped": []}},
        patch_sha256=_digest(files["join/joined.patch"]), state="review_required",
        live_dispatch_authorized=False, **offline,
    )
    if first_join:
        files.update({f"join/{path.name}": path.read_bytes() for path in (first_join.run / "join").iterdir()})
        joined = json.loads(files["join/result.json"])
        joined["review_plan"]["tests"]["selected"] = ["test_example.py"]
        files["join/result.json"] = json.dumps(joined, separators=(",", ":")).encode()
        if scenario == "continuity_different_tree":
            joined["tree"] = "9" * 40
    files["joined.json"] = _encode(joined)
    files["correction/joined.json"] = _encode(dict(
        joined, patch_sha256=_digest(files["correction/join/joined.patch"]),
        brief_sha256=_digest(files["correction/brief.json"]),
    ))
    original_refs = ["plan", "joined.json", "join/joined.patch", *(f"app/{name}" for name in apps),
                     *(f"generation/{slot}/generation.stdout" for slot in joined["assignments"])]
    files["initial-review.json"] = _encode(dict(
        sha256={name: _digest(files[name]) for name in original_refs}, **offline,
    ))
    files["source-review.json"] = _encode(dict(
        verdict="advisory_static_source_pass", issues=[], approval_authority=False,
        live_dispatch_authorized=False, patch_sha256=_digest(files["correction/join/joined.patch"]),
        app_sha256={name: _digest(content) for name, content in corrected.items()},
    ))

    manifest = "".join(f"{_digest(content)}  {name}\n" for name, content in sorted(files.items()))
    files["verified-inputs.sha256"] = manifest.encode()
    run = tmp_path / "run"
    for name, content in files.items():
        path = run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    state_dir = first_join.state_dir if first_join else tmp_path / "state"
    if not first_join:
        state_dir.mkdir(mode=0o700)
    return Namespace(
        action="review", run=run, state_dir=state_dir,
        manifest_sha256=_digest(files["verified-inputs.sha256"]), quota=None,
        quota_sha256=None, previous_quota=None, expect_sha256=None,
    )


def _run(command, action="review", *, now=NOW, **overrides):
    return factory_review.run(Namespace(**dict(vars(command), action=action, **overrides)), now=now)


def test_review_priority_and_rollback_require_the_current_receipt(command):
    reviewed = _run(command)
    original_sha256 = reviewed["receipt_sha256"]
    assert reviewed["phase"] == "review_required"
    assert reviewed["live_dispatch_authorized"] is False
    assert reviewed["order"] == [FIRST, SECOND]
    assert _run(command)["receipt_sha256"] == original_sha256

    with pytest.raises(ValueError):
        _run(command, "prioritize")
    prioritized = _run(command, "prioritize", expect_sha256=original_sha256)
    assert prioritized["phase"] == "prioritized"
    assert prioritized["order"] == [SECOND, FIRST]
    assert prioritized["receipt_sha256"] != original_sha256

    with pytest.raises(ValueError):
        _run(command, "rollback", expect_sha256=original_sha256)
    status = _run(command, "status", expect_sha256=prioritized["receipt_sha256"])
    assert status["order"] == prioritized["order"]
    rolled_back = _run(command, "rollback", expect_sha256=prioritized["receipt_sha256"])
    assert rolled_back["phase"] == "rolled_back"
    assert rolled_back["order"] == reviewed["order"]
    status = _run(command, "status", expect_sha256=rolled_back["receipt_sha256"])
    assert status["order"] == reviewed["order"]


def test_quota_rollover_resumes_waiting_review_only_once(command, tmp_path):
    previous_at = NOW - timedelta(minutes=10)
    previous_quota = tmp_path / "blocking.json"
    blocking = _encode(receipt(
        sample=previous_at, account_id="test-account", five_hour=100, five_hour_reset=int(NOW.timestamp()) - 60,
    ))
    previous_quota.write_bytes(blocking)
    waiting = _run(command, now=previous_at, quota=previous_quota, quota_sha256=_digest(blocking))
    assert waiting["phase"] == "waiting_for_capacity"
    assert waiting["order"] == []

    quota = tmp_path / "recovered.json"
    recovered = _encode(receipt(account_id="test-account"))
    quota.write_bytes(recovered)
    resume = dict(quota=quota, quota_sha256=_digest(recovered), previous_quota=previous_quota)
    with pytest.raises(ValueError):
        _run(command, "resume", **resume)
    previous_quota.write_bytes(blocking + b"\n")
    with pytest.raises(ValueError):
        _run(command, "resume", expect_sha256=waiting["receipt_sha256"], **resume)
    previous_quota.write_bytes(blocking)
    resumed = _run(command, "resume", expect_sha256=waiting["receipt_sha256"], **resume)
    assert resumed["phase"] == "review_required"
    assert resumed["order"] == [FIRST, SECOND]

    for pin in (waiting["receipt_sha256"], resumed["receipt_sha256"]):
        with pytest.raises(ValueError):
            _run(command, "resume", expect_sha256=pin, **resume)
    status = _run(command, "status", expect_sha256=resumed["receipt_sha256"])
    assert status["phase"] == "review_required"


def test_rejects_a_wrong_manifest_pin_and_tampered_pinned_evidence(command):
    with pytest.raises(ValueError):
        _run(command, manifest_sha256="0" * 64)
    reviewed = _run(command)
    transcript = command.run / "tests.log"
    transcript.write_bytes(transcript.read_bytes() + b"\n")
    with pytest.raises(ValueError):
        _run(command, "prioritize", expect_sha256=reviewed["receipt_sha256"])


def test_unpinned_replay_cannot_bless_a_forged_phase(command):
    _run(command)
    target, = command.state_dir.iterdir()
    forged = dict(json.loads(target.read_bytes()), phase="prioritized")
    target.write_bytes(factory_review._encode(forged))
    with pytest.raises(ValueError):
        _run(command)
    assert target.read_bytes() == factory_review._encode(forged)


def test_inspection_drift_is_detected_even_for_unsealed_fields(command):
    reviewed = _run(command)
    inspection = command.run / "generation/left/generation.after.json"
    inspection.write_bytes(inspection.read_bytes() + b"\n")
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=reviewed["receipt_sha256"])
    with pytest.raises(ValueError):
        _run(command)


@pytest.mark.parametrize("command", ["valid"], indirect=True)
def test_pinned_status_reports_local_execution_without_changing_the_review(command):
    reviewed = _run(command)
    target, = command.state_dir.iterdir()
    stored_review = target.read_bytes()
    pin = reviewed["receipt_sha256"]
    status = _run(command, "status", expect_sha256=pin, local_image_sha256=_IMAGE.removeprefix("sha256:"))
    legacy_status = _run(command, "status", expect_sha256=pin)
    rendered = json.dumps(status)
    execution = status.pop("local_execution")
    assert status == legacy_status == reviewed
    assert set(execution) == {"left", "right"}
    assert target.read_bytes() == stored_review
    for slot, worker in execution.items():
        prompt = (command.run / f"generation/{slot}/prompt.txt").read_bytes()
        assert worker["route"] == "offline_container"
        assert worker["image"] == _IMAGE
        assert worker["model_path"] == "/opt/qwen-model.gguf"
        assert worker["prompt_sha256"] == _digest(prompt)
        assert json.dumps(prompt.decode())[1:-1] not in rendered


@pytest.mark.parametrize("command", ["wrong_prompt", "host_mount", "one_worker"], indirect=True)
def test_pinned_status_rejects_inconsistent_worker_evidence(command):
    reviewed = _run(command)
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=reviewed["receipt_sha256"],
             local_image_sha256=_IMAGE.removeprefix("sha256:"))


@pytest.mark.parametrize("command", ["valid"], indirect=True)
def test_local_execution_requires_read_only_status_with_the_current_review_pin_and_image(command):
    reviewed = _run(command)
    pin = reviewed["receipt_sha256"]
    options = dict(local_image_sha256=_IMAGE.removeprefix("sha256:"))
    with pytest.raises(ValueError):
        _run(command, "status", **options)
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, local_image_sha256="f" * 64)
    with pytest.raises(ValueError):
        _run(command, "prioritize", expect_sha256=pin, **options)
    assert _run(command, "status", expect_sha256=pin) == reviewed
    prioritized = _run(command, "prioritize", expect_sha256=pin)
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, **options)
    current = _run(command, "status", expect_sha256=prioritized["receipt_sha256"], **options)
    assert current["receipt_sha256"] == prioritized["receipt_sha256"]
    assert set(current["local_execution"]) == {"left", "right"}


@pytest.mark.parametrize("command", ["worker_files"], indirect=True)
def test_strict_worker_files_cover_both_workers_without_changing_the_receipt(command, tmp_path):
    reviewed = _run(command, require_worker_files=True)
    pin = reviewed["receipt_sha256"]
    target, = command.state_dir.iterdir()
    stored_review = target.read_bytes()
    evidence = {
        slot: {
            "initial_sha256": _digest((command.run / f"app/{slot}.py").read_bytes()),
            "corrected_sha256": _digest((command.run / f"correction/app/{slot}.py").read_bytes()),
            "retained": slot == "right",
        }
        for slot in ("left", "right")
    }
    assert reviewed.pop("worker_files") == evidence
    assert reviewed["comparison"]["changed_slot"] == "left"
    assert reviewed["comparison"]["corrected_passed"] is True

    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir(mode=0o700)
    assert _run(command, state_dir=legacy_dir) == reviewed
    legacy_receipt, = legacy_dir.iterdir()
    assert legacy_receipt.read_bytes() == stored_review

    status = _run(command, "status", expect_sha256=pin, require_worker_files=True,
                  local_image_sha256=_IMAGE.removeprefix("sha256:"))
    assert status.pop("worker_files") == evidence
    assert set(status.pop("local_execution")) == {"left", "right"}
    assert status == reviewed
    assert target.read_bytes() == stored_review

    with pytest.raises(ValueError):
        _run(command, "prioritize", expect_sha256=pin, require_worker_files=True)
    assert target.read_bytes() == stored_review
    prioritized = _run(command, "prioritize", expect_sha256=pin)
    prioritized_review = target.read_bytes()
    with pytest.raises(ValueError):
        _run(command, "rollback", expect_sha256=prioritized["receipt_sha256"], require_worker_files=True)
    assert target.read_bytes() == prioritized_review


@pytest.mark.parametrize(
    "command", ["valid", "worker_files_mismatch_left", "worker_files_mismatch_right"], indirect=True,
)
def test_strict_worker_files_rejects_unrelated_initial_files_before_writing(command):
    with pytest.raises(ValueError):
        _run(command, require_worker_files=True)
    assert not list(command.state_dir.iterdir())

    legacy_review = _run(command)
    assert legacy_review["comparison"]["corrected_passed"] is True
    target, = command.state_dir.iterdir()
    stored_review = target.read_bytes()
    pin = legacy_review["receipt_sha256"]
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, require_worker_files=True)
    assert target.read_bytes() == stored_review


@pytest.mark.parametrize("command", ["worker_files"], indirect=True)
def test_strict_worker_files_refuses_capacity_holds(command, tmp_path):
    previous_at = NOW - timedelta(minutes=10)
    previous_quota = tmp_path / "blocking.json"
    blocking = _encode(receipt(
        sample=previous_at, account_id="test-account", five_hour=100, five_hour_reset=int(NOW.timestamp()) - 60,
    ))
    previous_quota.write_bytes(blocking)
    hold = dict(now=previous_at, quota=previous_quota, quota_sha256=_digest(blocking))
    with pytest.raises(ValueError):
        _run(command, require_worker_files=True, **hold)
    assert not list(command.state_dir.iterdir())

    waiting = _run(command, **hold)
    assert waiting["phase"] == "waiting_for_capacity"
    target, = command.state_dir.iterdir()
    waiting_review = target.read_bytes()
    pin = waiting["receipt_sha256"]
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, require_worker_files=True)
    assert target.read_bytes() == waiting_review

    quota = tmp_path / "recovered.json"
    recovered = _encode(receipt(account_id="test-account"))
    quota.write_bytes(recovered)
    resume = dict(quota=quota, quota_sha256=_digest(recovered), previous_quota=previous_quota, expect_sha256=pin)
    with pytest.raises(ValueError):
        _run(command, "resume", require_worker_files=True, **resume)
    assert target.read_bytes() == waiting_review
    assert _run(command, "resume", **resume)["phase"] == "review_required"


def _generated_options(command):
    return dict(manifest_sha256=None,
                join_sha256=_digest((command.run / "join/result.json").read_bytes()),
                generation_plan_sha256=_digest((command.run / "plan").read_bytes()))


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
def test_generated_review_pin_checks_rolled_back_correction_without_writing(command):
    generated_options = _generated_options(command)
    generated = _run(command, **generated_options)
    correction = _run(command)
    prioritized = _run(command, "prioritize", expect_sha256=correction["receipt_sha256"])
    rolled_back = _run(command, "rollback", expect_sha256=prioritized["receipt_sha256"])
    pin = rolled_back["receipt_sha256"]
    original = command.run / "joined.json"
    exported = command.run / "join/result.json"
    assert original.read_bytes() != exported.read_bytes()
    assert json.loads(original.read_bytes()) == json.loads(exported.read_bytes())
    before = _snapshot(command.state_dir)

    with pytest.raises(ValueError):
        _run(command, "review", generated_review_sha256=generated["receipt_sha256"])
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, generated_review_sha256="0" * 64)
    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=correction["receipt_sha256"],
             generated_review_sha256=generated["receipt_sha256"])

    status = _run(command, "status", expect_sha256=pin,
                  generated_review_sha256=generated["receipt_sha256"])
    assert status.pop("generated_review") == dict(
        receipt_sha256=generated["receipt_sha256"], join_sha256=generated_options["join_sha256"],
        changed_slot="left", retained_slot="right",
    )
    strict = _run(command, "status", expect_sha256=pin, require_worker_files=True)
    assert status.pop("worker_files") == strict["worker_files"]
    assert status == rolled_back
    assert status["phase"] == "rolled_back"
    assert _snapshot(command.state_dir) == before


@pytest.mark.parametrize("command", ["continuity_different_tree"], indirect=True)
def test_generated_review_pin_rejects_different_original_join_without_writing(command):
    generated_options = _generated_options(command)
    generated = _run(command, **generated_options)
    correction = _run(command)
    pin = correction["receipt_sha256"]
    assert _run(command, "status", expect_sha256=pin) == correction
    assert _run(command, "status", expect_sha256=generated["receipt_sha256"], **generated_options) == generated
    before = _snapshot(command.state_dir)

    with pytest.raises(ValueError):
        _run(command, "status", expect_sha256=pin, generated_review_sha256=generated["receipt_sha256"])
    assert _snapshot(command.state_dir) == before


_PREVIEW_PAGE = b"<!doctype html>\n<title>Synthetic owner preview</title>\n"
_PREVIEW_SHA256 = _digest(_PREVIEW_PAGE)
_BROWSER_LOG = f"Synthetic owner received 200. Exact response SHA-256 {_PREVIEW_SHA256}\n".encode()


def _add_preview_evidence(command, extra=None):
    evidence = {
        "index.html": _PREVIEW_PAGE, "render.exit": b"0\n",
        "browser.exit": b"0\n", "browser.log": _BROWSER_LOG,
        **(extra or {}),
    }
    manifest = command.run / "verified-inputs.sha256"
    entries = {}
    for line in manifest.read_text().splitlines():
        digest, name = line.split("  ", 1)
        entries[name] = digest
    for name, content in evidence.items():
        (command.run / name).write_bytes(content)
        entries[name] = _digest(content)
    pinned_manifest = "".join(f"{digest}  {name}\n" for name, digest in sorted(entries.items())).encode()
    manifest.write_bytes(pinned_manifest)
    command.manifest_sha256 = _digest(pinned_manifest)


@pytest.fixture
def preview_case(command, request):
    _add_preview_evidence(command, getattr(request, "param", {}))
    generated = _run(command, **_generated_options(command))
    current = _run(command)
    options = dict(
        expect_sha256=current["receipt_sha256"], generated_review_sha256=generated["receipt_sha256"],
        local_image_sha256=_IMAGE.removeprefix("sha256:"), page_sha256=_PREVIEW_SHA256,
    )
    brief_pin = json.loads((command.run / "joined.json").read_bytes())["brief_sha256"]
    return current, options, command.state_dir / (brief_pin + ".html")


def _follow_up_inputs(tmp_path, brief):
    private = tmp_path / "owner-inputs"
    private.mkdir(mode=0o700)
    feedback = private / f"{brief}.json"
    draft = dict(
        brief_sha256=brief, request="Please change the example.",
        state="review_required", live_dispatch_authorized=False,
    )
    feedback.write_text(json.dumps(draft, sort_keys=True) + "\n", encoding="utf-8")
    feedback.chmod(0o600)
    instructions = private / "instructions.json"
    instructions.write_bytes(_encode(dict(
        feedback_sha256=_digest(feedback.read_bytes()),
        left="Write one function left that returns 2.",
        right="Write one function right that returns 3.",
    )))
    instructions.chmod(0o600)
    return {"feedback": feedback, "instructions": instructions}


@pytest.fixture
def follow_up_case(preview_case, tmp_path):
    _, options, page = preview_case
    return {**options, **_follow_up_inputs(tmp_path, page.stem)}


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
class TestOwnerPreview:
    @pytest.mark.parametrize("rollback", [False, True])
    def test_stages_exact_private_page_and_replays_without_writing(self, command, preview_case, rollback):
        current, options, page = preview_case
        if rollback:
            prioritized = _run(command, "prioritize", expect_sha256=current["receipt_sha256"])
            current = _run(command, "rollback", expect_sha256=prioritized["receipt_sha256"])
            options["expect_sha256"] = current["receipt_sha256"]
        before = _snapshot(command.state_dir)
        inputs = _snapshot(command.run)

        previous_mask = os.umask(0o277 if rollback else 0o077)
        try:
            result = _run(command, "preview", **options)
        finally:
            os.umask(previous_mask)
        assert result["receipt_sha256"] == current["receipt_sha256"]
        assert result["phase"] == current["phase"]
        assert result["live_dispatch_authorized"] is False
        assert result["preview"]["filename"] == page.name
        assert result["preview"]["sha256"] == _PREVIEW_SHA256
        assert result["preview"]["published"] is False
        assert page.read_bytes() == _PREVIEW_PAGE
        assert stat.S_IMODE(page.stat().st_mode) == 0o600
        staged = _snapshot(command.state_dir)
        assert {path: data for path, data in staged.items() if path.name != page.name} == before
        assert len(staged) == len(before) + 1
        inode = page.stat().st_ino
        directory_mtime = command.state_dir.stat().st_mtime_ns

        assert _run(command, "preview", **options) == result
        assert page.stat().st_ino == inode
        assert command.state_dir.stat().st_mtime_ns == directory_mtime
        assert _snapshot(command.state_dir) == staged
        assert _snapshot(command.run) == inputs

    def test_requires_all_pins_and_reserves_page_pin_for_preview(self, command, preview_case):
        current, options, page = preview_case
        before = _snapshot(command.state_dir)
        for pin in ("manifest_sha256", *options):
            for invalid in (None, "0" * 64):
                with pytest.raises(ValueError):
                    _run(command, "preview", **{**options, pin: invalid})
        for action in ("review", "status", "prioritize"):
            with pytest.raises(ValueError):
                _run(command, action, expect_sha256=current["receipt_sha256"], page_sha256=_PREVIEW_SHA256)
        assert _snapshot(command.state_dir) == before
        assert not page.exists()

    @pytest.mark.parametrize("preview_case", [
        pytest.param({"render.exit": b"1\n"}, id="failed-render"),
        pytest.param({"browser.exit": b"0"}, id="noncanonical-browser-exit"),
        pytest.param({"browser.log": _BROWSER_LOG.replace(_PREVIEW_SHA256.encode(), b"0" * 64)},
                     id="wrong-response-digest"),
        pytest.param({"browser.log": _BROWSER_LOG * 2}, id="duplicate-response-line"),
        pytest.param({"tests.exit": b"1\n", "tests.log": _transcript(failed=True, failed_case=FIRST)},
                     id="regressed-test"),
    ], indirect=True)
    def test_rejects_pinned_invalid_evidence(self, command, preview_case):
        _, options, page = preview_case
        before = _snapshot(command.state_dir)
        with pytest.raises(ValueError):
            _run(command, "preview", **options)
        assert _snapshot(command.state_dir) == before
        assert not page.exists()

    def test_rejects_page_tampered_after_review(self, command, preview_case):
        _, options, page = preview_case
        before = _snapshot(command.state_dir)
        (command.run / "index.html").write_bytes(b"<!doctype html>\n<title>Changed</title>\n")
        with pytest.raises(ValueError):
            _run(command, "preview", **options)
        assert _snapshot(command.state_dir) == before
        assert not page.exists()

    @pytest.mark.parametrize("symlink", [False, True])
    def test_refuses_existing_conflict_or_symlink(self, command, preview_case, tmp_path, symlink):
        _, options, page = preview_case
        if symlink:
            target = tmp_path / "existing.html"
            target.write_bytes(_PREVIEW_PAGE)
            target.chmod(0o600)
            page.symlink_to(target)
        else:
            page.write_bytes(b"distinct synthetic page")
            page.chmod(0o600)
        before = _snapshot(command.state_dir)
        with pytest.raises((OSError, ValueError)):
            _run(command, "preview", **options)
        assert page.is_symlink() is symlink
        assert _snapshot(command.state_dir) == before

    def test_follow_up_creates_only_the_pinned_operator_brief_and_replays(
        self, command, preview_case, follow_up_case, capsys,
    ):
        current, options, page = preview_case
        _run(command, "preview", **options)
        state = _snapshot(command.state_dir)
        inputs = _snapshot(command.run)
        feedback = follow_up_case["feedback"]
        operator = follow_up_case["instructions"]
        owner_inputs = _snapshot(feedback.parent)
        feedback_sha256 = _digest(feedback.read_bytes())
        instructions = json.loads(operator.read_bytes())
        brief = command.state_dir / f"follow-up-{page.stem}.json"

        result = _run(command, "follow-up", **follow_up_case)
        assert result["receipt_sha256"] == current["receipt_sha256"]
        assert result["follow_up"] == dict(
            filename=brief.name, sha256=_digest(brief.read_bytes()), feedback_sha256=feedback_sha256,
            live_dispatch_authorized=False, state="review_required",
        )
        assert stat.S_IMODE(brief.stat().st_mode) == 0o600
        assert json.loads(brief.read_bytes()) == dict(
            task_id=f"follow-up-{feedback_sha256}", output_format="function-v1",
            arms=[
                dict(slot="left", paths=["left.py"], instruction=instructions["left"]),
                dict(slot="right", paths=["right.py"], instruction=instructions["right"]),
            ],
        )
        after = _snapshot(command.state_dir)
        assert after.keys() - state.keys() == {brief.relative_to(command.state_dir)}
        assert {path: after[path] for path in state} == state
        assert _snapshot(feedback.parent) == owner_inputs
        inode = brief.stat().st_ino
        directory_mtime = command.state_dir.stat().st_mtime_ns

        assert _run(command, "follow-up", **follow_up_case) == result
        instructions["left"] = "Write one function left that returns 4."
        operator.write_bytes(_encode(instructions))
        changed_inputs = _snapshot(feedback.parent)
        args = Namespace(**dict(vars(command), action="follow-up", **follow_up_case))
        with pytest.raises(SystemExit):
            factory_review.command(args)
        assert capsys.readouterr().out == ""
        assert _snapshot(feedback.parent) == changed_inputs

        draft = json.loads(feedback.read_bytes())
        draft["request"] = "Please adjust another example."
        feedback.write_text(json.dumps(draft, sort_keys=True) + "\n", encoding="utf-8")
        instructions["feedback_sha256"] = _digest(feedback.read_bytes())
        operator.write_bytes(_encode(instructions))
        changed_inputs = _snapshot(feedback.parent)
        with pytest.raises(SystemExit):
            factory_review.command(args)
        assert capsys.readouterr().out == ""
        assert _snapshot(feedback.parent) == changed_inputs
        assert brief.stat().st_ino == inode
        assert command.state_dir.stat().st_mtime_ns == directory_mtime
        assert _snapshot(command.state_dir) == after
        assert _snapshot(command.run) == inputs

    def test_follow_up_requires_an_existing_exact_staged_page(self, command, preview_case, follow_up_case):
        _, options, page = preview_case
        before = _snapshot(command.state_dir)
        with pytest.raises((OSError, ValueError)):
            _run(command, "follow-up", **follow_up_case)
        assert not page.exists()
        assert _snapshot(command.state_dir) == before

        _run(command, "preview", **options)
        page.write_bytes(b"<!doctype html>\n<title>Different staged page</title>\n")
        before = _snapshot(command.state_dir)
        with pytest.raises((OSError, ValueError)):
            _run(command, "follow-up", **follow_up_case)
        assert _snapshot(command.state_dir) == before

    def test_follow_up_requires_canonical_feedback_and_matching_pins(self, command, preview_case, follow_up_case):
        _, options, _ = preview_case
        _run(command, "preview", **options)
        before = _snapshot(command.state_dir)
        feedback = follow_up_case["feedback"]
        operator = follow_up_case["instructions"]
        draft = json.loads(feedback.read_bytes())
        instructions = json.loads(operator.read_bytes())
        for invalid in (
            feedback.read_bytes().rstrip(b"\n"),
            (json.dumps({**draft, "brief_sha256": "0" * 64}, sort_keys=True) + "\n").encode(),
            (json.dumps({**draft, "request": "Please change.\nSecond line."}, sort_keys=True) + "\n").encode(),
        ):
            feedback.write_bytes(invalid)
            operator.write_bytes(_encode({**instructions, "feedback_sha256": _digest(invalid)}))
            with pytest.raises((OSError, ValueError)):
                _run(command, "follow-up", **follow_up_case)
            assert _snapshot(command.state_dir) == before

        feedback.write_text(json.dumps(draft, sort_keys=True) + "\n", encoding="utf-8")
        operator.write_bytes(_encode({**instructions, "feedback_sha256": "0" * 64}))
        with pytest.raises((OSError, ValueError)):
            _run(command, "follow-up", **follow_up_case)
        assert _snapshot(command.state_dir) == before

    def test_follow_up_refuses_unsafe_inputs_and_invalid_flags(self, command, preview_case, follow_up_case):
        current, options, _ = preview_case
        _run(command, "preview", **options)
        before = _snapshot(command.state_dir)
        feedback = follow_up_case["feedback"]
        operator = follow_up_case["instructions"]
        alias = operator.with_name("alias.json")
        alias.symlink_to(operator)
        with pytest.raises((OSError, ValueError)):
            _run(command, "follow-up", **{**follow_up_case, "instructions": alias})

        for path, safe_mode, unsafe_mode in ((feedback, 0o600, 0o640), (operator.parent, 0o700, 0o750)):
            path.chmod(unsafe_mode)
            try:
                with pytest.raises((OSError, ValueError)):
                    _run(command, "follow-up", **follow_up_case)
            finally:
                path.chmod(safe_mode)

        for flag in ("feedback", "instructions", "page_sha256"):
            with pytest.raises((OSError, ValueError)):
                _run(command, "follow-up", **{**follow_up_case, flag: None})
        with pytest.raises(ValueError):
            _run(command, "preview", **follow_up_case)
        with pytest.raises(ValueError):
            _run(command, "status", expect_sha256=current["receipt_sha256"], instructions=operator)
        assert _snapshot(command.state_dir) == before


def test_refuses_symlinked_ancestor_before_writing(command, tmp_path):
    other = tmp_path / "other"
    other.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        _run(command, state_dir=other / "state")
    assert not list(command.state_dir.iterdir())


def test_follow_up_help_leaves_the_profile_untouched(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o700)
    dotenv = profile / ".env"
    dotenv.write_bytes(b"SYNTHETIC_EXAMPLE=before\x00after\n")
    dotenv.chmod(0o600)
    before = _snapshot(tmp_path)
    env = dict(HOME=str(tmp_path), HERMES_HOME=str(profile), USERPROFILE=str(tmp_path))
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ["SystemRoot"]

    result = subprocess.run(
        [sys.executable, "-B", "-s", "-m", "hermes_cli.main", "factory", "follow-up", "--help"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "--feedback" in result.stdout
    assert "--instructions" in result.stdout
    assert _snapshot(tmp_path) == before


def test_without_effective_uid_refuses_before_writing(command, monkeypatch):
    with monkeypatch.context() as patch:
        patch.delattr(factory_review.os, "geteuid", raising=False)
        with pytest.raises(ValueError, match="POSIX"):
            _run(command)
    assert not list(command.state_dir.iterdir())


@pytest.fixture
def correction_claim_case(command, tmp_path, request):
    _add_preview_evidence(command)
    plan = (command.run / "plan").read_bytes()
    plan_path = tmp_path / "worker-plan.json"
    plan_path.write_bytes(plan)
    plan_path.chmod(0o600)
    brief = json.loads(plan)["arms"][0]["brief_sha256"]
    admission_root = tmp_path / "admission"
    admission_root.mkdir(mode=0o700)
    quota = _encode(receipt(account_id="synthetic-plus-account"))
    budget = private_preview._build_budget(quota, _digest(quota), NOW)
    intake = _digest(b"prepared intake") if getattr(request, "param", None) == "named" else None
    accepted, claim_pin = private_preview._reserve_planned_build(
        admission_root, brief, plan_pin=_digest(plan), budget=budget, now=NOW, admission_left=None,
        intake_pin=intake,
    )
    assert accepted
    claim = admission_root / brief / "capacity.json"
    options = dict(worker_plan=plan_path, build_claim=claim, build_claim_sha256=claim_pin)
    args = Namespace(**dict(vars(command), action="review", **_generated_options(command)))
    args.intake_receipt_sha256 = intake
    admission = None if getattr(request, "param", "admitted") == "unclaimed" else (claim, claim_pin, plan)
    first = factory_review.run(args, now=NOW, admission=admission)
    corrected = _run(command)
    pins = dict(expect_sha256=corrected["receipt_sha256"], generated_review_sha256=first["receipt_sha256"])
    follow_up = _follow_up_inputs(tmp_path, brief)
    alternate_root = tmp_path / "alternate-admission"
    alternate_root.mkdir(mode=0o700)
    accepted, alternate_pin = private_preview._reserve_planned_build(
        alternate_root, brief, plan_pin=_digest(plan), budget=budget, now=NOW, admission_left=None,
    )
    assert accepted
    alternate = dict(options, build_claim=alternate_root / brief / "capacity.json",
                     build_claim_sha256=alternate_pin)
    return first, pins, options, alternate, follow_up


def _correction_claim_action(command, action, pins, claim, follow_up):
    options = dict(pins, **claim)
    if action != "status":
        options.update(local_image_sha256=_IMAGE.removeprefix("sha256:"), page_sha256=_PREVIEW_SHA256)
    if action == "follow-up":
        options.update(follow_up)
    return _run(command, action, **options)


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
@pytest.mark.parametrize("action", ["status", "preview", "follow-up"])
def test_correction_claim_is_attached_to_generated_review(command, correction_claim_case, action):
    first, pins, claim, alternate, follow_up = correction_claim_case
    if action == "follow-up":
        _correction_claim_action(command, "preview", pins, claim, follow_up)
    result = _correction_claim_action(command, action, pins, claim, follow_up)
    assert result["generated_review"]["build_lineage"] == first["build_lineage"]
    assert "build_lineage" not in result


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
@pytest.mark.parametrize("correction_claim_case", ["admitted", "unclaimed"], indirect=True)
@pytest.mark.parametrize("action", ["status", "preview", "follow-up"])
def test_correction_claim_refuses_missing_changed_or_late_claim_without_writes(
    command, correction_claim_case, action,
):
    first, pins, claim, alternate, follow_up = correction_claim_case
    if action == "follow-up":
        # The unclaimed original can stage a page without claim arguments.
        _correction_claim_action(command, "preview", pins, claim if "build_lineage" in first else {}, follow_up)
    bad_claims = [{}, alternate] if "build_lineage" in first else [claim]
    for bad in bad_claims:
        before = _snapshot(command.state_dir)
        with pytest.raises(ValueError):
            _correction_claim_action(command, action, pins, bad, follow_up)
        assert _snapshot(command.state_dir) == before


@pytest.fixture
def repair_lesson_draft(command, tmp_path):
    folder = tmp_path / "lesson"
    folder.mkdir(mode=0o700)
    path = folder / "draft.json"
    draft = dict(author="Example Writer", task_id=json.loads((command.run / "joined.json").read_bytes())["task_id"],
                 lesson_id="check-zero", focus_tags=["count"], text="Check the zero-input boundary.")
    path.write_bytes(_encode(draft))
    path.chmod(0o600)
    return path, draft


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
def test_factory_status_drafts_lesson_from_pinned_correction(
    command, correction_claim_case, repair_lesson_draft, tmp_path, monkeypatch, capsys,
):
    from hermes_cli import config
    from hermes_cli.factory_outcome import _lesson_binding, _record_pin
    from hermes_cli.main import main

    first, pins, claim, _, _ = correction_claim_case
    path, draft = repair_lesson_draft
    image = _IMAGE.removeprefix("sha256:")
    before = _snapshot(tmp_path)
    baseline = _run(command, "status", **pins, **claim, local_image_sha256=image)
    assert "lesson_proposal" not in baseline

    monkeypatch.setattr(config, "get_container_exec_info", lambda: None)
    monkeypatch.setattr(sys, "argv", [
        "hermes", "factory", "status", "--run", str(command.run), "--state-dir", str(command.state_dir),
        "--manifest-sha256", command.manifest_sha256, "--expect-sha256", pins["expect_sha256"],
        "--generated-review-sha256", pins["generated_review_sha256"], "--local-image-sha256", image,
        "--worker-plan", str(claim["worker_plan"]), "--build-claim", str(claim["build_claim"]),
        "--build-claim-sha256", claim["build_claim_sha256"],
        "--lesson-draft", str(path), _digest(path.read_bytes()),
    ])
    main()
    status = json.loads(capsys.readouterr().out)
    proposal = status.pop("lesson_proposal")
    assert status == baseline
    assert proposal["author"] == draft["author"]
    assert proposal["state"] == "review_required"
    assert {"verdict", "reviewer", "lesson_review"}.isdisjoint(proposal)
    lesson = proposal["lesson"]
    assert {key: lesson[key] for key in ("task_id", "lesson_id", "focus_tags", "text")} == {
        key: draft[key] for key in ("task_id", "lesson_id", "focus_tags", "text")
    }
    assert lesson["tags"] == draft["focus_tags"]
    failed = _digest((command.run / "initial-tests.log").read_bytes())
    passed = _digest((command.run / "tests.log").read_bytes())
    assert (lesson["failed_receipt_sha256"], lesson["passed_receipt_sha256"]) == (failed, passed)
    provenance = lesson["offline_provenance"]
    assert provenance["execution_kind"] == "retained_unittest_transcript"
    assert provenance["generated_review"] == status["generated_review"]
    assert provenance["generated_review"]["build_lineage"] == first["build_lineage"]
    assert provenance["correction_receipt_sha256"] == pins["expect_sha256"]
    assert provenance["changed_slot"] == status["comparison"]["changed_slot"] == "left"
    assert provenance["tests"] == {"test_example.py": _digest((command.run / "app/test_example.py").read_bytes())}
    assert provenance["comparison"]["fixed"] == ["test_example.py"]

    # A separate review on a different task can bind this proposal to its assignment.
    task, instruction = "next-count-task", "Handle empty inputs."
    review = dict(reviewer="Example Reviewer", task=task, slot="left", path="left.py",
                  instruction_sha256=_digest(instruction.encode()), proposal_sha256=_record_pin(proposal),
                  verdict="approve", state="review_required", live_dispatch_authorized=False)
    pin = _record_pin(review)
    item = dict(slot="left", paths=["left.py"], instruction=instruction,
                lesson_proposal=proposal, lesson_review=review, lesson_review_sha256=pin)
    assert _lesson_binding(item, task, pin)["lesson_proposal_sha256"] == review["proposal_sha256"]
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
@pytest.mark.parametrize("defect", ["wrong-task", "approval", "hard-link", "draft-pin", "image",
                                    "original", "prioritized", "prioritize"])
def test_lesson_draft_refuses_unverified_or_mutating_requests(
    command, correction_claim_case, repair_lesson_draft, tmp_path, defect,
):
    _, pins, claim, _, _ = correction_claim_case
    path, draft = repair_lesson_draft
    if defect == "wrong-task":
        path.write_bytes(_encode(dict(draft, task_id="unrelated-task")))
    elif defect == "approval":
        path.write_bytes(_encode(dict(draft, verdict="approve")))
    elif defect == "hard-link":
        os.link(path, path.with_name("alias.json"))
    options = dict(pins, **claim, local_image_sha256=_IMAGE.removeprefix("sha256:"),
                   lesson_draft=[str(path), _digest(path.read_bytes())])
    if defect == "draft-pin":
        options["lesson_draft"][1] = "0" * 64
    elif defect == "image":
        options["local_image_sha256"] = "0" * 64
    elif defect == "original":
        options["generated_review_sha256"] = None
    elif defect == "prioritized":
        prioritized = _run(command, "prioritize", expect_sha256=pins["expect_sha256"])
        options["expect_sha256"] = prioritized["receipt_sha256"]
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError):
        _run(command, "prioritize" if defect == "prioritize" else "status", **options)
    assert _snapshot(tmp_path) == before


def _lesson_sample(pin, *, findings=None, source=None, scope="a"):
    return {
        "scope_sha256": scope * 64,
        "receipt_sha256": pin * 64,
        "plan_sha256": pin * 64,
        "brief_sha256": pin * 64,
        "findings": findings if findings is not None else {"left": {}, "right": {}},
        "source_sha256": source,
    }


def test_lesson_lifecycle_requires_matching_approval_and_distinct_samples(monkeypatch):
    # The offline operator has the Factory wheel but no gateway dependencies.
    monkeypatch.setitem(sys.modules, "gateway", None)
    monkeypatch.setitem(sys.modules, "gateway.factory_pilot", None)
    step = factory_review._lesson_step
    rejected = _lesson_sample("b", findings={"left": {"function_call": 1}, "right": {}},
                              source="c" * 64)
    shadow_sample = _lesson_sample("d")
    future = _lesson_sample("e")
    proposed = step("propose", None, rejected, None)
    assert proposed["phase"] == "proposed"
    shadow = step("shadow", proposed, shadow_sample, None)
    assert shadow["phase"] == "shadow"
    approval = _digest(factory_review._encode(shadow))
    active = step("promote", shadow, shadow_sample, approval)
    assert active["phase"] == "active"
    assert step("apply", active, future, None) == active
    rolled_back = step("rollback", active, future, None)
    assert rolled_back["phase"] == "rolled_back"
    with pytest.raises(ValueError):
        step("apply", rolled_back, _lesson_sample("f"), None)


def test_lesson_rejects_drift_scope_and_unapproved_transitions():
    step = factory_review._lesson_step
    rejected = _lesson_sample("b", findings={"left": {"unsupported_literal": 1}, "right": {}},
                              source="c" * 64)
    clean = _lesson_sample("d")
    proposed = step("propose", None, rejected, None)
    with pytest.raises(ValueError):
        step("shadow", proposed, rejected, None)
    with pytest.raises(ValueError):
        step("shadow", proposed, _lesson_sample("d", scope="f"), None)
    flagged = _lesson_sample("d", findings=rejected["findings"])
    withheld = step("shadow", proposed, flagged, None)
    assert withheld["eligible"] is False
    with pytest.raises(ValueError):
        step("promote", withheld, flagged, _digest(factory_review._encode(withheld)))
    with pytest.raises(ValueError):
        step("shadow", proposed, clean, "0" * 64)
    shadow = step("shadow", proposed, clean, None)
    approval = _digest(factory_review._encode(shadow))
    with pytest.raises(ValueError):
        step("promote", shadow, clean, "0" * 64)
    with pytest.raises(ValueError):
        step("promote", shadow, _lesson_sample("e"), approval)
    active = step("promote", shadow, clean, approval)
    with pytest.raises(ValueError):
        step("apply", active, clean, None)
    with pytest.raises(ValueError):
        step("apply", active, _lesson_sample("e", scope="f"), None)
    # A new finding is exactly when the reviewer needs the active check.
    assert step("apply", active, _lesson_sample("e", findings=rejected["findings"]), None) == active
    with pytest.raises(ValueError):
        step("apply", shadow, _lesson_sample("e"), None)
    with pytest.raises(ValueError):
        step("rollback", active, _lesson_sample("e"), approval)


@pytest.mark.parametrize("command", ["continuity"], indirect=True)
@pytest.mark.parametrize("correction_claim_case", ["admitted", "named"], indirect=True)
def test_invocations_trace_the_original_reservation_without_changing_it(command, correction_claim_case):
    first, _, claim, alternate, _ = correction_claim_case
    root = claim["build_claim"].parent
    command.run = command.run.rename(root / "generated")
    command.state_dir = command.state_dir.rename(root / "review")
    opts = dict(_generated_options(command), **claim, invocations=True,
                local_image_sha256=_IMAGE.removeprefix("sha256:"), expect_sha256=first["receipt_sha256"])

    def snapshot():
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, _digest(p.read_bytes()))
                for p in root.rglob("*") if p.is_file()}

    before = snapshot()
    report = _run(command, "status", **opts)
    assert report == _run(command, "status", **opts)
    assert report["receipt_sha256"] == first["receipt_sha256"]
    assert report["claim_sha256"] == claim["build_claim_sha256"]
    if "intake_receipt_sha256" in json.loads(claim["build_claim"].read_bytes()):
        assert report["intake_receipt_sha256"] == _digest(b"prepared intake")
    else:
        assert "intake_receipt_sha256" not in report
    assert report["live_dispatch_authorized"] is False
    assert report["candidate_executed"] is report["tests_executed"] is False
    assert len({v["attempt_sha256"] for v in report["jobs"].values()}) == 2
    for slot, job in report["jobs"].items():
        assert job["model"] is job["cost"] is None
        assert job["route"] == "offline_container"
        assert job["output_sha256"] == _digest((command.run / "generation" / slot / "generation.stdout").read_bytes())
        assert job["joined_source_sha256"] == first["outcome"]["workers"][slot]["content_sha256"]
    for change in (alternate, {"local_image_sha256": _digest(b"different image")}, {"expect_sha256": "b" * 64}):
        with pytest.raises(ValueError):
            _run(command, "status", **(opts | change))
    with pytest.raises(ValueError):
        _run(command, "review", **opts)
    assert snapshot() == before


def test_prepare_intake_cli_pins_private_inputs_and_stages_idempotently(tmp_path, monkeypatch, capsys):
    import hashlib

    from hermes_cli import config
    from hermes_cli.main import main

    task = "example-task"
    identity = hashlib.sha256(f"factory-intake-v1:1:2:{task}".encode()).hexdigest()
    intake_dir = tmp_path / "intake" / identity
    intake_dir.mkdir(mode=0o700, parents=True)
    intake_dir.parent.chmod(0o700)
    intake = intake_dir / f"{identity}.json"
    row = dict(task_id=task, intake_sha256=identity, goal="A synthetic private goal.",
               message_id=3, received_at=1.0, state="review_required", live_dispatch_authorized=False)
    intake.write_bytes((json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode())
    intake.chmod(0o600)
    pin = _digest(intake.read_bytes())
    assert pin != identity
    operator_dir = tmp_path / "operator"
    operator_dir.mkdir(mode=0o700)
    instructions = operator_dir / "instructions.json"
    draft = dict(intake_sha256=pin, left=dict(path="left.py", instruction="Update the left function."),
                 right=dict(path="right.py", instruction="Update the right function."))
    instructions.write_bytes(_encode(draft))
    instructions.chmod(0o600)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr(config, "get_container_exec_info", lambda: None)
    # The offline operator must not initialize the gateway or its optional dependencies.
    monkeypatch.setitem(sys.modules, "gateway.factory_pilot", None)

    def invoke(intake_pin=pin):
        monkeypatch.setattr(sys, "argv", [
            "hermes", "factory", "prepare-intake", "--intake", str(intake), "--expect-sha256", intake_pin,
            "--instructions", str(instructions), "--instructions-sha256", _digest(instructions.read_bytes()),
            "--state-dir", str(state),
        ])
        main()
        return json.loads(capsys.readouterr().out)

    result = invoke()
    assert result["task_id"] == task
    assert result["state"] == "review_required"
    assert result["live_dispatch_authorized"] is False
    staged = state / result["filename"]
    raw = staged.read_bytes()
    assert result["sha256"] == _digest(raw)
    brief = json.loads(raw)
    assert raw == factory_review._encode(brief)
    assert brief == dict(task_id=task, output_format="function-v1", arms=[
        dict(slot=slot, paths=[draft[slot]["path"]], instruction=draft[slot]["instruction"])
        for slot in ("left", "right")
    ])
    assert row["goal"] not in raw.decode()
    assert invoke() == result
    assert staged.read_bytes() == raw

    with pytest.raises(SystemExit):
        invoke("0" * 64)
    assert capsys.readouterr().out == ""
    draft["right"]["path"] = draft["left"]["path"]
    instructions.write_bytes(_encode(draft))
    with pytest.raises(SystemExit):
        invoke()
    assert capsys.readouterr().out == ""
    assert staged.read_bytes() == raw


def test_bind_intake_scope(tmp_path, monkeypatch, capsys):
    import hashlib
    from shutil import copytree
    from unittest.mock import Mock

    from hermes_cli import config
    from hermes_cli.main import main

    task = "synthetic-task"
    identity = hashlib.sha256(f"factory-intake-v1:1:2:{task}".encode()).hexdigest()
    folder = tmp_path / "intake" / identity
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    intake = folder / f"{identity}.json"
    intake.write_bytes((json.dumps(dict(task_id=task, intake_sha256=identity, goal="A private goal.",
        message_id=1, received_at=1.0, state="review_required", live_dispatch_authorized=False),
        sort_keys=True, allow_nan=False) + "\n").encode())
    intake.chmod(0o600)
    operator = tmp_path / "operator"
    operator.mkdir(mode=0o700)
    instructions = operator / "instructions.json"
    spec = dict(intake_sha256=_digest(intake.read_bytes()),
                left=dict(path="left.py", instruction="Change left."),
                right=dict(path="right.py", instruction="Change right."))
    instructions.write_bytes(_encode(spec))
    instructions.chmod(0o600)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr(config, "get_container_exec_info", lambda: None)
    base_args = ["hermes", "factory", "prepare-intake", "--intake", str(intake),
                 "--expect-sha256", _digest(intake.read_bytes()), "--instructions", str(instructions),
                 "--instructions-sha256", _digest(instructions.read_bytes()), "--state-dir", str(state)]

    def invoke(extra, *, raw=False):
        monkeypatch.setattr(sys, "argv", base_args + extra)
        main()
        output = capsys.readouterr().out
        return output.encode() if raw else json.loads(output)

    brief = invoke([])
    base, context_pin = "a" * 40, "b" * 64
    source = "def synthetic():\n    return 1\n"
    files = {name: _digest(source.encode()) for name in ("left.py", "right.py")}
    files["test_example.py"] = _digest(b"pass\n")
    preview = dict(base=base, context_path="context.json", context_sha256=context_pin,
                   changed=["left.py", "right.py"], file_sha256=files,
                   context_files_sha256=_digest(json.dumps(files, sort_keys=True).encode()),
                   review_plan=dict(affected=["left.py", "right.py"],
                       review=dict(pending=["Reviewer"], unmapped=[], unassigned=[]),
                       tests=dict(selected=["test_example.py"], unmapped=[], full_suite=False)),
                   state="review_required", tests_executed=False, candidate_executed=False,
                   live_dispatch_authorized=False, task_id=task, brief_sha256=brief["sha256"],
                   assignments={"left": ["left.py"], "right": ["right.py"]})
    preview_path = operator / "preview.json"
    preview_path.write_bytes((json.dumps(preview, sort_keys=True) + "\n").encode())
    preview_path.chmod(0o600)
    preview_pin = _digest(preview_path.read_bytes())
    plan = dict(arms=[dict(task_id=task, base=base, brief_sha256=brief["sha256"],
        preview_sha256=preview_pin, slot=slot, path=spec[slot]["path"], source=source,
        source_sha256=files[spec[slot]["path"]], instruction=spec[slot]["instruction"],
        output_format="function-v1", state="review_required", live_dispatch_authorized=False)
        for slot in ("left", "right")], workers=2, budget={"generation": 2},
        state="review_required", live_dispatch_authorized=False)
    plan_path = operator / "plan.json"
    plan_path.write_bytes((json.dumps(plan, sort_keys=True) + "\n").encode())
    plan_path.chmod(0o600)

    def options():
        return ["--worker-plan", str(plan_path), "--plan-sha256", _digest(plan_path.read_bytes()),
                "--source-preview", str(preview_path), "--base", base, "--context-sha256", context_pin]

    result = invoke(options())
    assert all(result[key] == value for key, value in brief.items())
    assert result["plan_sha256"] == _digest(plan_path.read_bytes())
    assert result["preview_sha256"] == preview_pin
    assert result["selected_tests"] == ["test_example.py"]
    assert result["pending_reviewers"] == ["Reviewer"]
    assert source not in json.dumps(result)
    assert invoke(options()) == result
    staged = list(state.iterdir())
    assert any(p.read_bytes() == plan_path.read_bytes() for p in staged if p.is_file())
    assert any(p.read_bytes() == preview_path.read_bytes() for p in staged if p.is_file())
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in staged if p.is_file())
    # Bind historical qualification evidence to the same scoped worker input.
    from hermes_cli.factory_outcome import _plan_prompt

    qualification = tmp_path / "qualification"
    qualification.mkdir(mode=0o700)
    prompt = _plan_prompt(plan["arms"][0])
    ident = dict(task_id=task, slot="left", target="synthetic", interface="synthetic()",
                 prompt_sha256=_digest(prompt), primary="primary", primary_provider="primary-provider",
                 alternate="alternate", provider="alternate-provider", upstream="upstream", route="route")
    candidate = b"def synthetic():\n    return 2\n"
    def write_qualification(identity, suite, *, response_suffix="one"):
        binding = dict(phase="qualification", identity=identity)
        attempt = dict(binding=binding, requested_model=identity["alternate"], route=identity["route"],
                       provider_allow_fallbacks=False, tools=[], attempts=1, retry_allowance=0,
                       prompt_sha256=identity["prompt_sha256"], public_synthetic_only=True)
        response = dict(binding=binding, requested_model=identity["alternate"], resolved_model=identity["alternate"],
                        provider=identity["upstream"], route=identity["route"], status=200,
                        transport_validated=True, failure=None, provider_allow_fallbacks=False, tools=[],
                        generated_code_executed=False, live_dispatch_authorized=False, state="review_required",
                        candidate_sha256=_digest(candidate), response_id="synthetic-" + response_suffix,
                        choices=[dict(finish_reason="stop", message=dict(role="assistant", content=candidate.decode()))],
                        usage=dict(prompt_tokens=2, completion_tokens=1, total_tokens=3, cost=0, is_byok=False,
                                   cost_details=dict(upstream_inference_cost=0, upstream_inference_prompt_cost=0,
                                                     upstream_inference_completions_cost=0)))
        preflight = dict(route=identity["route"], model={"id": identity["alternate"]},
                         endpoint_model=identity["alternate"],
                         key=dict(authentication_state="authenticated", capacity_state="healthy"))
        contents = {"candidate.txt": candidate, "prompt.txt": prompt, "request.started": b"reserved once\n",
                    "attempt.json": _encode(attempt), "response.json": _encode(response),
                    "preflight.json": _encode(preflight)}
        for name, raw in contents.items():
            path = qualification / name
            path.write_bytes(raw)
            path.chmod(0o600)
        review = dict(independent=True, passed=True, reviewer="Synthetic reviewer", suite_sha256=suite,
                      binding=dict(binding, transport_sha256={name: _digest(raw) for name, raw in contents.items()}))
        path = qualification / "review.json"
        path.write_bytes(_encode(review))
        path.chmod(0o600)
        return _digest(path.read_bytes())

    def qualification_options(pin, slot="left"):
        return options() + ["--qualification-root", str(qualification), "--qualification-review-sha256", pin,
                            "--qualification-slot", slot, "--primary-model", "primary",
                            "--primary-provider", "primary-provider"]

    review_pin = write_qualification(ident, files["test_example.py"])
    before = _snapshot(state)
    with pytest.raises(SystemExit):
        invoke(qualification_options(review_pin))
    assert capsys.readouterr().out == "" and _snapshot(state) == before
    state = tmp_path / "new-plan"
    state.mkdir(mode=0o700)
    base_args[-1] = str(state)
    qualified = invoke(qualification_options(review_pin))
    receipt = (state / qualified["qualification_filename"]).read_bytes()
    assert qualified["qualification_sha256"] == _digest(receipt)
    assert json.loads(receipt)["qualification_review_sha256"] == review_pin
    assert json.loads(receipt)["retry_authorized"] is False
    assert qualified["live_dispatch_authorized"] is False
    assert source not in json.dumps(qualified) and candidate.decode() not in json.dumps(qualified)
    assert invoke(qualification_options(review_pin)) == qualified
    before = _snapshot(state)
    with pytest.raises(SystemExit):
        invoke(options())
    assert capsys.readouterr().out == "" and _snapshot(state) == before
    attachment = state / qualified["qualification_filename"]
    attachment.unlink()
    before = _snapshot(state)
    for missing in (options(), qualification_options(review_pin)):
        with pytest.raises(SystemExit):
            invoke(missing)
        assert capsys.readouterr().out == "" and _snapshot(state) == before
    attachment.write_bytes(receipt)
    attachment.chmod(0o600)
    original_state = state
    state = tmp_path / "invalid"
    state.mkdir(mode=0o700)
    base_args[-1] = str(state)
    before = _snapshot(state)
    for changed, suite, slot in ((dict(ident, primary_provider=ident["provider"]), files["test_example.py"], "left"),
                                  (dict(ident, primary="different"), files["test_example.py"], "left"),
                                  (dict(ident, upstream="Primary-Provider"), files["test_example.py"], "left"),
                                  (dict(ident, task_id="other-task"), files["test_example.py"], "left"),
                                  (dict(ident, prompt_sha256="f" * 64), files["test_example.py"], "left"),
                                  (ident, files["test_example.py"], "right"),
                                  (ident, "e" * 64, "left")):
        pin = write_qualification(changed, suite)
        with pytest.raises(SystemExit):
            invoke(qualification_options(pin, slot))
        assert capsys.readouterr().out == "" and _snapshot(state) == before
    review_pin = write_qualification(ident, files["test_example.py"])
    (qualification / "candidate.txt").write_bytes(candidate + b" ")
    with pytest.raises(SystemExit):
        invoke(qualification_options(review_pin))
    assert capsys.readouterr().out == "" and _snapshot(state) == before
    state = original_state
    base_args[-1] = str(state)
    before = _snapshot(state)
    alternate_pin = write_qualification(ident, files["test_example.py"], response_suffix="two")
    with pytest.raises(SystemExit):
        invoke(qualification_options(alternate_pin))
    assert capsys.readouterr().out == "" and _snapshot(state) == before

    # A separately valid review cannot be substituted under a sealed plan.
    other = tmp_path / "other-plan"
    other.mkdir(mode=0o700)
    base_args[-1] = str(other)
    second = invoke(qualification_options(alternate_pin))
    attachment.write_bytes((other / second["qualification_filename"]).read_bytes())
    base_args[-1] = str(state)
    before = _snapshot(state)
    with pytest.raises(SystemExit):
        invoke(qualification_options(alternate_pin))
    assert capsys.readouterr().out == "" and _snapshot(state) == before
    attachment.write_bytes(receipt)

    # The checkpoint and failed input are synthetic, pre-existing operator evidence.
    review_pin = write_qualification(ident, files["test_example.py"])
    builds = tmp_path / "builds"
    slot = builds / brief["sha256"]
    failed_input = slot / "failed-worker-input"
    generation = slot / "generated" / "generation"
    failed_input.mkdir(parents=True, mode=0o700)
    generation.mkdir(parents=True, mode=0o700)
    for directory in (builds, slot, failed_input, slot / "generated", generation):
        directory.chmod(0o700)
    def private_write(path, raw):
        path.write_bytes(raw)
        path.chmod(0o600)
    def reservation(decision, **extra):
        stamp = slot.stat()
        return factory_review._encode(dict(
            reservation=[stamp.st_dev, stamp.st_ino], brief_sha256=brief["sha256"],
            plan_sha256=_digest(plan_path.read_bytes()), budget=dict(decision=decision),
            assessed_at=NOW.isoformat(), phase="waiting_for_capacity" if decision == "hold" else "claimed",
            state="review_required", live_dispatch_authorized=False, **extra))

    claim = reservation("ready")
    batch = b"synthetic generation batch\n"
    retained = b"def retained():\n    return 3\n"
    private_write(slot / "capacity.json", claim)
    private_write(slot / "retained-worker.py.txt", retained)
    private_write(slot / "generated" / "plan", plan_path.read_bytes())
    private_write(generation / "generation-batch.json", batch)
    claim_pin, batch_pin = _digest(claim), _digest(batch)
    plan_pin = _digest(plan_path.read_bytes())
    private_write(generation / "plan.json", plan_path.read_bytes())
    private_write(generation / "brief.json", (state / brief["filename"]).read_bytes())
    private_write(generation / "generation.started", b"reserved once\n")
    for arm in plan["arms"]:
        worker = generation / arm["slot"]
        worker.mkdir(mode=0o700)
        private_write(worker / "prompt.txt", _plan_prompt(arm))
        private_write(worker / "generation.stdout", retained if arm["slot"] == "right" else b"invalid")
        for leaf in ("result.json", "generation.inspect.json", "generation.after.json"):
            private_write(worker / leaf, b"{}\n")
    inputs = {str(f.relative_to(slot / "generated")): _digest(f.read_bytes())
              for f in (slot / "generated").rglob("*") if f.is_file()}
    attempt_pin = _digest(factory_review._encode(inputs))
    record = dict(main="1" * 40, claim_sha256=claim_pin,
                  state="review_required", live_dispatch_authorized=False, retry_authorized=False,
                  retained_slot="right", failed_slot="left", brief_sha256=brief["sha256"],
                  plan_sha256=plan_pin, batch_sha256=batch_pin, output_sha256=_digest(retained),
                  file_sha256=_digest(retained), attempt_sha256=attempt_pin)
    checkpoint = builds / (brief["sha256"] + ".retained.json")
    private_write(checkpoint, (json.dumps(record, sort_keys=True) + "\n").encode())
    checkpoint_pin = _digest(checkpoint.read_bytes())
    packet = (json.dumps(plan["arms"][0], sort_keys=True) + "\n").encode()
    binding = dict(state="review_required", live_dispatch_authorized=False, retry_authorized=False,
                   task_id=task, failed_slot="left", retained_slot="right", retained_file_sha256=_digest(retained),
                   checkpoint_sha256=checkpoint_pin, claim_sha256=claim_pin, attempt_sha256=attempt_pin,
                   plan_sha256=plan_pin, brief_sha256=brief["sha256"], batch_sha256=batch_pin,
                   worker_input_sha256=_digest(packet))
    private_write(failed_input / "worker-input.json", packet)
    private_write(failed_input / "binding.json", factory_review._encode(binding))
    recovery_options = qualification_options(review_pin) + [
        "--failed-builds", str(builds), "--checkpoint-sha256", checkpoint_pin,
        "--claim-sha256", claim_pin, "--qualification-sha256", qualified["qualification_sha256"]]
    unqualified = tmp_path / "unqualified"
    unqualified.mkdir(mode=0o700)
    base_args[-1] = str(unqualified)
    before = _snapshot(unqualified)
    with pytest.raises(SystemExit):
        invoke(recovery_options)
    assert capsys.readouterr().out == "" and _snapshot(unqualified) == before
    base_args[-1] = str(state)
    recovered = invoke(recovery_options)
    recovery = recovered["recovery"]
    assert recovery["failed_slot"] == "left" and recovery["retained_slot"] == "right"
    assert recovery["checkpoint_sha256"] == checkpoint_pin
    assert recovery["retry_authorized"] is recovery["live_dispatch_authorized"] is False
    before = _snapshot(state)
    evidence_before = _snapshot(builds)
    assert invoke(recovery_options) == recovered and _snapshot(state) == before
    assert _snapshot(builds) == evidence_before
    for path in (checkpoint, slot / "capacity.json", slot / "retained-worker.py.txt",
                 failed_input / "worker-input.json", failed_input / "binding.json",
                 slot / "generated" / "plan", generation / "generation-batch.json",
                 generation / "left" / "generation.after.json", generation / "right" / "generation.stdout"):
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        altered = _snapshot(builds)
        with pytest.raises(SystemExit):
            invoke(recovery_options)
        assert capsys.readouterr().out == "" and _snapshot(state) == before and _snapshot(builds) == altered
        path.write_bytes(raw)
        assert path.read_bytes() == raw

    # Exercise the successor against equivalent evidence with a named Pro100 claim.
    from hermes_cli.factory_pro100 import _decision

    evidence_before = _snapshot(builds)
    successor_builds = tmp_path / "successor-builds"
    copytree(builds, successor_builds)
    successor_slot = successor_builds / slot.name
    successor_checkpoint = successor_builds / checkpoint.name
    successor_retained = successor_slot / "retained-worker.py.txt"
    intake_pin = factory_review._intake_pin(qualified)
    account_pin = "c" * 64
    window = dict(window_minutes=10080, used_percent=10,
                  resets_at=int((NOW + timedelta(days=7)).timestamp()))
    with factory_review._directory(successor_slot) as slot_fd:
        successor_claim = factory_review._encode(private_preview._capacity_record(
            slot_fd, brief["sha256"], plan_pin,
            _decision(account_pin, _IMAGE.removeprefix("sha256:"), window, NOW), NOW,
            intake_pin=intake_pin,
        ))
    private_write(successor_slot / "capacity.json", successor_claim)
    retained_source = source.encode() + b"\n\n" + retained
    private_write(successor_retained, retained_source)
    successor_record = dict(record, claim_sha256=_digest(successor_claim), file_sha256=_digest(retained_source))
    private_write(successor_checkpoint, (json.dumps(successor_record, sort_keys=True) + "\n").encode())
    successor_binding = dict(binding, claim_sha256=successor_record["claim_sha256"],
                             checkpoint_sha256=_digest(successor_checkpoint.read_bytes()),
                             retained_file_sha256=successor_record["file_sha256"])
    private_write(successor_slot / "failed-worker-input" / "binding.json", factory_review._encode(successor_binding))
    successor_options = qualification_options(review_pin) + [
        "--failed-builds", str(successor_builds), "--checkpoint-sha256", successor_binding["checkpoint_sha256"],
        "--claim-sha256", successor_binding["claim_sha256"], "--qualification-sha256", qualified["qualification_sha256"],
    ]
    with monkeypatch.context() as patch:
        prepare = Mock(wraps=factory_review._prepare_intake)
        patch.setattr(factory_review, "_prepare_intake", prepare)
        successor_match = invoke(successor_options)["recovery"]
        successor_args, = prepare.call_args.args

    replacement = b"def synthetic():\n    return 4\n"
    requests = []
    marker = successor_slot / "named-replacement.started"
    saved = successor_slot / "named-replacement.json"

    def admit(request):
        for key in ("failed_slot", "retained_slot", "qualification_sha256", "attempt_sha256",
                    "checkpoint_sha256", "retained_file_sha256"):
            assert request[key] == successor_match[key]
        assert request["intake_sha256"] == intake_pin and request["account_sha256"] == account_pin
        assert request["identity"] == ident and request["prompt_sha256"] == _digest(prompt)
        assert not marker.exists()
        request_pin = factory_review.digest(factory_review._encode(request))
        requests.append(request_pin)
        return request_pin, lambda: True

    def respond(prompt_bytes, request_pin):
        assert prompt_bytes == prompt and request_pin == requests[-1]
        assert marker.is_file() and not saved.exists()
        response = json.loads((qualification / "response.json").read_bytes())
        response.update(
            binding=dict(phase="replacement", identity=ident, request_sha256=request_pin),
            response_id="synthetic-replacement",
            candidate_sha256=_digest(replacement),
            choices=[dict(finish_reason="stop", message=dict(role="assistant", content=replacement.decode()))],
        )
        return _encode(response)

    execute = Mock(side_effect=respond)

    def replace(admission):
        return private_preview.replace_named_worker(successor_args, intake_sha256=intake_pin,
                                                   admit=admission, execute=execute)

    def request_options(pin):
        return successor_options + ["--replacement-intake-sha256", pin]

    def refuse_successor(args):
        snapshot = _snapshot(successor_builds)
        with pytest.raises(SystemExit):
            invoke(args)
        assert capsys.readouterr().out == ""
        assert _snapshot(successor_builds) == snapshot and _snapshot(state) == before

    with monkeypatch.context() as patch:
        dispatch = Mock(side_effect=AssertionError("replacement request preview cannot dispatch"))
        patch.setattr(private_preview, "replace_named_worker", dispatch)
        snapshot = _snapshot(successor_builds)
        request_preview = invoke(request_options(intake_pin))
        assert _snapshot(successor_builds) == snapshot and _snapshot(state) == before
        refuse_successor(request_options("0" * 64))
        refuse_successor(request_options(intake_pin) + ["--replacement-sha256", "0" * 64])
        dispatch.assert_not_called()

    denying = Mock(return_value=("0" * 64, lambda: True))
    private_write(successor_retained, retained_source + b" ")
    refuse_successor(request_options(intake_pin))
    altered = _snapshot(successor_builds)
    with pytest.raises(ValueError):
        replace(denying)
    denying.assert_not_called()
    execute.assert_not_called()
    assert _snapshot(successor_builds) == altered
    private_write(successor_retained, retained_source)

    successor_before = _snapshot(successor_builds)
    with pytest.raises(ValueError):
        replace(denying)
    denying.assert_called_once()
    execute.assert_not_called()
    assert _snapshot(successor_builds) == successor_before

    with pytest.raises(ValueError):
        replace(lambda request: (_digest(factory_review._encode(request)), lambda: False))
    execute.assert_not_called()
    assert _snapshot(successor_builds) == successor_before
    admission = Mock(side_effect=admit)
    proposal = replace(admission)
    admission.assert_called_once()
    execute.assert_called_once_with(prompt, requests[0])
    assert request_preview == dict(successor_match, intake_sha256=intake_pin, request_sha256=requests[0])
    assert proposal["state"] == "review_required"
    assert proposal["retry_authorized"] is proposal["live_dispatch_authorized"] is False
    proposed_sources = {"left.py": source + "\n\n" + replacement.decode(), "right.py": retained_source.decode()}
    assert proposal["files"] == {path: _digest(text.encode()) for path, text in proposed_sources.items()}
    assert "def synthetic()" not in json.dumps(proposal) and "def retained()" not in json.dumps(proposal)
    package = saved.read_bytes()
    replacement_pin = _digest(package)
    persisted = json.loads(package)
    assert package == factory_review._encode(persisted)
    assert proposal == dict(persisted["result"], replacement_sha256=replacement_pin)
    assert persisted["sources"] == proposed_sources
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (marker, saved))
    saved.unlink()
    refuse_successor(request_options(intake_pin))
    private_write(saved, package)
    successor_after = _snapshot(successor_builds)
    assert set(successor_after) - set(successor_before) == {
        marker.relative_to(successor_builds), saved.relative_to(successor_builds),
    }
    assert all(successor_after[path] == original for path, original in successor_before.items()
               if original[1] is not None)
    with pytest.raises(ValueError):
        replace(admission)
    admission.assert_called_once()
    execute.assert_called_once()
    assert _snapshot(successor_builds) == successor_after
    assert _snapshot(builds) == evidence_before and _snapshot(state) == before

    # Read back a separately pinned handoff through the normal CLI.
    def readback_options(pin):
        return successor_options + ["--replacement-sha256", pin]

    with monkeypatch.context() as patch:
        dispatch = Mock(side_effect=AssertionError("replacement readback cannot dispatch"))
        patch.setattr(private_preview, "replace_named_worker", dispatch)
        assert invoke(readback_options(replacement_pin)) == proposal
        assert _snapshot(successor_builds) == successor_after and _snapshot(state) == before
        refuse_successor(readback_options("0" * 64))
        refuse_successor(qualification_options(review_pin) + ["--replacement-sha256", replacement_pin])
        unscoped = readback_options(replacement_pin)
        context_index = unscoped.index("--context-sha256")
        refuse_successor(unscoped[:context_index] + unscoped[context_index + 2:])

        marker_raw = marker.read_bytes()
        private_write(marker, factory_review._encode(dict(json.loads(marker_raw), prompt_sha256="0" * 64)))
        refuse_successor(readback_options(replacement_pin))
        private_write(marker, marker_raw)

        changed_source = proposed_sources["right.py"] + "\n"
        changed_sources = {**proposed_sources, "right.py": changed_source}
        changed_files = {**proposal["files"], "right.py": _digest(changed_source.encode())}
        changed_package = factory_review._encode(dict(
            persisted, sources=changed_sources, result=dict(persisted["result"], files=changed_files),
        ))
        private_write(saved, changed_package)
        refuse_successor(readback_options(_digest(changed_package)))

        previous_response = json.loads((qualification / "response.json").read_bytes())
        stale = dict(json.loads(persisted["response"]), response_id=previous_response["response_id"])
        paid = json.loads(persisted["response"])
        paid["usage"]["cost"] = 0.01
        for response in (stale, paid):
            response_raw = _encode(response)
            changed_package = factory_review._encode(dict(
                persisted, response=response_raw.decode(),
                result=dict(persisted["result"], response_sha256=_digest(response_raw)),
            ))
            private_write(saved, changed_package)
            refuse_successor(readback_options(_digest(changed_package)))
        private_write(saved, package)
        assert invoke(readback_options(replacement_pin)) == proposal
        dispatch.assert_not_called()
        execute.assert_called_once()

    # The same verifier accepts a separately pinned, resumed source rejection.
    record["rejected_slot"] = record.pop("failed_slot")
    record.update(rejection="invalid_python", rejected_output_sha256=_digest(b"invalid"))
    hold = reservation("hold")
    private_write(slot / "capacity.json", hold)
    resume = reservation("ready", resumed_from=_digest(hold))
    private_write(slot / "resume.json", resume)
    record["claim_sha256"] = _digest(resume)
    private_write(checkpoint, (json.dumps(record, sort_keys=True) + "\n").encode())
    binding.update(claim_sha256=_digest(resume), checkpoint_sha256=_digest(checkpoint.read_bytes()))
    private_write(failed_input / "binding.json", factory_review._encode(binding))
    with pytest.raises(SystemExit):
        invoke(recovery_options)
    assert capsys.readouterr().out == ""
    recovery_options[recovery_options.index(claim_pin)] = binding["claim_sha256"]
    recovery_options[recovery_options.index(checkpoint_pin)] = binding["checkpoint_sha256"]
    evidence_before = _snapshot(builds)
    assert invoke(recovery_options)["recovery"]["failure_kind"] == "source_rejection"
    assert _snapshot(builds) == evidence_before and _snapshot(state) == before
    private_write(slot / "capacity.json", claim)
    with pytest.raises(SystemExit):
        invoke(recovery_options)
    assert capsys.readouterr().out == "" and _snapshot(state) == before

    before = _snapshot(state)
    plan["arms"][0]["instruction"] = "A different assignment."
    plan_path.write_bytes((json.dumps(plan, sort_keys=True) + "\n").encode())
    for bad in (options(), ["--worker-plan", str(plan_path)]):
        with pytest.raises(SystemExit):
            invoke(bad)
        assert capsys.readouterr().out == ""
        assert _snapshot(state) == before

    # Re-pin both exports so even a fabricated reviewer has consistent digests.
    state = tmp_path / "scope"
    state.mkdir(mode=0o700)
    base_args[-1] = str(state)
    plan["arms"][0]["instruction"] = spec["left"]["instruction"]
    affected = ["consumer.py", "left.py", "right.py"]
    context = operator / "context.json"
    private_write(context, _encode(dict(
        dependencies=[["consumer.py", "left.py"]], approved=[],
        ownership=[[name, "Reviewer"] for name in affected],
        coverage=[[name, "test_example.py"] for name in affected],
    )))
    context_pin = _digest(context.read_bytes())
    consumer, test = operator / "consumer.py", operator / "test_example.py"
    private_write(consumer, b"import left\n")
    private_write(test, b"pass\n")
    files[consumer.name] = _digest(consumer.read_bytes())
    preview.update(context_sha256=context_pin,
                   context_files_sha256=_digest(json.dumps(files, sort_keys=True).encode()))
    preview["review_plan"]["affected"] = affected

    def scoped_options(reviewer="Reviewer"):
        preview["review_plan"]["review"]["pending"] = [reviewer]
        private_write(preview_path, _encode(preview))
        for arm in plan["arms"]:
            arm["preview_sha256"] = _digest(preview_path.read_bytes())
        private_write(plan_path, _encode(plan))
        return options() + ["--context-file", str(context), "--scope-file", consumer.name, str(consumer),
                            "--scope-file", test.name, str(test)]

    def refuse_scope(args):
        before = _snapshot(state)
        with pytest.raises(SystemExit):
            invoke(args)
        assert capsys.readouterr().out == "" and _snapshot(state) == before

    original = context.read_bytes()
    private_write(context, _encode(dict(json.loads(original), approved=["Unrelated"])))
    context_pin = preview["context_sha256"] = _digest(context.read_bytes())
    refuse_scope(scoped_options())
    private_write(context, original)
    context_pin = preview["context_sha256"] = _digest(original)
    refuse_scope(scoped_options("Other reviewer"))
    args = scoped_options()
    refuse_scope(args[:-3])
    refuse_scope(args + args[-3:])
    private_write(test, b"wrong\n")
    refuse_scope(args)
    private_write(test, b"pass\n")
    from hermes_cli.factory_outcome import _git_blob_oid
    from tests.cli.test_factory_budget import receipt as quota_receipt

    prepare = Mock(wraps=factory_review._prepare_intake)
    monkeypatch.setattr(factory_review, "_prepare_intake", prepare)
    stdout = invoke(args, raw=True)
    scoped = json.loads(stdout)
    namespace, = prepare.call_args.args
    assert scoped["state"] == "review_required" and scoped["live_dispatch_authorized"] is False
    assert set(scoped["scope_files"]) == {consumer.name, test.name}
    for path in (consumer, test):
        entry = scoped["scope_files"][path.name]
        staged = state / entry["filename"]
        assert staged.parent == state and staged.read_bytes() == path.read_bytes()
        assert stat.S_IMODE(staged.stat().st_mode) == 0o600
        assert entry == dict(filename=staged.name, sha256=files[path.name])
    before = _snapshot(state)
    assert invoke(args) == scoped and _snapshot(state) == before

    # Stop at admission. Neither offer nor resume may repair missing evidence.
    receipt_pin = _digest(stdout)
    offer, resume_build = Mock(return_value=False), Mock(return_value=False)
    monkeypatch.setattr(private_preview, "serve_planned_build", offer)
    monkeypatch.setattr(private_preview, "resume_planned_build", resume_build)
    quota = _encode(quota_receipt(account_id="fixture-only"))
    image = _IMAGE.removeprefix("sha256:")
    sources = {arm["path"]: arm["source"].encode() for arm in plan["arms"]}

    def inspect_local(commit, paths):
        assert commit == base
        return _IMAGE, {path: ("100644", _git_blob_oid(sources[path]), sources[path]) for path in paths}

    def factory(command, *options, data):
        assert command == "check-context" and data == inputs["brief"]
        return inputs["plan"] if "--worker-plan" in options else preview_path.read_bytes()

    inputs = dict(brief=(state / scoped["filename"]).read_bytes(), plan=plan_path.read_bytes(),
                  plan_sha256=scoped["plan_sha256"], units=None, expected_tree=None,
                  context_sha256=context_pin, factory=factory, inspect_local=inspect_local,
                  local_image_sha256=image, quota=quota, quota_sha256=_digest(quota),
                  named_intake=(namespace, receipt_pin))

    def check_pair(valid=False):
        snapshot = _snapshot(tmp_path)
        for call, positional, extra in (
            (private_preview.serve_planned_join, (tmp_path / "offer", builds), dict(gateway_pid=os.getpid())),
            (private_preview.resume_planned_join, (builds,), dict(expect_sha256="c" * 64, previous_quota=quota)),
        ):
            if valid:
                assert call(*positional, **inputs, **extra) is False
            else:
                with pytest.raises((ValueError, FileNotFoundError)):
                    call(*positional, **inputs, **extra)
            assert _snapshot(tmp_path) == snapshot
        offer.assert_called_once()
        resume_build.assert_called_once()

    check_pair(valid=True)
    binding = offer.call_args.kwargs["_join_hold"][0]
    assert binding == resume_build.call_args.kwargs["_join_inputs_sha256"]
    assert binding != factory_review._join_inputs_sha256(None, None, context_pin, image)
    if sys.platform == "linux":
        # Exercise real no-replace publication, without a socket or worker.
        root = tmp_path / "ready"
        root.mkdir(mode=0o700)
        monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
        callback = Mock()
        def publish():
            return private_preview._commit_planned_build(
                Mock(), root, inputs["brief"], scoped["sha256"], scoped["plan_sha256"].encode(),
                callback, quota, _digest(quota), join_hold=offer.call_args.kwargs["_join_hold"],
            )
        accepted, claim_sha = publish()
        record = (root / scoped["sha256"] / "capacity.json").read_bytes()
        assert accepted and _digest(record) == claim_sha
        assert json.loads(record)["intake_receipt_sha256"] == receipt_pin
        assert publish() == (False, None)
        callback.assert_called_once_with(inputs["brief"], claim=("capacity.json", claim_sha))
    inputs["named_intake"] = (namespace, "d" * 64)
    check_pair()
    inputs["named_intake"] = (namespace, receipt_pin)
    private_write(test, b"wrong\n")
    check_pair()
    private_write(test, b"pass\n")
    sources["left.py"] = candidate
    plan["arms"][0].update(source=candidate.decode(), source_sha256=_digest(candidate))
    inputs.update(plan=_encode(plan), plan_sha256=_digest(_encode(plan)))
    check_pair()
    inputs.update(plan=plan_path.read_bytes(), plan_sha256=scoped["plan_sha256"])
    sources["left.py"] = source.encode()
    (state / scoped["scope_files"][test.name]["filename"]).unlink()
    check_pair()


def test_failed_reservation_binds_named_intake_before_and_after_rollover():
    from hermes_cli.factory_pro100 import _decision

    account, image, context, intake = (c * 64 for c in "abcd")
    week = timedelta(days=7)

    def row(now, used, resumed=False):
        window = dict(window_minutes=10080, used_percent=used, resets_at=int((now + week).timestamp()))
        return dict(assessed_at=now.isoformat(), budget=_decision(account, image, window, now, resumed=resumed))

    check = factory_review._check_failed_reservation
    ready = row(NOW, 10)
    with pytest.raises(ValueError):
        check(ready, None, context, intake)
    ready["intake_receipt_sha256"] = intake
    check(ready, None, context, intake)
    held, recovered = row(NOW, 100), row(NOW + week, 10, True)
    pin = factory_review._join_inputs_sha256(None, None, context, image, intake_pin=intake)
    for record in (held, recovered):
        record["budget"]["join_inputs_sha256"] = pin
    check(recovered, held, context, intake)
    for bad_context, bad_intake in ((account, intake), (context, account)):
        with pytest.raises(ValueError):
            check(recovered, held, bad_context, bad_intake)
    with pytest.raises(ValueError):
        check({"budget": {"decision": "ready"}}, held, context, intake)
    held["budget"]["join_inputs_sha256"] = account
    with pytest.raises(ValueError):
        check(recovered, held, context, intake)
