from argparse import ArgumentParser, Namespace
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from shutil import copytree
import socket
import sys
import tarfile

import pytest

from hermes_cli import factory_review, private_preview
from hermes_cli.factory_budget import assess_budget
from tests.cli.test_factory_armed_build import _request_build, directory
from tests.cli.test_factory_budget import NOW, receipt
from tests.cli.test_factory_outcome import _BATCH, _IMAGE, _fixture as _generation_files


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


@pytest.fixture
def join(tmp_path):
    run = tmp_path / "join"
    run.mkdir(mode=0o700)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    assignments = {"left": ["left.py"], "right": ["right.py"]}
    units = ["1" * 40, "2" * 40]
    common = dict(task_id="synthetic", base="a" * 40, units=units,
                  brief_sha256="b" * 64, context_files_sha256="c" * 64,
                  preview_sha256="d" * 64, assignments=assignments,
                  state="review_required", live_dispatch_authorized=False)
    plan = dict(common, expected_tree="e" * 40, root="/synthetic/repository",
                run="/synthetic/run", context_path="map.json", context_sha256="f" * 64,
                sources={"offline_factory_change_source.py": "0" * 64,
                         "offline_factory_parallel.py": "0" * 64,
                         "offline_factory_review_plan.py": "0" * 64,
                         "run_offline_factory_profile.py": "0" * 64})
    patches = {slot: (f"diff --git a/{slot}.py b/{slot}.py\n"
                      f"--- a/{slot}.py\n+++ b/{slot}.py\n@@ -1 +1 @@\n-old\n+new\n").encode()
               for slot in assignments}
    jobs = {slot: dict(started_ns=10, finished_ns=20, status="ok",
                       value=dict(commit=unit, paths=assignments[slot], sha256=_digest(patches[slot])))
            for slot, unit in zip(assignments, units)}
    files = {"plan.json": _json(plan), "build.started": b"reserved once\n",
             "build-batch.json": _json(dict(jobs=jobs, wall_seconds=1.0, workers=2)),
             **{f"{slot}.patch": patch for slot, patch in patches.items()},
             "join.started": b"reserved once\n",
             "joined.patch": patches["left"] + patches["right"]}
    checkpoint_names = ("plan.json", "build.started", "build-batch.json", "left.patch", "right.patch")
    checkpoint = _digest(json.dumps({name: _digest(files[name]) for name in checkpoint_names},
                                    sort_keys=True).encode())
    review_plan = dict(affected=["left.py", "right.py"],
                       review=dict(pending=["left.py", "right.py"], unassigned=[], unmapped=[]),
                       tests=dict(selected=["test_left.py", "test_right.py"], full_suite=False, unmapped=[]))
    result = dict(common, tree=plan["expected_tree"], checkpoint_sha256=checkpoint,
                  patch_sha256=_digest(files["joined.patch"]), review_plan=review_plan,
                  candidate_executed=False, tests_executed=False)
    files["result.json"] = _json(result)
    for name, data in files.items():
        (run / name).write_bytes(data)
    return Namespace(action="review", run=run, state_dir=state, manifest_sha256=None,
                     join_sha256=_digest(files["result.json"]), quota=None, quota_sha256=None,
                     previous_quota=None, expect_sha256=None)


def _run(join, action="review", *, now=NOW, **overrides):
    return factory_review.run(Namespace(**dict(vars(join), action=action, **overrides)), now=now)


def test_join_review_and_status_are_idempotent_without_claiming_tests_passed(join):
    result = _run(join)
    assert result["phase"] == result["state"] == "review_required"
    assert result["live_dispatch_authorized"] is False
    assert result["comparison"] is None
    assert result["order"] == ["test_left.py", "test_right.py"]
    assert result["outcome"]["kind"] == "commit_join"
    assert result["outcome"]["tests_executed"] is False
    assert set(result["outcome"]["workers"]) == {"left", "right"}
    assert _run(join)["receipt_sha256"] == result["receipt_sha256"]
    assert _run(join, "status", expect_sha256=result["receipt_sha256"]) == result


def test_ambiguous_pins_and_prioritization_are_refused(join):
    with pytest.raises(ValueError):
        _run(join, manifest_sha256="0" * 64)
    assert not list(join.state_dir.iterdir())
    result = _run(join)
    state, = join.state_dir.iterdir()
    before = state.read_bytes()
    with pytest.raises(ValueError):
        _run(join, "prioritize", expect_sha256=result["receipt_sha256"])
    assert state.read_bytes() == before


@pytest.mark.parametrize("name", ["result.json", "left.patch", "joined.patch"])
def test_tampering_refused_without_state_write(join, name):
    path = join.run / name
    path.write_bytes(path.read_bytes() + b"tampered\n")
    with pytest.raises(ValueError):
        _run(join)
    assert not list(join.state_dir.iterdir())


def test_unsigned_successor_refused_without_state_write(join):
    (join.run / "successor-batch.json").write_bytes(b"{}\n")
    with pytest.raises(ValueError):
        _run(join)
    assert not list(join.state_dir.iterdir())


def test_historical_capacity_hold_can_resume_join_review(join, tmp_path):
    previous_at = NOW - timedelta(minutes=10)
    previous = tmp_path / "previous.json"
    blocked = _json(receipt(sample=previous_at, account_id="test-account", five_hour=100,
                            five_hour_reset=int(NOW.timestamp()) - 60))
    previous.write_bytes(blocked)
    waiting = _run(join, now=previous_at, quota=previous, quota_sha256=_digest(blocked))
    assert waiting["phase"] == "waiting_for_capacity"
    assert waiting["order"] == []
    current = tmp_path / "current.json"
    recovered = _json(receipt(account_id="test-account"))
    current.write_bytes(recovered)
    resumed = _run(join, "resume", expect_sha256=waiting["receipt_sha256"], quota=current,
                   quota_sha256=_digest(recovered), previous_quota=previous)
    assert resumed["phase"] == "review_required"
    assert resumed["comparison"] is None
    assert resumed["order"] == ["test_left.py", "test_right.py"]
    assert resumed["outcome"]["tests_executed"] is False


def _worker_plan(joined_plan, *, mismatch=None):
    identity = {key: joined_plan[key] for key in ("task_id", "base", "brief_sha256", "preview_sha256")}
    if mismatch == "task_id":
        identity["task_id"] = "another-task"
    if mismatch == "brief_sha256":
        identity["brief_sha256"] = "0" * 64
    assignments = joined_plan["assignments"]
    if mismatch == "assignment":
        assignments = {"left": assignments["right"], "right": assignments["left"]}
    offline = dict(state="review_required", live_dispatch_authorized=False)
    arms = []
    for slot, (path,) in assignments.items():
        source = f"# synthetic {slot}\n"
        arms.append(dict(
            slot=slot, path=path, source=source, source_sha256=_digest(source.encode()),
            instruction="Return an integer.", output_format="function-v1", **identity, **offline,
        ))
    return _json(dict(workers=2, arms=arms, budget={"generation": 2}, **offline)), identity


def _build_lineage_inputs(join, *, decision="ready", mismatch=None,
                          capacity_fields=None, resume_fields=None):
    if getattr(join, "generation_plan_sha256", None) is not None:
        plan = (join.run / "plan").read_bytes()
        identity = json.loads(plan)["arms"][0]
    else:
        joined_plan = json.loads((join.run / "plan.json").read_bytes())
        plan, identity = _worker_plan(joined_plan, mismatch=mismatch)
    worker_plan = join.run.parent / "worker-plan.json"
    worker_plan.write_bytes(plan)
    worker_plan.chmod(0o600)
    plan_pin, brief_pin = _digest(plan), identity["brief_sha256"]

    admission = join.run.parent / "admission"
    slot = admission / brief_pin
    admission.mkdir(mode=0o700)
    slot.mkdir(mode=0o700)
    account = "synthetic-plus-account"
    current = _json(receipt(account_id=account))
    current_pin = _digest(current)
    previous_at = NOW - timedelta(minutes=10)
    previous = _json(receipt(
        sample=previous_at, account_id=account, five_hour=100,
        five_hour_reset=int(NOW.timestamp()) - 60,
    ))
    previous_pin = _digest(previous)
    if decision == "ready":
        quota, quota_pin, assessed_at = current, current_pin, NOW
    else:
        quota, quota_pin, assessed_at = previous, previous_pin, previous_at
    budget = private_preview._build_budget(quota, quota_pin, assessed_at)
    budget.update(capacity_fields or {})
    capacity = slot / "capacity.json"
    claim = capacity
    resumed_from = None
    fd = os.open(slot, os.O_DIRECTORY | os.O_RDONLY)
    try:
        original = private_preview._capacity_record(fd, brief_pin, plan_pin, budget, assessed_at)
        capacity.write_bytes(factory_review._encode(original))
        capacity.chmod(0o600)
        if decision == "recovered":
            recovered = assess_budget(
                current, expected_sha256=current_pin, now=NOW, require_account=True,
                previous=previous, previous_sha256=previous_pin,
            )
            assert recovered["decision"] == "recovered"
            resume = private_preview._capacity_record(
                fd, brief_pin, plan_pin,
                dict(recovered, receipt_sha256=current_pin, **(resume_fields or {})), NOW,
            )
            resumed_from = _digest(capacity.read_bytes())
            claim = slot / "resume.json"
            claim.write_bytes(factory_review._encode(dict(resume, resumed_from=resumed_from)))
            claim.chmod(0o600)
    finally:
        os.close(fd)
    claim_pin = _digest(claim.read_bytes())
    return (
        dict(worker_plan=worker_plan, build_claim=claim, build_claim_sha256=claim_pin),
        dict(worker_plan_sha256=plan_pin, claim_sha256=claim_pin,
             brief_sha256=brief_pin, resumed_from=resumed_from),
    )


def _replace_claim(path):
    record = json.loads(path.read_bytes())
    # Keep the assessment instant and quota valid while changing the publication bytes.
    record["assessed_at"] = NOW.astimezone(timezone(timedelta(hours=1))).isoformat()
    changed = factory_review._encode(record)
    path.write_bytes(changed)
    return _digest(changed)


