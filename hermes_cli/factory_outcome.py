"""Verify the retained evidence of one offline Factory generation pair."""

from collections.abc import Callable
from datetime import datetime
from hashlib import sha256
import json
import math
import re


_SLOTS = ("left", "right")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_ROUNDING_SECONDS = 0.001  # The producer rounds elapsed values to milliseconds.


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _evidence(read, path, *, limit=65536, digest=None):
    try:
        raw = read(path)
    except (KeyError, OSError, ValueError):
        raise ValueError(f"cannot read retained {path}") from None
    if not isinstance(raw, bytes) or not 0 < len(raw) <= limit:
        raise ValueError(f"invalid retained {path} size")
    if digest is not None and sha256(raw).hexdigest() != digest:
        raise ValueError(f"retained {path} digest mismatch")
    return raw


def _json(raw, label):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_float=_finite_float, parse_constant=_finite_float)
    except (RecursionError, ValueError):
        raise ValueError(f"invalid retained {label} JSON") from None


def _record(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _review_required(record):
    return record.get("state") == "review_required" and record.get("live_dispatch_authorized") is False


def _arms(plan):
    if (not isinstance(plan, dict) or not _review_required(plan)
            or type(plan.get("workers")) is not int or plan["workers"] != 2
            or not isinstance(plan.get("arms"), list) or len(plan["arms"]) != 2):
        raise ValueError("expected an offline plan for two workers")
    arms = {}
    paths = set()
    for arm in plan["arms"]:
        if not isinstance(arm, dict) or not _review_required(arm):
            raise ValueError("invalid plan assignment")
        slot = arm.get("slot")
        path = arm.get("path")
        source = arm.get("source")
        if (slot not in _SLOTS or slot in arms or not isinstance(path, str)
                or not path.isprintable() or "\\" in path
                or any(part in ("", ".", "..") for part in path.split("/")) or path in paths
                or not _matches(r"[a-z0-9][a-z0-9-]{0,79}", arm.get("task_id"))
                or not _matches(r"[a-f0-9]{40}", arm.get("base"))
                or not all(_matches(_SHA256, arm.get(key)) for key in
                           ("brief_sha256", "preview_sha256", "source_sha256"))
                or not isinstance(source, str) or len(source.encode()) > 32768 or "\0" in source
                or sha256(source.encode()).hexdigest() != arm["source_sha256"]):
            raise ValueError("invalid plan assignment")
        arms[slot] = arm
        paths.add(path)
    if any(arms["left"][key] != arms["right"][key]
           for key in ("task_id", "base", "brief_sha256", "preview_sha256")):
        raise ValueError("plan assignments disagree on task lineage")
    return arms


def _plan_prompt(arm):
    # Match the offline producer's local_prompt. Verify bytes without running them.
    instruction = arm.get("instruction")
    reference = arm.get("reference")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("missing plan instruction")
    prompt = "Existing Python file for context only:\n" + arm["source"] + "\n"
    if "reference" in arm:
        if not isinstance(reference, str) or sha256(reference.encode()).hexdigest() != arm.get("reference_sha256"):
            raise ValueError("invalid plan reference")
        prompt += "Reference only. Do not reproduce:\n" + reference + "\nTask:\n"
    prompt += instruction
    if "reference" in arm or arm.get("output_format") == "function-v1":
        prompt += "\nReturn one Python function only. No docstrings, comments or examples."
    return prompt.encode()


def _pair(read, plan, batch):
    budget = plan.get("budget")
    if (not isinstance(budget, dict) or type(budget.get("generation")) is not int
            or budget["generation"] != 2
            or budget.keys() - {"generation", "output_repair"}):
        raise ValueError("expected a two-worker generation budget")
    if _evidence(read, "generation/generation.started") != b"reserved once\n":
        raise ValueError("invalid generation reservation")
    fields = {"workers", "jobs", "wall_seconds"}
    if not isinstance(batch, dict):
        raise ValueError("invalid generation batch")
    if "output_repair" in budget:
        if (type(budget["output_repair"]) is not int or budget["output_repair"] != 1
                or batch.keys() != fields | {"initial_sha256", "repair"}
                or batch["repair"] is not None or not _matches(_SHA256, batch["initial_sha256"])):
            raise ValueError("expected the original pair without a generation repair")
        if _evidence(read, "generation/initial.started") != b"reserved once\n":
            raise ValueError("invalid initial reservation")
        raw = _evidence(read, "generation/initial-batch.json", digest=batch["initial_sha256"])
        if _record(_json(raw, "initial batch")) != _record({key: batch[key] for key in fields}):
            raise ValueError("generation batch differs from the initial pair")
    elif batch.keys() != fields:
        raise ValueError("invalid generation batch fields")
    jobs = batch["jobs"]
    if (type(batch["workers"]) is not int or batch["workers"] != 2
            or not isinstance(jobs, dict) or jobs.keys() != set(_SLOTS)):
        raise ValueError("expected one job for each assigned worker")
    return jobs


def _seconds(value):
    return type(value) in (int, float) and 0 <= value <= (2**63 - 1) / 1e9


def _container_receipt(read, job_path, image):
    snapshots = []
    for name, status in (("generation.inspect.json", "created"), ("generation.after.json", "exited")):
        raw = _evidence(read, f"{job_path}/{name}")
        data = _json(raw, "container inspection")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise ValueError("expected one container per worker inspection")
        container = data[0]
        state = container.get("State")
        host = container.get("HostConfig")
        if (not _matches(_SHA256, container.get("Id")) or container.get("Image") != image
                or type(container.get("RestartCount")) is not int or container["RestartCount"] != 0
                or not isinstance(host, dict) or host.get("NetworkMode") != "none"
                or not isinstance(state, dict) or state.get("Status") != status
                or state.get("Running") is not False or state.get("OOMKilled") is not False
                or state.get("Error") != ""
                or type(state.get("ExitCode")) is not int or state["ExitCode"] != 0):
            raise ValueError("invalid offline worker inspection")
        snapshots.append(container)
    before, after = snapshots
    if before["Id"] != after["Id"]:
        raise ValueError("worker container changed between inspections")

    timestamps = [after["State"].get(key) for key in ("StartedAt", "FinishedAt")]
    if not all(_matches(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z", value)
               for value in timestamps):
        raise ValueError("invalid container timestamps")
    started, finished = map(datetime.fromisoformat, timestamps)
    if finished < started or started.year == 1:
        raise ValueError("invalid container timing")
    return after["Id"], (finished - started).total_seconds()


def _worker(read, slot, arm, plan_sha256, job):
    if (not isinstance(job, dict) or job.keys() != {"status", "value", "started_ns", "finished_ns"}
            or job["status"] != "ok" or not isinstance(job["value"], dict)):
        raise ValueError(f"expected a successful {slot} generation job")
    start, finish = job["started_ns"], job["finished_ns"]
    if type(start) is not int or type(finish) is not int or not 0 <= start < finish <= 2**63 - 1:
        raise ValueError(f"invalid {slot} job timing")
    value = job["value"]
    path = f"generation/{slot}"
    receipt = _json(_evidence(read, f"{path}/result.json"), "worker result")
    if _record(receipt) != _record(value):
        raise ValueError(f"{slot} result differs from the generation batch")
    prompt = _evidence(read, f"{path}/prompt.txt", limit=1536)
    if prompt != _plan_prompt(arm):
        raise ValueError(f"{slot} prompt differs from its plan assignment")
    output = _evidence(read, f"{path}/generation.stdout", limit=16384)
    output_sha256 = sha256(output).hexdigest()
    expected = dict(task_id=arm["task_id"], slot=slot, plan_sha256=plan_sha256,
                    source_sha256=arm["source_sha256"], state="review_required", terminal=True,
                    client_exit=0, container_exit=0, output_sha256=output_sha256,
                    prompt_sha256=sha256(prompt).hexdigest())
    if (not all(type(value.get(key)) is type(field) and value[key] == field for key, field in expected.items())
            or not _matches(_IMAGE, value.get("image"))):
        raise ValueError(f"invalid {slot} terminal generation receipt")
    image = value["image"]
    container_id, container_seconds = _container_receipt(read, path, image)
    seconds = value.get("seconds")
    job_seconds = (finish - start) / 1e9
    if (container_seconds > job_seconds + _ROUNDING_SECONDS or
            (seconds is not None and (not _seconds(seconds)
                                      or seconds > job_seconds + _ROUNDING_SECONDS
                                      or container_seconds > seconds + _ROUNDING_SECONDS))):
        raise ValueError(f"inconsistent {slot} worker timing")
    return container_id, dict(source_sha256=arm["source_sha256"], output_sha256=output_sha256,
                              image=image, seconds=seconds, model=None, route=None, cost=None)


def verify_outcome(read: Callable[[str], bytes], *, plan_sha256: str, batch_sha256: str) -> dict:
    """Read through a caller-confined, read-only run root and verify both pins.

    The receipt covers the original retained generation pair. It cannot show
    what ran outside the supplied evidence or whether generated output works.
    """
    if not _matches(_SHA256, plan_sha256) or not _matches(_SHA256, batch_sha256):
        raise ValueError("expected SHA-256 plan and batch pins")
    plan = _json(_evidence(read, "plan", limit=2**20, digest=plan_sha256), "plan")
    _evidence(read, "generation/plan.json", limit=2**20, digest=plan_sha256)
    batch = _json(_evidence(read, "generation/generation-batch.json", digest=batch_sha256), "batch")
    arms = _arms(plan)
    jobs = _pair(read, plan, batch)
    containers, workers = set(), {}
    for slot in _SLOTS:
        container, workers[slot] = _worker(read, slot, arms[slot], plan_sha256, jobs[slot])
        containers.add(container)
    if len(containers) != len(_SLOTS):
        raise ValueError("expected a distinct container for each worker")
    wall = batch["wall_seconds"]
    span = max(job["finished_ns"] for job in jobs.values()) - min(job["started_ns"] for job in jobs.values())
    if not _seconds(wall) or span / 1e9 > wall + _ROUNDING_SECONDS:
        raise ValueError("inconsistent generation batch timing")
    return dict(task_id=arms["left"]["task_id"], plan_sha256=plan_sha256, batch_sha256=batch_sha256,
                workers=workers, state="review_required", live_dispatch_authorized=False)
