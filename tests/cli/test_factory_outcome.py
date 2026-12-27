from hashlib import sha256
import json

import pytest

from hermes_cli.factory_outcome import verify_outcome


_BATCH = "generation/generation-batch.json"
_INITIAL = "generation/initial-batch.json"
_IMAGE = "sha256:" + "a" * 64


def _digest(raw):
    return sha256(raw).hexdigest()


def _encode(record):
    return (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()


def _fixture(*, with_initial=True):
    arms = []
    offline = dict(state="review_required", live_dispatch_authorized=False)
    for slot in ("left", "right"):
        source = f"# synthetic {slot}\n"
        arms.append(dict(task_id="synthetic-task", slot=slot, path=f"{slot}.py", source=source,
                         source_sha256=_digest(source.encode()), instruction="Return an integer.",
                         output_format="function-v1", base="b" * 40, brief_sha256="c" * 64,
                         preview_sha256="d" * 64, **offline))
    budget = dict(generation=2)
    if with_initial:
        budget["output_repair"] = 1
    plan = _encode(dict(arms=arms, workers=2, budget=budget, **offline))
    files = {"plan": plan, "generation/plan.json": plan, "generation/generation.started": b"reserved once\n"}
    jobs = {}
    for index, arm in enumerate(arms):
        slot = arm["slot"]
        directory = f"generation/{slot}"
        output = f"def {slot}():\n    return {index}\n".encode()
        prompt = (f"Existing Python file for context only:\n# synthetic {slot}\n\nReturn an integer."
                  "\nReturn one Python function only. No docstrings, comments or examples.").encode()
        value = dict(task_id=arm["task_id"], slot=slot, plan_sha256=_digest(plan),
                     source_sha256=arm["source_sha256"], image=_IMAGE, terminal=True,
                     client_exit=0, container_exit=0, seconds=2.1, state="review_required",
                     prompt_sha256=_digest(prompt), output_sha256=_digest(output))
        jobs[slot] = dict(status="ok", value=value, started_ns=1_000_000_000 + index,
                          finished_ns=4_000_000_000 + index)
        files.update({f"{directory}/result.json": _encode(value),
                      f"{directory}/generation.stdout": output, f"{directory}/prompt.txt": prompt})
        container = dict(Id=str(index + 1) * 64, Image=_IMAGE, RestartCount=0,
                         HostConfig=dict(NetworkMode="none"))
        state = dict(Running=False, OOMKilled=False, Error="", ExitCode=0)
        files[f"{directory}/generation.inspect.json"] = _encode([
            dict(container, State=dict(state, Status="created")),
        ])
        files[f"{directory}/generation.after.json"] = _encode([
            dict(container, State=dict(state, Status="exited", StartedAt="2026-01-02T03:00:00.000000123Z",
                                       FinishedAt="2026-01-02T03:00:02.000000123Z")),
        ])
    batch = dict(workers=2, wall_seconds=3.1, jobs=jobs)
    if with_initial:
        files[_INITIAL] = _encode(batch)
        files["generation/initial.started"] = b"reserved once\n"
        batch.update(initial_sha256=_digest(files[_INITIAL]), repair=None)
    files[_BATCH] = _encode(batch)
    return files


def _verify(files, **pin_overrides):
    pins = dict(plan_sha256=_digest(files["plan"]), batch_sha256=_digest(files[_BATCH]))
    pins.update(pin_overrides)
    return verify_outcome(files.__getitem__, **pins)


@pytest.mark.parametrize("with_initial", [True, False])
def test_verifies_only_the_retained_generation_outcome(with_initial):
    files = _fixture(with_initial=with_initial)
    outcome = _verify(files)
    plan = json.loads(files["plan"])
    assert outcome == dict(
        task_id="synthetic-task", plan_sha256=_digest(files["plan"]),
        batch_sha256=_digest(files[_BATCH]), state="review_required", live_dispatch_authorized=False,
        workers={arm["slot"]: dict(source_sha256=arm["source_sha256"],
                                   output_sha256=_digest(files[f"generation/{arm['slot']}/generation.stdout"]),
                                   image=_IMAGE, seconds=2.1, model=None, route=None, cost=None)
                 for arm in plan["arms"]},
    )


@pytest.mark.parametrize("field", ["plan_sha256", "batch_sha256"])
def test_each_supplied_pin_must_match(field):
    files = _fixture()
    with pytest.raises(ValueError, match="digest mismatch"):
        _verify(files, **{field: "0" * 64})


@pytest.mark.parametrize(("path", "error"), [
    ("generation/plan.json", "digest mismatch"),
    (_INITIAL, "digest mismatch"),
    ("generation/generation.started", "invalid generation reservation"),
    ("generation/right/prompt.txt", "prompt differs"),
    ("generation/right/generation.stdout", "terminal generation receipt"),
])
def test_rejects_tampering_in_an_evidence_file(path, error):
    files = _fixture()
    files[path] += b"\n"
    with pytest.raises(ValueError, match=error):
        _verify(files)


def test_rejects_successor_output_even_with_a_matching_final_pin():
    files = _fixture()
    batch = json.loads(files[_BATCH])
    batch["repair"] = dict(slot="left", successor_sha256="e" * 64)
    files[_BATCH] = _encode(batch)
    with pytest.raises(ValueError, match="without a generation repair"):
        _verify(files)


def test_rejects_duplicate_job_even_with_a_matching_batch_pin():
    files = _fixture()
    files[_BATCH] = files[_BATCH].replace(b'"right": ', b'"left": ', 1)
    with pytest.raises(ValueError, match="invalid retained batch JSON"):
        _verify(files)


def test_rejects_duplicate_assignment_even_with_a_matching_plan_pin():
    files = _fixture()
    plan = json.loads(files["plan"])
    plan["arms"][1]["path"] = plan["arms"][0]["path"]
    files["generation/plan.json"] = files["plan"] = _encode(plan)
    with pytest.raises(ValueError, match="invalid plan assignment"):
        _verify(files)


def test_rejects_a_worker_receipt_that_disagrees_with_the_batch():
    files = _fixture()
    path = "generation/right/result.json"
    value = json.loads(files[path])
    value["client_exit"] = False
    files[path] = _encode(value)
    with pytest.raises(ValueError, match="result differs"):
        _verify(files)


@pytest.mark.parametrize(("field", "bad_value", "error"), [
    ("source_sha256", "0" * 64, "terminal generation receipt"),
    ("terminal", False, "terminal generation receipt"),
    ("container_exit", 1, "terminal generation receipt"),
    ("seconds", 4, "inconsistent left worker timing"),
])
def test_checks_pinned_worker_fields_against_observed_evidence(field, bad_value, error):
    files = _fixture(with_initial=False)
    batch = json.loads(files[_BATCH])
    value = batch["jobs"]["left"]["value"]
    value[field] = bad_value
    files[_BATCH] = _encode(batch)
    files["generation/left/result.json"] = _encode(value)
    with pytest.raises(ValueError, match=error):
        _verify(files)


def test_allows_unavailable_client_duration():
    files = _fixture(with_initial=False)
    batch = json.loads(files[_BATCH])
    value = batch["jobs"]["left"]["value"]
    del value["seconds"]
    files[_BATCH] = _encode(batch)
    files["generation/left/result.json"] = _encode(value)
    assert _verify(files)["workers"]["left"]["seconds"] is None


def test_rejects_one_container_as_evidence_for_both_workers():
    files = _fixture()
    for name in ("generation.inspect.json", "generation.after.json"):
        files[f"generation/right/{name}"] = files[f"generation/left/{name}"]
    with pytest.raises(ValueError, match="distinct container"):
        _verify(files)