def _assert_join_rejected_before_admission(directory, join, monkeypatch, inputs):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid join inputs reached build admission")

    quota = _json(receipt(account_id="synthetic-plus-account"))
    with monkeypatch.context() as patch:
        patch.setattr(private_preview, "serve_planned_build", unexpected)
        patch.setattr(private_preview, "resume_planned_build", unexpected)
        with pytest.raises(ValueError):
            private_preview.serve_planned_join(
                directory, join.state_dir, gateway_pid=os.getpid(), **inputs,
            )
        with pytest.raises(ValueError):
            private_preview.resume_planned_join(
                join.state_dir, **inputs, expect_sha256="1" * 64,
                previous_quota=quota, quota=quota, quota_sha256=_digest(quota),
            )
    assert not list(join.state_dir.iterdir()) and not list(directory.iterdir())


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "O_TMPFILE"),
    reason="requires Linux local peer credentials and anonymous files",
)
@pytest.mark.parametrize("unit_receipt", [
    "ok", "ready", "held", "changed-capacity", "failed", "wrong-commit", "generated-repair", "unmapped",
    "lesson-pin",
])
def test_operator_join_only_reviews_both_frozen_units(directory, join, unit_receipt, monkeypatch):
    artifacts = {path.name: path.read_bytes() for path in join.run.iterdir()}
    brief = b'{"task_id":"synthetic"}'
    brief_pin = _digest(brief)
    reservation = join.state_dir / brief_pin
    run, review = reservation / "join", reservation / "review"
    joined_plan = json.loads(artifacts["plan.json"])
    result = json.loads(artifacts["result.json"])
    if unit_receipt == "unmapped":
        result["review_plan"]["tests"]["full_suite"] = True
    impact = _json({
        "context_files_sha256": joined_plan["context_files_sha256"],
        "review_plan": result["review_plan"],
        "state": "review_required", "live_dispatch_authorized": False,
    })
    identity = dict(brief_sha256=brief_pin, preview_sha256=_digest(impact))
    joined_plan.update(identity, run=str(run), context_path="context.json")
    result.update(identity)
    artifacts["plan.json"] = _json(joined_plan)
    plan, _ = _worker_plan(joined_plan)
    if unit_receipt == "generated-repair":
        plan = _json(dict(json.loads(plan), budget={"generation": 2, "output_repair": 1}))
    pin = _digest(plan)
    units = tuple(joined_plan["units"])
    batch = json.loads(artifacts["build-batch.json"])
    if unit_receipt == "failed":
        batch["jobs"]["right"]["status"] = "error"
    elif unit_receipt == "wrong-commit":
        batch["jobs"]["right"]["value"]["commit"] = "3" * 40
    artifacts["build-batch.json"] = _json(batch)
    prepared = ("plan.json", "build.started", "build-batch.json", "left.patch", "right.patch")
    # Keep the checkpoint valid even when the required unit receipt is invalid.
    checkpoint = _digest(json.dumps({name: _digest(artifacts[name]) for name in prepared},
                                    sort_keys=True).encode())
    result["checkpoint_sha256"] = checkpoint
    artifacts["result.json"] = _json(result)
    phases = []

    def factory(command, *arguments, data=b""):
        args = tuple(os.fspath(arg) for arg in arguments)
        if command == "check-context":
            assert data == brief
            return plan if "--worker-plan" in args else impact
        assert reservation.is_dir()
        assert args[args.index("--run") + 1] == str(run)
        if command == "read-join":
            phases.append("readback")
            assert args[args.index("--result-sha256") + 1] == _digest(artifacts["result.json"])
            return artifacts["joined.patch"]
        assert command == "build-join" and data == brief
        start = args.index("--units") + 1
        assert args[start:start + 2] == units
        assert args[args.index("--expect-tree") + 1] == joined_plan["expected_tree"]
        if "--prepare-only" in args:
            phases.append("prepare")
            run.mkdir(mode=0o700)
            for name in prepared:
                (run / name).write_bytes(artifacts[name])
            return _json(dict(state="awaiting_join", live_dispatch_authorized=False,
                              checkpoint_sha256=checkpoint))
        phases.append("resume")
        assert args[args.index("--resume-sha256") + 1] == checkpoint
        for name in ("join.started", "joined.patch", "result.json"):
            (run / name).write_bytes(artifacts[name])
        return artifacts["result.json"]

    inputs = dict(brief=brief, plan=plan, plan_sha256=pin, units=units,
                  expected_tree=joined_plan["expected_tree"],
                  context_sha256=joined_plan["context_sha256"], factory=factory)
    if unit_receipt == "lesson-pin":
        _assert_join_rejected_before_admission(
            directory, join, monkeypatch, dict(inputs, lesson_review_sha256="1" * 64),
        )
        assert not phases
        return
    if unit_receipt == "changed-capacity":
        reserve = private_preview._reserve_planned_build

        def replace_capacity(*args, **kwargs):
            accepted, published_pin = reserve(*args, **kwargs)
            if accepted:
                assert _replace_claim(reservation / "capacity.json") != published_pin
            return accepted, published_pin

        monkeypatch.setattr(private_preview, "_reserve_planned_build", replace_capacity)

    with ThreadPoolExecutor(1) as executor:
        def submit(**options):
            return executor.submit(
                private_preview.serve_planned_join, directory, join.state_dir,
                gateway_pid=os.getpid(), timeout=5, **inputs, **options,
            )

        if unit_receipt == "held":
            now = NOW - timedelta(minutes=30)
            reset = int((now + timedelta(minutes=1)).timestamp())
            account = "synthetic-plus-account"
            blocked = _json(receipt(sample=now, account_id=account, five_hour=100, five_hour_reset=reset))
            monkeypatch.setattr(private_preview, "_budget_now", lambda: now)
            pins = []
            budget = dict(quota=blocked, quota_sha256=_digest(blocked))
            for options in ({}, dict(budget, recovery=Future())):
                with pytest.raises(ValueError):
                    submit(on_hold=pins.append, **options).result(timeout=3)
                assert not reservation.exists() and not list(directory.iterdir()) and not pins and not phases

            operation = submit(**budget, on_hold=pins.append)
            _request_build(directory, operation, pin, "held")
            assert operation.result(timeout=5) is None
            capacity = reservation / "capacity.json"
            held = capacity.read_bytes()
            assert pins == [_digest(held)]
            assert json.loads(held)["phase"] == "waiting_for_capacity"
            assert not phases and not list(directory.iterdir())
            before_resume = _snapshot(reservation)

            operation = submit()
            _request_build(directory, operation, pin, "reserved")
            assert operation.result(timeout=5) is False

            fresh = _json(receipt(account_id=account))
            recovery = dict(expect_sha256=pins[0], previous_quota=blocked,
                            quota=fresh, quota_sha256=_digest(fresh))
            now = NOW - timedelta(minutes=29, seconds=30)
            no_rollover = _json(receipt(sample=now, account_id=account, five_hour_reset=reset))
            with pytest.raises(ValueError):
                private_preview.resume_planned_join(
                    join.state_dir, **inputs,
                    **dict(recovery, quota=no_rollover, quota_sha256=_digest(no_rollover)),
                )

            now = NOW
            stale = _json(receipt(sample=NOW - timedelta(minutes=20), account_id=account))
            for overrides in (dict(units=(units[0], "3" * 40)), dict(expected_tree="4" * 40),
                              dict(quota=stale, quota_sha256=_digest(stale))):
                with pytest.raises(ValueError):
                    private_preview.resume_planned_join(
                        join.state_dir, **{**inputs, **recovery, **overrides},
                    )
            with pytest.raises(ValueError):
                private_preview.resume_planned_build(
                    join.state_dir, brief=brief, plan=plan, plan_sha256=pin,
                    build=lambda _: pytest.fail("generic build resumed a bound join hold"), **recovery,
                )
            assert not phases and _snapshot(reservation) == before_resume

            verdict = private_preview.resume_planned_join(join.state_dir, **inputs, **recovery)
            assert capacity.read_bytes() == held
            after_resume = _snapshot(reservation)
            with pytest.raises(ValueError):
                private_preview.resume_planned_join(join.state_dir, **inputs, **recovery)
            assert _snapshot(reservation) == after_resume
        else:
            if unit_receipt in ("ready", "changed-capacity"):
                monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
                ready = _json(receipt(account_id="synthetic-plus-account"))
                operation = submit(quota=ready, quota_sha256=_digest(ready))
            else:
                operation = submit()
            if unit_receipt in ("generated-repair", "unmapped"):
                with pytest.raises(ValueError):
                    operation.result(timeout=3)
                assert not reservation.exists() and not list(directory.iterdir()) and not phases
                return
            _request_build(directory, operation, pin, "accepted")
            if unit_receipt not in ("ok", "ready"):
                with pytest.raises(ValueError):
                    operation.result(timeout=5)
                assert not list(review.glob("*.json"))
                if unit_receipt == "changed-capacity":
                    before = _snapshot(reservation)
                    operation = submit()
                    _request_build(directory, operation, pin, "reserved")
                    assert operation.result(timeout=5) is False
                    assert _snapshot(reservation) == before
                else:
                    assert phases and phases[0] == "prepare"
                return
            verdict = operation.result(timeout=5)

        assert verdict["phase"] == "review_required"
        assert verdict["live_dispatch_authorized"] is False
        assert verdict["outcome"]["candidate_executed"] is verdict["outcome"]["tests_executed"] is False
        assert tuple(verdict["outcome"]["workers"][slot]["commit"] for slot in ("left", "right")) == units
        receipt_path = review / f"{_digest(artifacts['plan.json'])}.json"
        saved = receipt_path.read_bytes()
        assert _digest(saved) == verdict["receipt_sha256"]
        status = dict(run=run, state_dir=review, join_sha256=_digest(artifacts["result.json"]),
                      expect_sha256=verdict["receipt_sha256"])
        if unit_receipt in ("ready", "held"):
            resumed = unit_receipt == "held"
            claim = reservation / ("resume.json" if resumed else "capacity.json")
            claim_pin = _digest(claim.read_bytes())
            lineage = dict(worker_plan_sha256=pin, claim_sha256=claim_pin, brief_sha256=brief_pin,
                           resumed_from=pins[0] if resumed else None)
            if resumed:
                lineage.update(_join_binding(Namespace(run=run)))
            assert verdict["build_lineage"] == json.loads(saved)["build_lineage"] == lineage

            worker_plan = join.run.parent / "admitted-plan.json"
            worker_plan.write_bytes(plan)
            worker_plan.chmod(0o600)
            options = dict(worker_plan=worker_plan, build_claim=claim, build_claim_sha256=claim_pin)
            before = _snapshot(reservation)
            assert _run(join, "status", **status, **options) == verdict
            for missing in (None, *options):
                supplied = {} if missing is None else {
                    key: value for key, value in options.items() if key != missing
                }
                with pytest.raises(ValueError):
                    _run(join, "status", **status, **supplied)
            assert _snapshot(reservation) == before

            alternate_pin = _replace_claim(claim)
            assert alternate_pin != claim_pin
            changed = _snapshot(reservation)
            with pytest.raises(ValueError):
                _run(join, "status", **status, **dict(options, build_claim_sha256=alternate_pin))
            assert _snapshot(reservation) == changed
        else:
            assert "build_lineage" not in json.loads(saved)
            assert _run(join, "status", **status) == verdict

        operation = submit()
        _request_build(directory, operation, pin, "reserved")
        assert operation.result(timeout=5) is False
        assert phases == ["prepare", "resume", "readback"]


def _snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("decision", ["ready", "recovered"])
def test_join_status_links_independently_pinned_build_claim(join, decision):
    reviewed = _run(join)
    args, lineage = _build_lineage_inputs(join, decision=decision)
    before = _snapshot(join.run.parent)
    linked = _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert linked == dict(reviewed, build_lineage=lineage)
    assert linked["outcome"]["plan_sha256"] != lineage["worker_plan_sha256"]
    assert _run(join, "status", expect_sha256=reviewed["receipt_sha256"]) == reviewed
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("mismatch", ["task_id", "assignment", "brief_sha256"])
def test_join_status_rejects_different_worker_lineage_with_matching_pins(join, mismatch):
    reviewed = _run(join)
    args, _ = _build_lineage_inputs(join, mismatch=mismatch)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("artifact", ["claim", "worker_plan", "held_capacity"])
def test_join_status_rejects_tampered_build_artifacts(join, artifact):
    reviewed = _run(join)
    args, _ = _build_lineage_inputs(join, decision="recovered" if artifact == "held_capacity" else "ready")
    paths = {
        "claim": args["build_claim"],
        "worker_plan": args["worker_plan"],
        "held_capacity": args["build_claim"].with_name("capacity.json"),
    }
    path = paths[artifact]
    if artifact == "worker_plan":
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        record = json.loads(path.read_bytes())
        record["budget"]["receipt_sha256"] = "7" * 64
        path.write_bytes(factory_review._encode(record))
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


def test_join_status_rejects_unclaimed_build(join):
    reviewed = _run(join)
    args, _ = _build_lineage_inputs(join, decision="hold")
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("missing", ["worker_plan", "build_claim", "build_claim_sha256"])
def test_join_status_rejects_partial_build_claim_arguments(join, missing):
    reviewed = _run(join)
    args, _ = _build_lineage_inputs(join)
    del args[missing]
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


def test_build_claim_arguments_require_existing_join_status(join):
    args, _ = _build_lineage_inputs(join)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "review", **args)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256="0" * 64, **args)
    assert _snapshot(join.run.parent) == before


def _git_blob_id(content):
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


def _generated_join(join, *, different_worker_output=False, files=None, selected_tests=None):
    run = join.run.with_name("generated")
    run.mkdir(mode=0o700)
    join_path = join.run.rename(run / "join")
    if files is None:
        files = _generation_files()
    for name, data in files.items():
        path = run / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)

    generation_plan = json.loads(files["plan"])
    plan = json.loads((join_path / "plan.json").read_bytes())
    result = json.loads((join_path / "result.json").read_bytes())
    if selected_tests is not None:
        result["review_plan"]["tests"]["selected"] = selected_tests
    batch = json.loads((join_path / "build-batch.json").read_bytes())
    first_arm = generation_plan["arms"][0]
    identity = {key: first_arm[key] for key in ("task_id", "base", "brief_sha256", "preview_sha256")}
    identity.update(units=None, generation_batch_sha256=_digest(files["generation/generation-batch.json"]))
    if "output_repair" in generation_plan["budget"]:
        identity["output_repair"] = generation_plan["budget"]["output_repair"]
    plan.update(identity, expected_tree=None)
    result.update(identity)

    patches = {}
    for arm in generation_plan["arms"]:
        slot, path = arm["slot"], arm["path"]
        source = arm["source"].encode()
        output = files[f"generation/{slot}/generation.stdout"]
        if different_worker_output and slot == "left":
            output = output.replace(b"return 0", b"return 9")
        appended = b"\n\n" + output
        content = source + appended
        old_oid, new_oid = _git_blob_id(source), _git_blob_id(content)
        lines = appended.splitlines(keepends=True)
        header = (f"diff --git a/{path} b/{path}\nindex {old_oid}..{new_oid} 100644\n"
                  f"--- a/{path}\n+++ b/{path}\n@@ -1 +1,{1 + len(lines)} @@\n").encode()
        patch = header + b" " + source + b"".join(b"+" + line for line in lines)
        patches[slot] = patch
        batch["jobs"][slot]["value"] = dict(paths=[path], sha256=_digest(patch),
                                            content_sha256=_digest(content))
        (join_path / f"{slot}.patch").write_bytes(patch)

    (join_path / "plan.json").write_bytes(_json(plan))
    (join_path / "build-batch.json").write_bytes(_json(batch))
    checkpoint_names = ("plan.json", "build.started", "build-batch.json", "left.patch", "right.patch")
    checkpoint_pins = {name: _digest((join_path / name).read_bytes()) for name in checkpoint_names}
    patch = patches["left"] + patches["right"]
    (join_path / "joined.patch").write_bytes(patch)
    result.update(checkpoint_sha256=_digest(json.dumps(checkpoint_pins, sort_keys=True).encode()),
                  patch_sha256=_digest(patch))
    result_bytes = _json(result)
    (join_path / "result.json").write_bytes(result_bytes)
    return Namespace(**dict(vars(join), run=run, join_sha256=_digest(result_bytes),
                            generation_plan_sha256=_digest(files["plan"])))


