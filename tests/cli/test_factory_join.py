from argparse import Namespace
from datetime import timedelta
import hashlib
import json
import os

import pytest

from hermes_cli import factory_review, private_preview
from hermes_cli.factory_budget import assess_budget
from tests.cli.test_factory_budget import NOW, receipt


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


def _build_lineage_inputs(join, *, decision="ready", mismatch=None):
    joined_plan = json.loads((join.run / "plan.json").read_bytes())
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
    plan = _json(dict(workers=2, arms=arms, budget={"generation": 2}, **offline))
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
                fd, brief_pin, plan_pin, dict(recovered, receipt_sha256=current_pin), NOW,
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