def _join_binding(join, **overrides):
    generated = getattr(join, "generation_plan_sha256", None) is not None
    plan_path = join.run / ("join/plan.json" if generated else "plan.json")
    plan = json.loads(plan_path.read_bytes())
    inputs = {key: plan[key] for key in ("units", "expected_tree", "context_sha256")}
    inputs["local_image_sha256"] = _IMAGE.removeprefix("sha256:") if generated else None
    inputs.update(overrides)
    return {"join_inputs_sha256": _digest(factory_review._encode(inputs))}


@pytest.mark.parametrize("generated", [False, True], ids=["commit", "generated"])
def test_join_status_projects_verified_transfer_binding(join, generated):
    if generated:
        join = _generated_join(join, files=_generation_files(with_initial=False))
    reviewed = _run(join)
    binding = _join_binding(join)
    args, lineage = _build_lineage_inputs(
        join, decision="recovered", capacity_fields=binding, resume_fields=binding,
    )
    before = _snapshot(join.run.parent)
    linked = _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert linked == dict(reviewed, build_lineage=dict(lineage, **binding))
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize(("field", "value"), [
    ("units", ["1" * 40, "3" * 40]),
    ("expected_tree", "4" * 40),
    ("context_sha256", "5" * 64),
    ("local_image_sha256", "6" * 64),
], ids=["units", "tree", "context", "generated-image"])
def test_join_status_rejects_transfer_bound_to_different_inputs(join, field, value):
    if field == "local_image_sha256":
        join = _generated_join(join, files=_generation_files(with_initial=False))
    reviewed = _run(join)
    binding = _join_binding(join, **{field: value})
    args, _ = _build_lineage_inputs(
        join, decision="recovered", capacity_fields=binding, resume_fields=binding,
    )
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize(("held", "recovered"), [
    (False, True), (True, False), (None, None),
], ids=["missing-hold-binding", "missing-resume-binding", "null-bindings"])
def test_join_status_rejects_incomplete_or_null_transfer_binding(join, held, recovered):
    reviewed = _run(join)
    fields = {False: {}, True: _join_binding(join), None: {"join_inputs_sha256": None}}
    args, _ = _build_lineage_inputs(
        join, decision="recovered", capacity_fields=fields[held], resume_fields=fields[recovered],
    )
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


def test_generated_join_reviews_and_rechecks_both_original_workers(join):
    args = _generated_join(join)
    reviewed = _run(args)
    assert reviewed["phase"] == reviewed["state"] == "review_required"
    assert reviewed["live_dispatch_authorized"] is False
    assert reviewed["comparison"] is None
    assert reviewed["order"] == ["test_left.py", "test_right.py"]
    outcome = reviewed["outcome"]
    assert outcome["kind"] == "generated_join"
    assert outcome["candidate_executed"] is outcome["tests_executed"] is False
    plan_pin = _digest((args.run / "join/plan.json").read_bytes())
    assert outcome["plan_sha256"] == plan_pin
    assert set(args.state_dir.iterdir()) == {args.state_dir / f"{plan_pin}.json"}
    assert set(outcome["workers"]) == {"left", "right"}
    generation = outcome["generation"]
    assert generation["plan_sha256"] == args.generation_plan_sha256
    assert generation["batch_sha256"] == _digest((args.run / "generation/generation-batch.json").read_bytes())
    for arm in json.loads((args.run / "plan").read_bytes())["arms"]:
        slot = arm["slot"]
        worker = outcome["workers"][slot]
        generated_worker = generation["workers"][slot]
        evidence = args.run / "generation" / slot
        output = (evidence / "generation.stdout").read_bytes()
        assert worker["path"] == arm["path"]
        assert worker["patch_sha256"] == _digest((args.run / "join" / f"{slot}.patch").read_bytes())
        assert worker["content_sha256"] == _digest(arm["source"].encode() + b"\n\n" + output)
        assert generated_worker["output_sha256"] == _digest(output)
        assert generated_worker["observed_inspection_sha256"] == {
            kind: _digest((evidence / f"generation.{kind}.json").read_bytes())
            for kind in ("inspect", "after")
        }
    before = _snapshot(args.state_dir)
    assert _run(args) == reviewed
    assert _run(args, "status", expect_sha256=reviewed["receipt_sha256"]) == reviewed
    assert _snapshot(args.state_dir) == before

    inspection = args.run / "generation/left/generation.after.json"
    inspection.write_bytes(inspection.read_bytes() + b"\n")
    with pytest.raises(ValueError):
        _run(args, "status", expect_sha256=reviewed["receipt_sha256"])
    assert _snapshot(args.state_dir) == before


def test_generated_join_rejects_repinned_patch_from_different_output(join):
    args = _generated_join(join, different_worker_output=True)
    with pytest.raises(ValueError):
        _run(args)
    assert not list(args.state_dir.iterdir())


def test_generated_join_requires_explicit_generation_opt_in(join):
    args = _generated_join(join)
    with pytest.raises(ValueError):
        _run(args, generation_plan_sha256=None)
    with pytest.raises(ValueError):
        _run(args, run=args.run / "join", generation_plan_sha256=None)
    assert not list(args.state_dir.iterdir())


def _lesson_record_digest(record):
    return _digest(json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _reviewed_lesson_files(files, *, slot="left", defect=None):
    plan = json.loads(files["plan"])
    task = plan["arms"][0]["task_id"]
    brief_arms = {
        arm["slot"]: dict(slot=arm["slot"], paths=[arm["path"]], instruction=arm["instruction"])
        for arm in plan["arms"]
    }
    guided = brief_arms[slot]
    text = "Check the zero case before returning a count."
    failed, passed = "1" * 64, "2" * 64
    provenance = dict(
        base="3" * 40, context_sha256="4" * 64, draft_sha256="5" * 64,
        previous_units=["6" * 40, "7" * 40], current_units=["6" * 40, "8" * 40],
        comparison=dict(fixed=["test_count.py"], regressed=[], still_failing=[],
                        previous_execution_sha256=failed),
        result_sha256="9" * 64, tree="a" * 40, execution_sha256=passed,
        tests={"test_count.py": "b" * 64},
        outcomes_verified_by_ci=False, live_dispatch_authorized=False,
    )
    proposal = dict(
        scope="offline_factory_repair_observation", state="review_required", author="Example Writer",
        manifest_sha256=_lesson_record_digest(provenance),
        lesson=dict(task_id="prior-count", lesson_id="check-zero", text=text, tags=["count"],
                    failed_receipt_sha256=failed, passed_receipt_sha256=passed,
                    offline_provenance=provenance),
    )
    review = dict(
        reviewer="example writer" if defect == "same-author" else "Example Reviewer",
        task=task, slot=slot, path=guided["paths"][0],
        instruction_sha256=_digest(guided["instruction"].encode()),
        proposal_sha256=_lesson_record_digest(proposal), verdict="approve",
        state="review_required", live_dispatch_authorized=False,
    )
    if defect == "wrong-assignment":
        review["path"] = "unassigned.py"
    lesson_pin = _lesson_record_digest(review)
    reference = dict(reference=text, reference_sha256=_digest(text.encode()))
    expected = dict(slot=slot, lesson_review_sha256=lesson_pin,
                    lesson_proposal_sha256=review["proposal_sha256"],
                    reference_sha256=reference["reference_sha256"])
    if defect == "unreviewed-reference":
        guided.update(reference)
    else:
        guided.update(lesson_proposal=proposal, lesson_review=review, lesson_review_sha256=lesson_pin)
    brief = _json(dict(task_id=task, arms=list(brief_arms.values()), output_format="function-v1"))
    files["generation/brief.json"] = brief
    for arm in plan["arms"]:
        arm["brief_sha256"] = _digest(brief)
        if arm["slot"] == slot:
            arm.update(reference)
            if defect != "unreviewed-reference":
                arm.update(lesson_review_sha256=lesson_pin, lesson_proposal_sha256=review["proposal_sha256"])
            if defect == "plan-reference":
                arm["reference"] = "Check the one case before returning a count."
                arm["reference_sha256"] = _digest(arm["reference"].encode())
            if defect == "plan-review-pin":
                arm["lesson_review_sha256"] = "0" * 64
    _bind_generation_plan(files, plan)
    return expected


def _bind_generation_plan(files, plan, *, render_reference=True):
    files["plan"] = files["generation/plan.json"] = _json(plan)
    batch = json.loads(files[_BATCH])
    for arm in plan["arms"]:
        worker = arm["slot"]
        result = batch["jobs"][worker]["value"]
        result["plan_sha256"] = _digest(files["plan"])
        if render_reference and "reference" in arm:
            prompt = files[f"generation/{worker}/prompt.txt"].replace(
                arm["instruction"].encode(),
                f'Reference only. Do not reproduce:\n{arm["reference"]}\nTask:\n{arm["instruction"]}'.encode(),
            )
            files[f"generation/{worker}/prompt.txt"] = prompt
            result["prompt_sha256"] = _digest(prompt)
        result["output_sha256"] = _digest(files[f"generation/{worker}/generation.stdout"])
        files[f"generation/{worker}/result.json"] = _json(result)
    files[_BATCH] = _json(batch)


def _reviewed_lesson_join(join, *, slot="left", defect=None):
    files = _generation_files(with_initial=False)
    expected = _reviewed_lesson_files(files, slot=slot, defect=defect)
    args = _generated_join(join, files=files)
    if defect == "misplaced-brief":
        (args.run / "generation/brief.json").rename(args.run / "brief.json")
    elif defect == "brief-digest":
        (args.run / "generation/brief.json").write_bytes(files["generation/brief.json"] + b"\n")
    return args, expected


@pytest.mark.parametrize("slot", ["left", "right"])
def test_reviewed_lesson_generated_join_review_and_status(join, slot, capsys):
    from hermes_cli.main import _add_factory_arguments, cmd_factory

    args, lesson = _reviewed_lesson_join(join, slot=slot)
    parser = ArgumentParser()
    _add_factory_arguments(parser)
    flags = [
        "--run", str(args.run), "--state-dir", str(args.state_dir),
        "--join-sha256", args.join_sha256, "--generation-plan-sha256", args.generation_plan_sha256,
        "--lesson-review-sha256", lesson["lesson_review_sha256"],
    ]
    before_inputs = _snapshot(args.run)
    cmd_factory(parser.parse_args(["review", *flags]))
    stdout = capsys.readouterr().out
    reviewed = json.loads(stdout)
    assert reviewed["phase"] == reviewed["state"] == "review_required"
    assert reviewed["live_dispatch_authorized"] is False
    outcome = reviewed["outcome"]
    assert outcome["kind"] == "generated_join"
    assert outcome["candidate_executed"] is outcome["tests_executed"] is False
    assert set(outcome["workers"]) == {"left", "right"}
    assert outcome["lesson"] == lesson
    before_state = _snapshot(args.state_dir)
    (receipt_path,) = args.state_dir.iterdir()
    assert json.loads(receipt_path.read_bytes())["outcome"]["lesson"] == lesson
    for private in ("Example Writer", "Example Reviewer", "Check the zero case before returning a count."):
        assert private not in stdout
        assert private.encode() not in receipt_path.read_bytes()
    status_flags = ["status", *flags, "--expect-sha256", reviewed["receipt_sha256"]]
    cmd_factory(parser.parse_args(status_flags))
    assert json.loads(capsys.readouterr().out) == reviewed
    with pytest.raises(ValueError):
        _run(args, "status", expect_sha256=reviewed["receipt_sha256"])
    assert _snapshot(args.state_dir) == before_state
    assert _snapshot(args.run) == before_inputs


@pytest.mark.parametrize("defect", [
    "missing-pin", "wrong-pin", "missing-join-pin", "missing-generation-pin", "same-author",
    "wrong-assignment", "misplaced-brief", "brief-digest", "plan-reference",
    "plan-review-pin", "unreviewed-reference",
])
def test_reviewed_lesson_generated_join_refuses_invalid_evidence_before_state_write(join, defect):
    args, lesson = _reviewed_lesson_join(join, defect=defect)
    overrides = {"lesson_review_sha256": lesson["lesson_review_sha256"]}
    if defect == "missing-pin":
        overrides["lesson_review_sha256"] = None
    elif defect == "wrong-pin":
        overrides["lesson_review_sha256"] = "0" * 64
    elif defect == "missing-join-pin":
        overrides["join_sha256"] = None
    elif defect == "missing-generation-pin":
        overrides["generation_plan_sha256"] = None
    before_inputs = _snapshot(args.run)
    with pytest.raises((ValueError, OSError)):
        _run(args, **overrides)
    assert not list(args.state_dir.iterdir())
    assert _snapshot(args.run) == before_inputs


def test_lesson_review_pin_is_refused_for_a_commit_join(join):
    with pytest.raises(ValueError):
        _run(join, lesson_review_sha256="1" * 64)
    assert not list(join.state_dir.iterdir())


def test_compare_control_refuses_a_guided_join_as_its_own_control(join, monkeypatch, capsys):
    from hermes_cli import config
    from hermes_cli.main import main
    from tests.cli.test_factory_review import _local_inspections

    files = _generation_files(with_initial=False)
    lesson = _reviewed_lesson_files(files)
    _local_inspections(files, "")
    join = _generated_join(join, files=files, selected_tests=["test_left.py"])
    lesson_pin = lesson["lesson_review_sha256"]
    reviewed = _run(join, lesson_review_sha256=lesson_pin)
    capture, _ = _captured_test(join)
    monkeypatch.setattr(config, "get_container_exec_info", lambda: None)
    flags = [
        "hermes", "factory", "status", "--run", str(join.run), "--state-dir", str(join.state_dir),
        "--join-sha256", join.join_sha256, "--generation-plan-sha256", join.generation_plan_sha256,
        "--expect-sha256", reviewed["receipt_sha256"], "--lesson-review-sha256", lesson_pin,
        "--local-image-sha256", _IMAGE.removeprefix("sha256:"),
        "--execution", str(capture["execution"]), "--execution-sha256", capture["execution_sha256"],
        "--selected-test-file", str(capture["selected_test_file"]),
        "--selected-test-sha256", capture["selected_test_sha256"],
    ]
    before = _snapshot(join.run.parent)
    monkeypatch.setattr(sys, "argv", flags)
    main()
    assert json.loads(capsys.readouterr().out)["observed_test"]["verdict"] == "pass"

    monkeypatch.setattr(sys, "argv", flags + [
        "--compare-control", str(join.run), str(join.state_dir), join.join_sha256,
        join.generation_plan_sha256, reviewed["receipt_sha256"],
        str(capture["execution"]), capture["execution_sha256"],
    ])
    with pytest.raises(SystemExit, match="Factory review refused"):
        main()
    assert capsys.readouterr().out == ""
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize(("before", "after", "changed", "fixed", "regressed", "still_failing", "eligible"), [
    ((3, 0), (0, 0), True, ["test_left.py"], [], [], True),
    ((0, 0), (0, 0), True, [], [], [], False),
    ((3, 0), (0, 0), False, ["test_left.py"], [], [], False),
    ((3, 0), (0, 3), True, ["test_left.py"], ["test_right.py"], [], False),
    ((3, 3), (0, 3), True, ["test_left.py"], [], ["test_right.py"], False),
])
def test_lesson_delta_requires_a_clean_gain(before, after, changed, fixed, regressed, still_failing, eligible):
    paths = ["test_left.py", "test_right.py"]

    def verified(guided, exits):
        pin = "a" * 64 if guided else "b" * 64
        return dict(
            receipt_sha256=pin, join_sha256=pin,
            outcome=dict(generation=dict(plan_sha256=pin), **({"lesson": {"slot": "left"}} if guided else {})),
            local_execution=dict(left=dict(output_sha256=pin if changed else "c" * 64, prompt_sha256=pin),
                                 right=dict(output_sha256="d" * 64, prompt_sha256="e" * 64)),
            observed_test=dict(archive_sha256=pin if changed else "f" * 64, execution_sha256=pin,
                               tests=[dict(path=path, test_sha256="0" * 64, exit=exit_code,
                                           verdict="fail" if exit_code else "pass")
                                      for path, exit_code in zip(paths, exits, strict=True)]),
        )

    comparison = factory_review._lesson_delta(verified(False, before), verified(True, after))
    assert comparison["fixed"] == fixed
    assert comparison["regressed"] == regressed
    assert comparison["still_failing"] == still_failing
    assert comparison["recommendation"] == ("consider_for_review" if eligible else "withhold")
    assert comparison["origin"] == "operator_supplied"
    assert comparison["ci_verified"] is False


def _captured_archive_pin(join, tests):
    plan = json.loads((join.run / "plan").read_bytes())
    entries = dict(tests)
    for arm in plan["arms"]:
        output = join.run / "generation" / arm["slot"] / "generation.stdout"
        entries[arm["path"]] = arm["source"].encode() + b"\n\n" + output.read_bytes()
    bundle = io.BytesIO()
    with tarfile.open(fileobj=bundle, mode="w") as archive:
        for path, content in sorted(entries.items()):
            member = tarfile.TarInfo(path)
            member.size = len(content)
            member.mode = 0o644
            archive.addfile(member, io.BytesIO(content))
    return _digest(bundle.getvalue())


def _staged_test_inputs(join, files, *, context_mode="current"):
    tmp_path = join.run.parent
    plan = json.loads(files["plan"])
    tests = {"test_left.py": b"assert True\n", "test_right.py": b"assert 1\n"}
    support = {"helper.py": b"VALUE = 1\n"}
    file_map = {arm["path"]: arm["source_sha256"] for arm in plan["arms"]}
    file_map.update({name: _digest(data) for name, data in (tests | support).items()})
    context_pin = _digest(json.dumps(file_map, sort_keys=True).encode())
    assembly = json.loads((join.run / "plan.json").read_bytes())
    result = json.loads((join.run / "result.json").read_bytes())
    preview = {key: assembly[key] for key in ("context_path", "context_sha256")}
    preview.update({key: plan["arms"][0][key] for key in ("base", "task_id", "brief_sha256")})
    preview.update(assignments=assembly["assignments"], review_plan=result["review_plan"],
                   file_sha256=file_map, context_files_sha256=context_pin)
    preview_path = tmp_path / "source-preview.json"
    preview_path.write_bytes(_json(preview))
    for arm in plan["arms"]:
        arm["preview_sha256"] = _digest(preview_path.read_bytes())
    _bind_generation_plan(files, plan, render_reference=False)
    if context_mode == "legacy":
        assembly.pop("context_files_sha256")
        result.pop("context_files_sha256")
    else:
        value = "0" * 64 if context_mode == "mismatch" else context_pin
        assembly["context_files_sha256"] = result["context_files_sha256"] = value
    (join.run / "plan.json").write_bytes(_json(assembly))
    (join.run / "result.json").write_bytes(_json(result))
    join = _generated_join(join, files=files)
    review = _run(join)
    paths = {}
    for name, data in (tests | support).items():
        path = tmp_path / name
        path.write_bytes(data)
        paths[name] = path
    options = dict(expect_sha256=review["receipt_sha256"],
                   local_image_sha256=_IMAGE.removeprefix("sha256:"), source_preview=preview_path,
                   selected_test_file=paths["test_left.py"], selected_test_sha256=file_map["test_left.py"],
                   additional_selected_test=[(paths["test_right.py"], file_map["test_right.py"])],
                   test_support=[("helper.py", paths["helper.py"])])
    return join, options, tests | support


@pytest.fixture
def staged_test_inputs(join, request):
    from tests.cli.test_factory_review import _local_inspections

    files = _generation_files(with_initial=False)
    _local_inspections(files, "")
    return _staged_test_inputs(join, files, context_mode=getattr(request, "param", "current"))


def test_stage_tests_builds_deterministic_original_join_bundle(staged_test_inputs):
    join, options, unchanged = staged_test_inputs
    result = _run(join, "stage-tests", **options)
    bundle = result["test_bundle"]
    assert bundle["filename"] == join.join_sha256 + ".tests.tar"
    raw = (join.state_dir / bundle["filename"]).read_bytes()
    assert bundle["sha256"] == _digest(raw)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        assert archive.getnames() == sorted([*unchanged, "left.py", "right.py"])
        for name, content in unchanged.items():
            assert archive.extractfile(name).read() == content
        for member in archive.getmembers():
            assert member.isfile() and member.mode == 0o644
    assert _run(join, "stage-tests", **options)["test_bundle"] == bundle
    assert result["outcome"]["tests_executed"] is False
    assert result["outcome"]["candidate_executed"] is False


@pytest.mark.parametrize("staged_test_inputs", ["legacy", "mismatch"], indirect=True)
def test_stage_tests_accepts_legacy_map_pin_but_refuses_mismatched_assembly(staged_test_inputs, request):
    join, options, _ = staged_test_inputs
    if request.node.callspec.params["staged_test_inputs"] == "legacy":
        bundle = _run(join, "stage-tests", **options)["test_bundle"]
        assert _digest((join.state_dir / bundle["filename"]).read_bytes()) == bundle["sha256"]
    else:
        with pytest.raises(ValueError):
            _run(join, "stage-tests", **options)
        assert not (join.state_dir / (join.join_sha256 + ".tests.tar")).exists()


@pytest.mark.parametrize("defect", ["preview", "support", "test", "unsafe", "mode", "execution"])
def test_stage_tests_refuses_invalid_inputs_without_bundle(staged_test_inputs, defect):
    join, options, _ = staged_test_inputs
    if defect == "preview":
        options["source_preview"].write_bytes(options["source_preview"].read_bytes() + b" ")
    elif defect == "support":
        options["test_support"][0][1].write_bytes(b"changed\n")
    elif defect == "test":
        options["selected_test_file"].write_bytes(b"changed\n")
    elif defect == "unsafe":
        options["test_support"] = [("../helper.py", options["test_support"][0][1])]
    elif defect == "mode":
        join.state_dir.chmod(0o755)
    else:
        options["execution"] = join.run.parent / "execution.json"
    with pytest.raises((ValueError, OSError)):
        _run(join, "stage-tests", **options)
    assert not (join.state_dir / (join.join_sha256 + ".tests.tar")).exists()


def _captured_test(join, *, exit_code=0):
    selected_test = join.run.parent / "test_left.py"
    test_bytes = b"assert True\n"
    selected_test.write_bytes(test_bytes)
    result = json.loads((join.run / "join/result.json").read_bytes())
    captured = dict(tree=result["tree"], result=join.join_sha256,
                    archive=_captured_archive_pin(join, {selected_test.name: test_bytes}),
                    test=_digest(test_bytes), exit=exit_code,
                    observed="captured stdout", stderr="captured stderr", state="review_required")
    execution = join.run.parent / "execution.json"
    execution.write_bytes(_capture_json(captured))
    args = dict(execution=execution, execution_sha256=_digest(execution.read_bytes()),
                selected_test_file=selected_test, selected_test_sha256=_digest(test_bytes))
    return args, captured


def _capture_json(captured):
    return (json.dumps(captured, sort_keys=True) + "\n").encode()


def _control_join(join):
    control_root = join.run.parent / "control"
    control_state = control_root / "state"
    control_state.mkdir(mode=0o700, parents=True)
    control_run = control_root / "join"
    copytree(join.run, control_run)
    return Namespace(**dict(vars(join), run=control_run, state_dir=control_state))


def _paired_generation_files(join, *, guided):
    from tests.cli.test_factory_review import _local_inspections

    files = _generation_files(with_initial=False)
    if guided:
        lesson = _reviewed_lesson_files(files)
        join.lesson_review_sha256 = lesson["lesson_review_sha256"]
    else:
        plan = json.loads(files["plan"])
        arms = [dict(slot=a["slot"], paths=[a["path"]], instruction=a["instruction"]) for a in plan["arms"]]
        brief = _json(dict(task_id=plan["arms"][0]["task_id"], arms=arms, output_format="function-v1"))
        files["generation/brief.json"] = brief
        files["generation/left/generation.stdout"] = b"def left():\n    return 3\n"
        for arm in plan["arms"]:
            arm["brief_sha256"] = _digest(brief)
        _bind_generation_plan(files, plan)
    _local_inspections(files, "")
    for slot, digit in zip(("left", "right"), ("3", "4") if guided else ("1", "2"), strict=True):
        for phase in ("inspect", "after"):
            path = f"generation/{slot}/generation.{phase}.json"
            row, = json.loads(files[path])
            row["Id"] = digit * 64
            row["Config"]["Hostname"] = row["Id"][:12]
            files[path] = _json([row])
    return files


@pytest.fixture
def guided_order(join, tmp_path, request):
    control = _control_join(join)
    selected = ["test_a.py", "test_b.py", "test_c.py", "test_d.py"]
    tests = {path: b"assert True\n" for path in selected}
    for path, content in tests.items():
        (tmp_path / path).write_bytes(content)

    def make_run(args, *, guided, exited):
        files = _paired_generation_files(args, guided=guided)
        args = _generated_join(args, files=files, selected_tests=selected)
        reviewed = _run(args)
        archive = _captured_archive_pin(args, tests)
        raw = _capture_json([
            dict(path=path, tree=reviewed["outcome"]["tree"], result=args.join_sha256,
                 archive=archive, test=_digest(content), exit=code, state="review_required",
                 observed="captured stdout", stderr="captured stderr")
            for (path, content), code in zip(tests.items(), exited, strict=True)
        ])
        capture = args.run.parent / "execution.json"
        capture.write_bytes(raw)
        return args, reviewed, capture, _digest(raw)

    plain, baseline, plain_capture, plain_pin = make_run(control, guided=False, exited=(0, 3, 0, 3))
    guided, reviewed, capture, pin = make_run(join, guided=True, exited=getattr(request, "param", (0, 0, 0, 0)))
    first, *rest = [(tmp_path / path, _digest(content)) for path, content in tests.items()]
    proof = dict(compare_control=[str(plain.run), str(plain.state_dir), plain.join_sha256,
                                 plain.generation_plan_sha256, baseline["receipt_sha256"], str(plain_capture), plain_pin],
                 local_image_sha256=_IMAGE.removeprefix("sha256:"), execution=capture, execution_sha256=pin,
                 selected_test_file=first[0], selected_test_sha256=first[1], additional_selected_test=rest)
    return guided, reviewed, proof


def test_guided_join_priority_and_rollback_require_current_receipt_and_proof(guided_order, tmp_path):
    guided, reviewed, proof = guided_order
    pin = reviewed["receipt_sha256"]
    replacement = tmp_path / "replacement.json"
    raw = proof["execution"].read_bytes().replace(b"captured stdout", b"different stdout")
    replacement.write_bytes(raw)
    different_proof = dict(proof, execution=replacement, execution_sha256=_digest(raw))
    inputs = _snapshot(guided.run)
    snapshots = _snapshot(tmp_path)
    assert _run(guided) == _run(guided, "status", expect_sha256=pin) == reviewed
    compared = _run(guided, "status", expect_sha256=pin, **proof)
    assert compared["lesson_comparison"]["recommendation"] == "consider_for_review"
    assert compared["order"] == reviewed["order"]
    with pytest.raises(ValueError):
        _run(guided, "prioritize", expect_sha256=pin)
    assert _snapshot(tmp_path) == snapshots

    prioritized = _run(guided, "prioritize", expect_sha256=pin, **proof)
    current = prioritized["receipt_sha256"]
    assert prioritized["phase"] == "prioritized"
    assert prioritized["prioritized_from"] == pin and current != pin
    assert prioritized["order"] == ["test_b.py", "test_d.py", "test_a.py", "test_c.py"]
    updated = _snapshot(tmp_path)
    assert _run(guided, "status", expect_sha256=current, **proof)["order"] == prioritized["order"]
    for action, receipt, options in [
        ("status", current, {}), ("rollback", pin, proof), ("rollback", current, {}),
        ("rollback", current, different_proof),
    ]:
        with pytest.raises(ValueError):
            _run(guided, action, expect_sha256=receipt, **options)
        assert _snapshot(tmp_path) == updated

    restored = _run(guided, "rollback", expect_sha256=current, **proof)
    assert restored["phase"] == "rolled_back"
    assert restored["restored_from"] == current
    assert restored["order"] == reviewed["order"]
    assert _run(guided, "status", expect_sha256=restored["receipt_sha256"], **proof)["order"] == reviewed["order"]
    assert _snapshot(guided.run) == inputs


@pytest.mark.parametrize("guided_order", [(0, 0, 0, 3)], indirect=True)
def test_guided_join_priority_refuses_remaining_failure(guided_order, tmp_path):
    guided, reviewed, proof = guided_order
    options = dict(proof, expect_sha256=reviewed["receipt_sha256"])
    before = _snapshot(tmp_path)
    compared = _run(guided, "status", **options)
    assert compared["lesson_comparison"]["recommendation"] == "withhold"
    with pytest.raises(ValueError):
        _run(guided, "prioritize", **options)
    assert _snapshot(tmp_path) == before


def test_guided_join_priority_refuses_state_inside_control_run(guided_order, tmp_path):
    guided, reviewed, proof = guided_order
    options = dict(proof, expect_sha256=reviewed["receipt_sha256"])
    compared = _run(guided, "status", **options)
    assert compared["lesson_comparison"]["recommendation"] == "consider_for_review"

    control_run = Path(proof["compare_control"][0])
    guided.state_dir = guided.state_dir.rename(control_run / "guided-state")
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError):
        _run(guided, "prioritize", **options)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(("exit_code", "verdict"), [(0, "pass"), (3, "fail")])
def test_generated_join_status_projects_one_observed_test_without_changing_review(join, exit_code, verdict):
    join = _generated_join(join, selected_tests=["test_left.py"])
    reviewed = _run(join)
    args, captured = _captured_test(join, exit_code=exit_code)
    before = _snapshot(join.run.parent)
    status = _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert status == dict(reviewed, observed_test={
        "path": "test_left.py",
        "exit": exit_code,
        "verdict": verdict,
        "execution_sha256": args["execution_sha256"],
        "archive_sha256": captured["archive"],
        "test_sha256": args["selected_test_sha256"],
        "origin": "operator_supplied",
        "ci_verified": False,
    })
    assert status["observed_test"]["ci_verified"] is False
    assert "captured stdout" not in json.dumps(status)
    assert "captured stderr" not in json.dumps(status)
    assert _run(join, "status", expect_sha256=reviewed["receipt_sha256"]) == reviewed
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("missing", ["execution", "execution_sha256", "selected_test_file", "selected_test_sha256"])
def test_generated_join_status_rejects_incomplete_test_evidence(join, missing):
    join = _generated_join(join, selected_tests=["test_left.py"])
    reviewed = _run(join)
    args, _ = _captured_test(join)
    del args[missing]
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize(("field", "value"), [
    ("tree", "0" * 40), ("result", "0" * 64), ("archive", "0" * 64), ("test", "0" * 64),
    ("state", "approved"), ("exit", False), ("exit", 256),
])
def test_generated_join_status_rejects_invalid_capture_with_matching_file_pin(join, field, value):
    join = _generated_join(join, selected_tests=["test_left.py"])
    reviewed = _run(join)
    args, captured = _captured_test(join)
    captured[field] = value
    raw = _capture_json(captured)
    args["execution"].write_bytes(raw)
    args["execution_sha256"] = _digest(raw)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


def test_generated_join_status_rejects_replaced_test_with_matching_file_and_capture_pins(join):
    join = _generated_join(join, selected_tests=["test_left.py"])
    reviewed = _run(join)
    args, captured = _captured_test(join)
    changed_test = b"assert False\n"
    args["selected_test_file"].write_bytes(changed_test)
    args["selected_test_sha256"] = captured["test"] = _digest(changed_test)
    raw = _capture_json(captured)
    args["execution"].write_bytes(raw)
    args["execution_sha256"] = _digest(raw)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("artifact", ["execution", "selected_test_file"])
def test_generated_join_status_rejects_test_evidence_mutated_since_pinning(join, artifact):
    join = _generated_join(join, selected_tests=["test_left.py"])
    reviewed = _run(join)
    args, captured = _captured_test(join)
    changes = {"execution": _capture_json(dict(captured, observed="changed stdout")),
               "selected_test_file": b"assert False\n"}
    args[artifact].write_bytes(changes[artifact])
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


def test_generated_join_rejects_observed_test_evidence_without_existing_review_status(join):
    join = _generated_join(join, selected_tests=["test_left.py"])
    args, _ = _captured_test(join)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "review", **args)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256="0" * 64, **args)
    assert _snapshot(join.run.parent) == before


def test_generated_join_status_rejects_one_capture_for_multiple_selected_tests(join):
    join = _generated_join(join)
    reviewed = _run(join)
    args, _ = _captured_test(join)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "status", expect_sha256=reviewed["receipt_sha256"], **args)
    assert _snapshot(join.run.parent) == before


@pytest.fixture
def captured_suite(join):
    selected = ["test_left.py", "test_right.py", "tests/test_extra.py"]
    join = _generated_join(join, selected_tests=selected)
    reviewed = _run(join)
    tests = {path: f"# Synthetic fixture for {path}\n".encode() for path in selected}
    archive_pin = _captured_archive_pin(join, tests)
    files, captures = [], []
    for path, content in tests.items():
        test_file = join.run.parent / path
        test_file.parent.mkdir(exist_ok=True)
        test_file.write_bytes(content)
        pin = _digest(content)
        files.append((test_file, pin))
        captures.append(dict(path=path, tree=reviewed["outcome"]["tree"], result=join.join_sha256,
                             archive=archive_pin, test=pin, exit=0, state="review_required",
                             observed="suite stdout", stderr="suite stderr"))
    (first_file, first_pin), *additional = files
    args = dict(execution=join.run.parent / "execution.json",
                selected_test_file=first_file, selected_test_sha256=first_pin,
                additional_selected_test=additional)
    return join, reviewed, args, captures


@pytest.mark.parametrize("last_exit", [0, 3], ids=["pass", "fail"])
def test_generated_join_status_projects_observed_suite_in_selected_order(captured_suite, capsys, last_exit):
    from hermes_cli.main import _add_factory_arguments, cmd_factory

    join, reviewed, args, captures = captured_suite
    captures[-1]["exit"] = last_exit
    raw = _capture_json(captures)
    args["execution"].write_bytes(raw)
    execution_pin = _digest(raw)
    before = _snapshot(join.run.parent)
    parser = ArgumentParser()
    _add_factory_arguments(parser)
    flags = [
        "status", "--run", str(join.run), "--state-dir", str(join.state_dir),
        "--join-sha256", join.join_sha256, "--generation-plan-sha256", join.generation_plan_sha256,
        "--expect-sha256", reviewed["receipt_sha256"],
        "--execution", str(args["execution"]), "--execution-sha256", execution_pin,
        "--selected-test-file", str(args["selected_test_file"]),
        "--selected-test-sha256", args["selected_test_sha256"],
    ]
    for path, pin in args["additional_selected_test"]:
        flags.extend(["--additional-selected-test", str(path), pin])
    cmd_factory(parser.parse_args(flags))
    output = capsys.readouterr()
    verdict = "fail" if last_exit else "pass"
    assert json.loads(output.out) == dict(reviewed, observed_test={
        "execution_sha256": execution_pin,
        "archive_sha256": captures[0]["archive"],
        "origin": "operator_supplied",
        "ci_verified": False,
        "verdict": verdict,
        "tests": [
            dict(path=path, test_sha256=row["test"], exit=exit_code, verdict=test_verdict)
            for path, row, exit_code, test_verdict in zip(
                reviewed["order"], captures, (0, 0, last_exit), ("pass", "pass", verdict), strict=True,
            )
        ],
    })
    assert all(stream not in output.out + output.err for stream in ("suite stdout", "suite stderr"))
    assert _run(join, "status", expect_sha256=reviewed["receipt_sha256"]) == reviewed
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("defect", [
    "missing-row", "wrong-order", "wrong-path", "wrong-pin", "invalid-exit", "incomplete-archive", "review",
])
def test_generated_join_rejects_invalid_suite_without_state_changes(captured_suite, defect):
    join, reviewed, args, captures = captured_suite
    if defect == "missing-row":
        captures.pop()
    elif defect == "wrong-order":
        captures.reverse()
    elif defect == "wrong-path":
        captures[-1]["path"] = "test_extra.py"
    elif defect == "wrong-pin":
        path, _ = args["additional_selected_test"][-1]
        args["additional_selected_test"][-1] = (path, "0" * 64)
    elif defect == "invalid-exit":
        captures[-1]["exit"] = False
    elif defect == "incomplete-archive":
        paths = [args["selected_test_file"], args["additional_selected_test"][0][0]]
        partial_pin = _captured_archive_pin(join, {path.name: path.read_bytes() for path in paths})
        for row in captures:
            row["archive"] = partial_pin
    raw = _capture_json(captures)
    args["execution"].write_bytes(raw)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "review" if defect == "review" else "status",
             expect_sha256=reviewed["receipt_sha256"], execution_sha256=_digest(raw), **args)
    assert _snapshot(join.run.parent) == before


def _scheduled_rollover(monkeypatch, policy, reservation, held, current):
    """Exercise the actual empty-schedule tick with synthetic account observations."""
    from cron import scheduler
    from hermes_cli import factory_pro100 as pro

    home = policy.root.parent
    monkeypatch.setattr(scheduler, "_hermes_home", home)
    monkeypatch.setattr(scheduler, "get_due_jobs", lambda: [])
    monkeypatch.setattr(pro, "_ROLLOVER", None)
    monkeypatch.setattr(pro, "_next_check", 0.0)
    monkeypatch.setattr(pro, "_APPROVED_ROLLOVER", None)
    row = json.loads(held)
    brief = reservation.name
    watch = pro.ReviewedRollover(
        home, policy, brief, row["plan_sha256"], _digest(held),
        row["budget"]["join_inputs_sha256"], "e" * 64,
        int((NOW + timedelta(days=7, hours=1)).timestamp()),
    )
    pin = policy.root / (brief + ".hold.sha256")
    pin.write_text(watch.hold + "\n")
    pin.chmod(0o600)
    with pytest.raises(ValueError):
        pro.bind_reviewed_rollover(watch)
    info = policy.root.stat()
    binding = dict(scope="queue-held-local-join-v1", home=str(home), root=str(policy.root),
                   directory=[info.st_dev, info.st_ino], account=policy.account_sha256,
                   image=policy.image_sha256, brief=brief, plan=watch.plan, hold=watch.hold,
                   join_inputs=watch.join_inputs, owner_review=watch.owner_review, expires_at=watch.expires_at)
    monkeypatch.setattr(pro, "_APPROVED_ROLLOVER", _digest(factory_review._encode(binding)))
    marker = policy.root / (brief + ".ready." + pro._APPROVED_ROLLOVER)
    pro.bind_reviewed_rollover(watch)
    assert scheduler.tick() == 0 and not marker.exists()
    current.update(now=NOW + timedelta(days=7), used=75)
    with pytest.raises(ValueError):
        watch._queue()
    assert not marker.exists()
    current["used"] = 0
    assert not pro.queue_due_rollover(policy.root)
    assert scheduler.tick() == 0
    assert marker.is_dir() and not list(marker.iterdir())
    assert not (reservation / "resume.json").exists()
    # Rebind against disk as at startup. An existing entry must remain untouched.
    original = marker.stat()
    monkeypatch.setattr(pro, "_ROLLOVER", None)
    pro.bind_reviewed_rollover(watch)
    assert scheduler.tick() == 0
    assert marker.stat().st_ino == original.st_ino and marker.stat().st_mtime_ns == original.st_mtime_ns
    return marker, original


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "O_TMPFILE"),
    reason="requires Linux local peer credentials and anonymous files",
)
@pytest.mark.parametrize("scenario", [
    "ok", "budgeted", "wrong_image", "failed_worker", "host_mount", "executable", "profile_drift",
    "reviewed-lesson", "unreviewed-reference", "pro100-ready", "pro100-recovery", "pro100-queued",
])
def test_operator_local_generation_joins_once_and_verifies_original_workers(directory, join, scenario, monkeypatch):
    from tests.cli.test_factory_review import _local_inspections

    brief = b'{"task_id":"synthetic"}'
    image_pin = "0" * 64 if scenario == "wrong_image" else _IMAGE.removeprefix("sha256:")

    joined_plan = json.loads((join.run / "plan.json").read_bytes())
    result = json.loads((join.run / "result.json").read_bytes())
    impact = _json(dict(context_files_sha256=joined_plan["context_files_sha256"],
                        review_plan=result["review_plan"], state="review_required",
                        live_dispatch_authorized=False))
    joined_plan.update(brief_sha256=_digest(brief), preview_sha256=_digest(impact))
    plan, _ = _worker_plan(joined_plan)
    files = _generation_files(with_initial=False)
    files.update({"plan": plan, "generation/plan.json": plan, "generation/brief.json": brief})
    lesson = None
    if scenario in ("reviewed-lesson", "unreviewed-reference"):
        defect = "unreviewed-reference" if scenario == "unreviewed-reference" else None
        lesson = _reviewed_lesson_files(files, defect=defect)
        plan, brief = files["plan"], files["generation/brief.json"]
    pin, brief_pin = _digest(plan), _digest(brief)
    reservation = join.state_dir / brief_pin
    generated = reservation / "generated"
    generation_run = generated / "generation"
    run, review = generated / "join", reservation / "review"
    joined_plan.update(brief_sha256=brief_pin, run=str(run), context_path="context.json")
    (join.run / "plan.json").write_bytes(_json(joined_plan))
    batch = json.loads(files[_BATCH])
    for slot, job in batch["jobs"].items():
        job["value"].update(task_id=joined_plan["task_id"], plan_sha256=pin)
        files[f"generation/{slot}/result.json"] = _json(job["value"])
    if scenario == "failed_worker":
        batch["jobs"]["right"]["status"] = "error"
    files[_BATCH] = _json(batch)
    batch_pin = _digest(files[_BATCH])
    _local_inspections(files, scenario)
    evidence = _generated_join(join, files=files)
    artifacts = {path.name: path.read_bytes() for path in (evidence.run / "join").iterdir()}
    checkpoint = json.loads(artifacts["result.json"])["checkpoint_sha256"]
    prepared = ("plan.json", "build.started", "build-batch.json", "left.patch", "right.patch")
    checks, phases = [], []

    def inspect_local(base, paths):
        assert base == joined_plan["base"] and paths == ["left.py", "right.py"]
        image = "sha256:" + image_pin
        if scenario == "profile_drift":
            image = "sha256:" + "9" * 64
        entries = {}
        for arm in json.loads(plan)["arms"]:
            mode = "100755" if scenario == "executable" and arm["slot"] == "right" else "100644"
            data = arm["source"].encode()
            entries[arm["path"]] = (mode, _git_blob_id(data), data)
        return image, entries

    def factory(command, *arguments, data=b""):
        args = tuple(os.fspath(arg) for arg in arguments)
        if command == "check-context":
            assert data == brief
            checks.append("--worker-plan" in args)
            return plan if checks[-1] else impact

        assert reservation.is_dir()
        assert checks == [False, True, False, True]
        target = args[args.index("--run") + 1]
        if command == "generate-local":
            phases.append("generate")
            assert data == brief and target == str(generation_run)
            assert args[args.index("--plan-sha256") + 1] == pin
            for name, raw in files.items():
                if name.startswith("generation/"):
                    path = generated / name
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    path.write_bytes(raw)
            return _json(dict(generation_batch_sha256=batch_pin, plan_sha256=pin,
                              task_id=joined_plan["task_id"], state="review_required",
                              candidate_executed=False, live_dispatch_authorized=False))

        assert target == str(run)
        if command == "read-join":
            phases.append("readback")
            assert not data and args[args.index("--result-sha256") + 1] == evidence.join_sha256
            return artifacts["joined.patch"]
        assert command == "build-join" and data == brief and "--from-brief" in args
        assert "--units" not in args and "--expect-tree" not in args
        assert args[args.index("--retained-run") + 1] == str(generation_run)
        assert args[args.index("--generation-batch-sha256") + 1] == batch_pin
        if "--prepare-only" in args:
            phases.append("prepare")
            run.mkdir(mode=0o700)
            for name in prepared:
                (run / name).write_bytes(artifacts[name])
            return _json(dict(state="awaiting_join", live_dispatch_authorized=False,
                              checkpoint_sha256=checkpoint))
        phases.append("resume")
        assert args[args.index("--resume-sha256") + 1] == checkpoint
        for name in ("join.started", "joined.patch", "result.json"):
            (run / name).write_bytes(artifacts[name])
        return artifacts["result.json"]

    inputs = dict(
        brief=brief, plan=plan, plan_sha256=pin, units=None, expected_tree=None,
        context_sha256=joined_plan["context_sha256"], local_image_sha256=image_pin,
        factory=factory, inspect_local=inspect_local,
    )
    if scenario == "unreviewed-reference":
        for bad_pin in (None, lesson["lesson_review_sha256"]):
            _assert_join_rejected_before_admission(
                directory, join, monkeypatch, dict(inputs, lesson_review_sha256=bad_pin),
            )
        assert not phases
        return
    if scenario == "reviewed-lesson":
        for bad_pin in (None, "0" * 64):
            _assert_join_rejected_before_admission(
                directory, join, monkeypatch, dict(inputs, lesson_review_sha256=bad_pin),
            )
        assert not phases
        checks.clear()
        inputs["lesson_review_sha256"] = lesson["lesson_review_sha256"]

    scheduled = scenario == "pro100-queued"
    if scheduled:
        scenario = "pro100-recovery"
    pro100 = None
    if scenario in ("pro100-ready", "pro100-recovery"):
        from hermes_cli.factory_pro100 import LocalPro100

        # Synthetic local observations only; no provider or network access.
        account_id = "synthetic-pro100-account"
        current = {"now": NOW, "used": 100 if scenario == "pro100-recovery" else 0}

        def read_usage():
            bucket = dict(limitId="codex", planType="prolite", secondary=None,
                          individualLimit=None, normalModelSlug=None, rateLimitReachedType=None,
                          spendControlReached=False, limitName=None,
                          primary=dict(windowDurationMins=10080, usedPercent=current["used"],
                                       resetsAt=int((current["now"] + timedelta(days=1)).timestamp())))
            return ({"account": {"type": "chatgpt", "planType": "prolite"}},
                    {"accountId": account_id, "ordinaryUsageAllowed": True,
                     "rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}})

        pro100 = LocalPro100(join.state_dir, _digest(account_id.encode()), image_pin, read_usage)
        monkeypatch.setattr(private_preview, "_budget_now", lambda: current["now"])

    with ThreadPoolExecutor(1) as executor:
        def submit(**options):
            return executor.submit(
                private_preview.serve_planned_join, directory, join.state_dir,
                gateway_pid=os.getpid(), timeout=5, **inputs, **options,
            )

        if scenario == "reviewed-lesson":
            held_at = NOW - timedelta(minutes=30)
            account = "synthetic-plus-account"
            blocked = _json(receipt(sample=held_at, account_id=account, five_hour=100,
                                    five_hour_reset=int((held_at + timedelta(minutes=1)).timestamp())))
            held_pins = []
            monkeypatch.setattr(private_preview, "_budget_now", lambda: held_at)
            operation = submit(quota=blocked, quota_sha256=_digest(blocked), on_hold=held_pins.append)
            _request_build(directory, operation, pin, "held")
            assert operation.result(timeout=5) is None
            assert not phases and not list(directory.iterdir())
            capacity = reservation / "capacity.json"
            held = capacity.read_bytes()
            assert held_pins == [_digest(held)]
            fresh = _json(receipt(account_id=account))
            monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
            checks.clear()
            verdict = private_preview.resume_planned_join(
                join.state_dir, **inputs, expect_sha256=held_pins[0], previous_quota=blocked,
                quota=fresh, quota_sha256=_digest(fresh),
            )
            assert capacity.read_bytes() == held
        elif scenario == "pro100-recovery":
            held_pins = []
            operation = submit(pro100=pro100, on_hold=held_pins.append)
            _request_build(directory, operation, pin, "held")
            assert operation.result(timeout=5) is None
            assert not phases and not list(directory.iterdir())
            capacity = reservation / "capacity.json"
            held = capacity.read_bytes()
            assert held_pins == [_digest(held)]
            assert account_id.encode() not in held
            if scheduled:
                marker, original = _scheduled_rollover(monkeypatch, pro100, reservation, held, current)
                (marker / "unexpected").touch()
                with pytest.raises(ValueError):
                    private_preview.resume_planned_join(
                        join.state_dir, **inputs, pro100=pro100, queued=scheduled, expect_sha256=held_pins[0],
                    )
                assert not phases and not (reservation / "resume.json").exists()
                (marker / "unexpected").unlink()
                current["used"] = 75
                with pytest.raises(ValueError):
                    private_preview.resume_planned_join(
                        join.state_dir, **inputs, pro100=pro100, queued=True, expect_sha256=held_pins[0],
                    )
                assert not phases and not (reservation / "resume.json").exists()
            current.update(now=NOW + timedelta(days=7), used=0)
            checks.clear()
            verdict = private_preview.resume_planned_join(
                join.state_dir, **inputs, pro100=pro100, queued=scheduled, expect_sha256=held_pins[0],
            )
            if scheduled:
                before = list(phases)
                with pytest.raises(ValueError):
                    private_preview.resume_planned_join(
                        join.state_dir, **inputs, pro100=pro100, queued=scheduled, expect_sha256=held_pins[0],
                    )
                assert phases == before and os.path.samestat(marker.stat(), original)
        elif scenario == "pro100-ready":
            operation = submit(pro100=pro100)
        elif scenario == "budgeted":
            monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
            ready = _json(receipt(account_id="synthetic-plus-account"))
            operation = submit(quota=ready, quota_sha256=_digest(ready))
        else:
            operation = submit()
        if scenario in ("executable", "profile_drift"):
            with pytest.raises(ValueError):
                operation.result(timeout=3)
            assert not reservation.exists() and not list(directory.iterdir()) and not phases
            return
        if scenario not in ("reviewed-lesson", "pro100-recovery"):
            _request_build(directory, operation, pin, "accepted")
        if scenario in ("ok", "budgeted", "reviewed-lesson", "pro100-ready", "pro100-recovery"):
            if scenario not in ("reviewed-lesson", "pro100-recovery"):
                verdict = operation.result(timeout=5)
            outcome = verdict["outcome"]
            assert verdict["phase"] == "review_required"
            assert outcome["kind"] == "generated_join"
            assert outcome["candidate_executed"] is outcome["tests_executed"] is False
            assert outcome["generation"]["batch_sha256"] == batch_pin
            assert (generated / "plan").read_bytes() == plan
            assert set(verdict["local_execution"]) == {"left", "right"}
            for slot, worker in verdict["local_execution"].items():
                assert worker["image"] == _IMAGE
                assert worker["output_sha256"] == _digest(files[f"generation/{slot}/generation.stdout"])
            receipt_path = review / f"{_digest(artifacts['plan.json'])}.json"
            saved = receipt_path.read_bytes()
            assert _digest(saved) == verdict["receipt_sha256"]
            if scenario in ("budgeted", "reviewed-lesson", "pro100-ready", "pro100-recovery"):
                resumed = scenario in ("reviewed-lesson", "pro100-recovery")
                claim = reservation / ("resume.json" if resumed else "capacity.json")
                claim_pin = _digest(claim.read_bytes())
                if lesson:
                    assert outcome["lesson"] == json.loads(saved)["outcome"]["lesson"] == lesson
                else:
                    lineage = dict(worker_plan_sha256=pin, claim_sha256=claim_pin,
                                   brief_sha256=brief_pin, resumed_from=held_pins[0] if resumed else None)
                    if resumed:
                        lineage["join_inputs_sha256"] = factory_review._join_inputs_sha256(
                            None, None, inputs["context_sha256"], image_pin,
                        )
                        assert lineage["join_inputs_sha256"] == json.loads(held)["budget"]["join_inputs_sha256"]
                    assert verdict["build_lineage"] == json.loads(saved)["build_lineage"] == lineage
                if pro100 is not None:
                    assert account_id.encode() not in claim.read_bytes()
                    assert account_id.encode() not in saved
                    if resumed:
                        assert capacity.read_bytes() == held
                before = _snapshot(reservation)
                status = _run(evidence, "status", run=generated, state_dir=review,
                              expect_sha256=verdict["receipt_sha256"], worker_plan=generated / "plan",
                              build_claim=claim, build_claim_sha256=claim_pin, local_image_sha256=image_pin,
                              lesson_review_sha256=inputs.get("lesson_review_sha256"))
                assert status == verdict
                assert _snapshot(reservation) == before
            elif scenario == "ok":
                assert "build_lineage" not in json.loads(saved)
            expected_phases = ["generate", "prepare", "resume", "readback"]
        else:
            with pytest.raises(ValueError):
                operation.result(timeout=5)
            assert not list(review.glob("*.json"))
            expected_phases = ["generate"]

        operation = submit(**({"pro100": pro100} if pro100 is not None else {}))
        _request_build(directory, operation, pin, "reserved")
        assert operation.result(timeout=5) is False
        assert phases == expected_phases


def _retained_suite_evidence(staged_test_inputs, *, failed, right_method="test_right", extra_result=False):
    join, options, _ = staged_test_inputs
    bundle = _run(join, "stage-tests", **options)["test_bundle"]
    raw = (join.state_dir / bundle["filename"]).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        apps = {member.name: archive.extractfile(member).read() for member in archive.getmembers()}
    files = {
        "plan": (join.run / "plan").read_bytes(),
        "joined.json": (join.run / "join/result.json").read_bytes(),
        "join/joined.patch": (join.run / "join/joined.patch").read_bytes(),
        **{f"generation/{slot}/generation.stdout":
           (join.run / f"generation/{slot}/generation.stdout").read_bytes()
           for slot in ("left", "right")},
        **{f"app/{name}": data for name, data in apps.items()},
    }
    files["initial-review.json"] = _json(dict(
        candidate_executed=False, tests_executed=False,
        sha256={name: _digest(data) for name, data in files.items()},
    ))
    files["frozen.sha256"] = "".join(
        f"{_digest(apps[name])}  proj/seed/{name}\n"
        for name in ("test_left.py", "test_right.py")
    ).encode()
    right_case = f"{right_method} (test_right.Example.{right_method})"
    lines = ["test_left (test_left.Example.test_left) ... ok",
             right_case + (" ... FAIL" if failed else " ... ok"), ""]
    if extra_result:
        lines.append("test_extra (test_right.Example.test_extra) ... ERROR")
    if failed:
        lines += ["=" * 70, f"FAIL: {right_case}",
                  "-" * 70, "AssertionError: private synthetic log", ""]
    lines += ["-" * 70, "Ran 2 tests in 0.001s", "",
              "FAILED (failures=1)" if failed else "OK", ""]
    files["initial-tests.log"] = "\n".join(lines).encode()
    files["initial-tests.exit"] = b"1\n" if failed else b"0\n"
    manifest = "".join(f"{_digest(data)}  {name}\n" for name, data in sorted(files.items())).encode()
    evidence = join.run.parent / "retained-evidence"
    for name, data in {**files, "verified-inputs.sha256": manifest}.items():
        path = evidence / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return join, dict(options, test_bundle_sha256=bundle["sha256"],
                      test_evidence=(evidence, _digest(manifest)))


def _retained_suite_pair(join, scenario):
    context_mode = "legacy" if scenario == "legacy" else "current"
    control = _control_join(join)
    control, baseline = _retained_suite_evidence(
        _staged_test_inputs(control, _paired_generation_files(control, guided=False), context_mode=context_mode),
        failed=True, extra_result=scenario == "extra_result",
    )
    guided, options = _retained_suite_evidence(
        _staged_test_inputs(join, _paired_generation_files(join, guided=True), context_mode=context_mode),
        failed=scenario == "remaining",
        right_method="test_other" if scenario == "method_drift" else "test_right",
    )
    return guided, options, control, baseline


def _control_bundle_args(control, baseline):
    export, manifest = baseline["test_evidence"]
    return [str(control.run), str(control.state_dir), control.join_sha256, control.generation_plan_sha256,
            baseline["expect_sha256"], str(baseline["source_preview"]), baseline["test_bundle_sha256"],
            str(export), manifest]


@pytest.mark.parametrize("scenario", ["fixed", "legacy", "remaining", "method_drift", "extra_result", "prioritize"])
def test_status_compares_complete_retained_lesson_suites(join, tmp_path, monkeypatch, capsys, scenario):
    from hermes_cli import config
    from hermes_cli.main import main

    guided, options, control, baseline = _retained_suite_pair(join, scenario)
    if scenario == "legacy":
        assert not (control.run / "preview").exists()
        assert not (guided.run / "preview").exists()
    test_file, test_pin = options["additional_selected_test"][0]
    helper, support_file = options["test_support"][0]
    export, manifest = options["test_evidence"]
    status_flags = [
        "hermes", "factory", "status", "--run", str(guided.run), "--state-dir", str(guided.state_dir),
        "--join-sha256", guided.join_sha256, "--generation-plan-sha256", guided.generation_plan_sha256,
        "--expect-sha256", options["expect_sha256"], "--lesson-review-sha256", guided.lesson_review_sha256,
        "--local-image-sha256", options["local_image_sha256"], "--source-preview", str(options["source_preview"]),
        "--selected-test-file", str(options["selected_test_file"]),
        "--selected-test-sha256", options["selected_test_sha256"],
        "--additional-selected-test", str(test_file), test_pin, "--test-support", helper, str(support_file),
        "--test-bundle-sha256", options["test_bundle_sha256"], "--test-evidence", str(export), manifest,
    ]
    before = _snapshot(tmp_path)
    monkeypatch.setattr(config, "get_container_exec_info", lambda: None)
    monkeypatch.setattr(sys, "argv", status_flags)
    main()
    standalone = json.loads(capsys.readouterr().out)
    assert standalone["observed_test"]["test_count"] == 2
    assert standalone["observed_test"]["failure_count"] == int(scenario == "remaining")

    paired_flags = status_flags + ["--compare-control-bundle", *_control_bundle_args(control, baseline)]
    if scenario == "prioritize":
        paired_flags[2] = "prioritize"
    monkeypatch.setattr(sys, "argv", paired_flags)
    if scenario in {"method_drift", "extra_result", "prioritize"}:
        with pytest.raises(SystemExit, match="Factory review refused"):
            main()
        assert capsys.readouterr().out == ""
    else:
        main()
        compared = json.loads(capsys.readouterr().out)
        delta = compared.pop("lesson_comparison")
        improved = scenario != "remaining"
        assert delta["origin"] == "retained_initial_suite"
        assert delta["ci_verified"] is False
        assert delta["fixed"] == (["test_right.py"] if improved else [])
        assert delta["regressed"] == []
        assert delta["still_failing"] == ([] if improved else ["test_right.py"])
        assert delta["recommendation"] == ("consider_for_review" if improved else "withhold")
        assert len(bytes.fromhex(delta["comparison_sha256"])) == 32
        assert "control_execution_sha256" not in delta
        observed = compared["observed_test"]
        assert "execution_sha256" not in observed
        assert all("exit" not in row and "exit_code" not in row for row in observed["tests"])
        assert compared["order"] == ["test_left.py", "test_right.py"]
        assert compared["phase"] == "review_required"
        assert compared["live_dispatch_authorized"] is False
        assert compared["outcome"]["tests_executed"] is compared["outcome"]["candidate_executed"] is False
        assert compared == standalone
        if scenario == "remaining":
            order_flags = paired_flags.copy()
            order_flags[2] = "prioritize"
            monkeypatch.setattr(sys, "argv", order_flags + ["--reviewed-comparison-sha256", delta["comparison_sha256"]])
            with pytest.raises(SystemExit, match="Factory review refused"):
                main()
            assert capsys.readouterr().out == ""
    assert _snapshot(tmp_path) == before


def test_retained_suite_order_requires_exact_reviewed_evidence_and_rolls_back(join, tmp_path):
    guided, options, control, baseline = _retained_suite_pair(join, "fixed")
    control_export, _ = baseline["test_evidence"]
    paired = dict(options, compare_control_bundle=_control_bundle_args(control, baseline))
    initial = _run(guided, "status", **paired)
    pin = initial["lesson_comparison"]["comparison_sha256"]
    assert _run(guided, "status", **paired) == initial
    assert initial["order"] == ["test_left.py", "test_right.py"]

    # A second, valid manifest records the same verdicts with different log bytes.
    export, _ = options["test_evidence"]
    replacement = tmp_path / "replacement-evidence"
    copytree(export, replacement)
    log = replacement / "initial-tests.log"
    old_log = log.read_bytes()
    new_log = old_log.replace(b"0.001s", b"0.002s")
    assert new_log != old_log
    log.write_bytes(new_log)
    manifest = replacement / "verified-inputs.sha256"
    data = manifest.read_bytes().replace(_digest(old_log).encode(), _digest(new_log).encode())
    manifest.write_bytes(data)
    alternative = dict(paired, test_evidence=(replacement, _digest(data)))
    compared = _run(guided, "status", **alternative)
    alternate_pin = compared["lesson_comparison"]["comparison_sha256"]
    assert compared["lesson_comparison"]["fixed"] == initial["lesson_comparison"]["fixed"]
    assert alternate_pin != pin

    def refuse(action, inputs, **overrides):
        before = _snapshot(tmp_path)
        with pytest.raises((ValueError, OSError)):
            _run(guided, action, **dict(inputs, **overrides))
        assert _snapshot(tmp_path) == before

    refuse("prioritize", alternative, reviewed_comparison_sha256=pin)
    refuse("prioritize", paired, reviewed_comparison_sha256=pin.upper())

    # The same reviewed digests must still be checked against both archives.
    for source in (export, control_export):
        log = source / "initial-tests.log"
        original = log.read_bytes()
        log.write_bytes(original + b"changed\n")
        refuse("prioritize", paired, reviewed_comparison_sha256=pin)
        log.write_bytes(original)

    receipt, = guided.state_dir.glob("*.json")
    allowed_changes = {guided.state_dir.relative_to(tmp_path), receipt.relative_to(tmp_path)}
    preserved = {path: value for path, value in _snapshot(tmp_path).items() if path not in allowed_changes}
    prioritized = _run(guided, "prioritize", **paired, reviewed_comparison_sha256=pin)
    current = prioritized["receipt_sha256"]
    current_inputs = dict(paired, expect_sha256=current)
    assert current != initial["receipt_sha256"]
    assert _digest(receipt.read_bytes()) == current
    assert prioritized["phase"] == "prioritized"
    assert prioritized["prioritized_from"] == initial["receipt_sha256"]
    assert prioritized["order"] == ["test_right.py", "test_left.py"]
    assert prioritized["observed_test"] == initial["observed_test"]
    assert _run(guided, "status", **current_inputs) == prioritized
    assert {path: value for path, value in _snapshot(tmp_path).items() if path not in allowed_changes} == preserved

    refuse("prioritize", current_inputs, reviewed_comparison_sha256=pin)
    refuse("rollback", paired, reviewed_comparison_sha256=pin)
    refuse("rollback", current_inputs)
    refuse("rollback", alternative, expect_sha256=current, reviewed_comparison_sha256=alternate_pin)

    restored = _run(guided, "rollback", **current_inputs, reviewed_comparison_sha256=pin)
    restored_inputs = dict(paired, expect_sha256=restored["receipt_sha256"])
    assert restored["phase"] == "rolled_back"
    assert restored["restored_from"] == current
    assert restored["order"] == initial["order"]
    assert restored["state"] == initial["state"] == "review_required"
    assert restored["live_dispatch_authorized"] is False
    assert restored["outcome"] == initial["outcome"]
    assert _digest(receipt.read_bytes()) == restored["receipt_sha256"]
    assert _run(guided, "status", **restored_inputs) == restored
    assert {path: value for path, value in _snapshot(tmp_path).items() if path not in allowed_changes} == preserved
    refuse("prioritize", restored_inputs, reviewed_comparison_sha256=pin)
    refuse("rollback", restored_inputs, reviewed_comparison_sha256=pin)


@pytest.mark.parametrize("copied_run", [False, True], ids=["owner-run", "copied-run"])
@pytest.mark.parametrize("destination", ["review", "review/private-copy", "review-copy"])
def test_retained_suite_order_preserves_unbudgeted_owner_receipt(join, tmp_path, copied_run, destination):
    guided, options, control, baseline = _retained_suite_pair(join, "fixed")
    brief = json.loads((guided.run / "join/result.json").read_bytes())["brief_sha256"]
    reservation = tmp_path / "builds" / brief
    reservation.mkdir(mode=0o700, parents=True)
    original = guided.state_dir.rename(reservation / "review")
    guided.state_dir = original
    guided.run = guided.run.rename(reservation / "generated")
    if destination != "review":
        guided.state_dir = copytree(original, reservation / destination)
    if copied_run:
        guided.run = copytree(guided.run, tmp_path / "copied-run")

    paired = dict(options, compare_control_bundle=_control_bundle_args(control, baseline))
    before = _snapshot(tmp_path)
    assert _run(guided, "status", **options)["phase"] == "review_required"
    compared = _run(guided, "status", **paired)
    delta = compared["lesson_comparison"]
    assert compared["receipt_sha256"] == options["expect_sha256"]
    assert "build_lineage" not in compared
    assert delta["recommendation"] == "consider_for_review"
    with pytest.raises(ValueError):
        _run(guided, "prioritize", **paired, reviewed_comparison_sha256=delta["comparison_sha256"])
    assert _snapshot(tmp_path) == before


def test_retained_suite_order_requires_original_capacity_reservation(join, tmp_path):
    guided, options, control, baseline = _retained_suite_pair(join, "fixed")
    claim, lineage = _build_lineage_inputs(guided)
    original = claim["build_claim"]
    transferred = copytree(original.parent, tmp_path / "transferred" / original.parent.name) / original.name
    paired = dict(options, compare_control_bundle=_control_bundle_args(control, baseline), **claim)
    copied_claim = dict(paired, build_claim=transferred)
    before = _snapshot(tmp_path)
    copied_status = _run(guided, "status", **copied_claim)
    assert copied_status["build_lineage"] == lineage
    assert copied_status["lesson_comparison"]["recommendation"] == "consider_for_review"
    assert _snapshot(tmp_path) == before
    with pytest.raises(ValueError):
        _run(guided, "prioritize", **copied_claim,
             reviewed_comparison_sha256=copied_status["lesson_comparison"]["comparison_sha256"])
    assert _snapshot(tmp_path) == before

    approved = _run(guided, "status", **paired)
    prioritized = _run(guided, "prioritize", **paired,
                       reviewed_comparison_sha256=approved["lesson_comparison"]["comparison_sha256"])
    assert prioritized["order"] == ["test_right.py", "test_left.py"]


@pytest.mark.parametrize("failed", [False, True])
def test_status_projects_retained_initial_suite_without_disclosing_log(staged_test_inputs, failed):
    join, options = _retained_suite_evidence(staged_test_inputs, failed=failed)
    before = _snapshot(join.run.parent)
    status = _run(join, "status", **options)
    observed = status["observed_test"]
    assert observed["origin"] == "retained_initial_suite"
    assert observed["verdict"] == ("fail" if failed else "pass")
    assert observed["test_count"] == 2
    assert observed["failure_count"] == int(failed)
    assert observed["ci_verified"] is False
    assert "private synthetic log" not in json.dumps(status)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("defect", ["bundle_pin", "manifest_pin", "missing_log", "changed_log", "missing_bundle"])
def test_status_refuses_missing_or_mismatched_retained_evidence_without_writes(staged_test_inputs, defect):
    join, options = _retained_suite_evidence(staged_test_inputs, failed=True)
    evidence, pin = options["test_evidence"]
    if defect == "bundle_pin":
        options["test_bundle_sha256"] = "0" * 64
    elif defect == "manifest_pin":
        options["test_evidence"] = (evidence, "0" * 64)
    elif defect == "missing_log":
        (evidence / "initial-tests.log").unlink()
    elif defect == "changed_log":
        (evidence / "initial-tests.log").write_bytes(b"changed\n")
    else:
        (join.state_dir / (join.join_sha256 + ".tests.tar")).unlink()
    before = _snapshot(join.run.parent)
    with pytest.raises((ValueError, OSError)):
        _run(join, "status", **options)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("contradiction", ["error_row", "failure_footer"])
def test_status_refuses_contradictory_passing_transcript_without_writes(staged_test_inputs, contradiction):
    join, options = _retained_suite_evidence(staged_test_inputs, failed=False)
    evidence, _ = options["test_evidence"]
    log = evidence / "initial-tests.log"
    raw = log.read_bytes()
    extra = (b"test_bad (test_left.Example.test_bad) ... ERROR\n" if contradiction == "error_row"
             else b"FAILED (failures=1)\n")
    log.write_bytes(raw.replace(b"\n\n" + b"-" * 70, b"\n\n" + extra + b"-" * 70, 1))
    manifest = evidence / "verified-inputs.sha256"
    lines = manifest.read_text().splitlines()
    manifest.write_text("\n".join(
        f"{_digest(log.read_bytes())}  initial-tests.log" if line.endswith("  initial-tests.log") else line
        for line in lines
    ) + "\n")
    options["test_evidence"] = (evidence, _digest(manifest.read_bytes()))
    before = _snapshot(join.run.parent)
    with pytest.raises((ValueError, OSError)):
        _run(join, "status", **options)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("defect", ["missing", "altered"])
def test_status_refuses_changed_retained_support_file_without_writes(staged_test_inputs, defect):
    join, options = _retained_suite_evidence(staged_test_inputs, failed=False)
    evidence, _ = options["test_evidence"]
    helper = evidence / "app/helper.py"
    if defect == "missing":
        helper.unlink()
    else:
        helper.write_bytes(b"VALUE = 2\n")
    before = _snapshot(join.run.parent)
    with pytest.raises((ValueError, OSError)):
        _run(join, "status", **options)
    assert _snapshot(join.run.parent) == before


def _passing_preview_evidence(staged_test_inputs):
    join, options, _ = staged_test_inputs
    bundle = _run(join, "stage-tests", **options)["test_bundle"]
    with tarfile.open(join.state_dir / bundle["filename"], mode="r:") as archive:
        apps = {member.name: archive.extractfile(member).read() for member in archive.getmembers()}
    workers = {}
    for slot in ("left", "right"):
        inspected = json.loads((join.run / f"generation/{slot}/generation.after.json").read_bytes())[0]
        generated = json.loads((join.run / f"generation/{slot}/result.json").read_bytes())
        workers[slot] = dict(container=inspected["Id"], image=inspected["Image"],
                             output_sha256=generated["output_sha256"], seconds=generated["seconds"],
                             **{key: inspected["State"][key]
                                for key in ("StartedAt", "FinishedAt", "ExitCode")})
    page = b"<html><body>Synthetic preview</body></html>\n"
    page_pin = _digest(page)
    renderer = b"# synthetic renderer, never executed\n"
    patch = (join.run / "join/joined.patch").read_bytes()
    files = {
        "joined.json": (join.run / "join/result.json").read_bytes(),
        "join/joined.patch": patch,
        **{f"app/{name}": data for name, data in apps.items()},
        "workers.json": _json({"jobs": workers}),
        "tests.log": (b"test_left (test_left.Example.test_left) ... ok\n"
                      b"test_right (test_right.Example.test_right) ... ok\n\n"
                      b"----------------------------------------------------------------------\n"
                      b"Ran 2 tests in 0.001s\n\nOK\n"),
        "tests.exit": b"0\n", "render.exit": b"0\n", "browser2.exit": b"0\n",
        "browser2.log": b"Synthetic owner received 200. Exact response SHA-256 " + page_pin.encode() + b"\n",
        "index.html": page,
        "source-review.json": _json(dict(
            verdict="advisory_static_source_pass", live_dispatch_authorized=False,
            approval_authority=False, patch_sha256=_digest(patch),
            app_sha256={name: _digest(data) for name, data in apps.items()},
            renderer={"path": "inputs/render.py", "sha256": _digest(renderer)},
        )),
    }
    evidence = join.run.parent / "preview-evidence"
    entries = {f"export/{name}": data for name, data in files.items()}
    entries["inputs/render.py"] = renderer
    manifest = "".join(f"{_digest(data)}  {name}\n" for name, data in sorted(entries.items())).encode()
    for name, data in {**entries, "export/verified-inputs.sha256": manifest}.items():
        path = evidence / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return join, dict(options, test_bundle_sha256=bundle["sha256"],
                      first_pass_evidence=(evidence / "export", _digest(manifest)), page_sha256=page_pin), page


def test_preview_stages_reviewed_passing_original_and_repeats_unchanged(staged_test_inputs):
    join, options, page = _passing_preview_evidence(staged_test_inputs)
    result = _run(join, "preview", **options)
    brief = json.loads((join.run / "join/result.json").read_bytes())["brief_sha256"]
    preview = result["preview"]
    assert preview == dict(filename=brief + ".html", brief_sha256=brief,
                           sha256=_digest(page), published=False)
    assert result["state"] == "review_required"
    assert (join.state_dir / preview["filename"]).read_bytes() == page
    before = _snapshot(join.run.parent)
    assert _run(join, "preview", **options) == result
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("defect", ["bundle_pin", "manifest_pin", "changed_page", "failed_tests",
                                    "changed_app", "wrong_renderer", "browser_capture"])
def test_preview_rejects_invalid_first_pass_before_writes(staged_test_inputs, defect):
    join, options, _ = _passing_preview_evidence(staged_test_inputs)
    evidence, pin = options["first_pass_evidence"]
    if defect == "bundle_pin":
        options["test_bundle_sha256"] = "0" * 64
    elif defect == "manifest_pin":
        options["first_pass_evidence"] = (evidence, "0" * 64)
    else:
        name, data = {
            "changed_page": ("export/index.html", b"changed"),
            "failed_tests": ("export/tests.exit", b"1\n"),
            "changed_app": ("export/app/helper.py", b"VALUE = 2\n"),
            "wrong_renderer": ("inputs/render.py", b"# changed\n"),
            "browser_capture": ("export/browser2.log", b"no captured response\n"),
        }[defect]
        (evidence.parent / name).write_bytes(data)
        # Re-pin the altered export so these cases exercise semantic checks.
        manifest = evidence / "verified-inputs.sha256"
        lines = manifest.read_text().splitlines()
        manifest.write_text("\n".join(
            f"{_digest(data)}  {name}" if line.endswith("  " + name) else line for line in lines
        ) + "\n")
        options["first_pass_evidence"] = (evidence, _digest(manifest.read_bytes()))
    before = _snapshot(join.run.parent)
    with pytest.raises((ValueError, OSError)):
        _run(join, "preview", **options)
    assert _snapshot(join.run.parent) == before


@pytest.mark.parametrize("nested", [False, True])
def test_first_preview_never_writes_into_evidence(staged_test_inputs, nested):
    import shutil

    join, options, _ = _passing_preview_evidence(staged_test_inputs)
    source, _ = options["first_pass_evidence"]
    target = source / "state" if nested else source
    shutil.copytree(join.state_dir, target, dirs_exist_ok=True)
    before = _snapshot(join.run.parent)
    with pytest.raises(ValueError):
        _run(join, "preview", state_dir=target, **options)
    assert _snapshot(join.run.parent) == before


def _first_pass_follow_inputs(staged_test_inputs, tmp_path, *, stage=True):
    join, options, page = _passing_preview_evidence(staged_test_inputs)
    if stage:
        _run(join, "preview", **options)
    brief = json.loads((join.run / "join/result.json").read_bytes())["brief_sha256"]
    private = tmp_path / "follow-inputs"
    private.mkdir(mode=0o700)
    feedback = private / (brief + ".json")
    feedback.write_text(json.dumps(dict(brief_sha256=brief, request="Please change the example.",
                                        state="review_required", live_dispatch_authorized=False),
                                   sort_keys=True) + "\n")
    feedback.chmod(0o600)
    instructions = private / "instructions.json"
    instructions.write_bytes(_json(dict(feedback_sha256=_digest(feedback.read_bytes()),
                                         left="Write one function left that returns 2.",
                                         right="Write one function right that returns 3.")))
    instructions.chmod(0o600)
    return join, dict(options, feedback=feedback, instructions=instructions), page


def test_first_pass_follow_creates_private_brief_and_repeats(staged_test_inputs, tmp_path):
    join, options, page = _first_pass_follow_inputs(staged_test_inputs, tmp_path)
    before = _snapshot(join.state_dir)
    sources = _snapshot(join.run)
    feedback_pin = _digest(options["feedback"].read_bytes())
    instructions = json.loads(options["instructions"].read_bytes())
    plan = json.loads((join.run / "plan").read_bytes())
    result = _run(join, "follow-up", **options)
    follow = result["follow_up"]
    output = join.state_dir / follow["filename"]
    assert follow == dict(filename="follow-up-" + options["feedback"].stem + ".json",
                          sha256=_digest(output.read_bytes()), feedback_sha256=feedback_pin,
                          state="review_required", live_dispatch_authorized=False)
    assert output.stat().st_mode & 0o777 == 0o600
    assert json.loads(output.read_bytes()) == dict(
        task_id="follow-up-" + feedback_pin, output_format="function-v1",
        arms=[dict(slot=arm["slot"], paths=[arm["path"]], instruction=instructions[arm["slot"]])
              for arm in plan["arms"]],
    )
    assert result["preview"]["sha256"] == _digest(page)
    assert result["receipt_sha256"] == options["expect_sha256"]
    after = _snapshot(join.state_dir)
    assert after.keys() - before.keys() == {output.relative_to(join.state_dir)}
    assert all(after[key] == value for key, value in before.items())
    assert _snapshot(join.run) == sources
    assert _run(join, "follow-up", **options) == result
    assert _snapshot(join.state_dir) == after


@pytest.mark.parametrize("defect", ["missing_page", "feedback", "instructions", "plan"])
def test_first_pass_follow_refuses_invalid_inputs_without_writes(staged_test_inputs, tmp_path, defect):
    join, options, _ = _first_pass_follow_inputs(staged_test_inputs, tmp_path, stage=defect != "missing_page")
    if defect == "feedback":
        options["feedback"].write_text("{}\n")
    elif defect == "instructions":
        options["instructions"].write_bytes(_json(dict(feedback_sha256="0" * 64, left="a", right="b")))
    elif defect == "plan":
        options["generation_plan_sha256"] = "0" * 64
    before = _snapshot(join.run.parent)
    with pytest.raises((ValueError, OSError)):
        _run(join, "follow-up", **options)
    assert _snapshot(join.run.parent) == before
