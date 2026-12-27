"""Verify retained evidence of offline Factory worker pairs."""

from collections.abc import Callable
from datetime import datetime
from hashlib import sha1, sha256
import json
import math
import re

from hermes_cli.factory_comparison import _worker_edit, require


_SLOTS = ("left", "right")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_GIT_ID = re.compile(r"[a-f0-9]{40}")
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_JOIN_SOURCES = {
    "run_offline_factory_profile.py", "offline_factory_review_plan.py",
    "offline_factory_change_source.py", "offline_factory_parallel.py",
}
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


def verify_local_execution(read, outcome, image_sha256):
    """Match a pinned correction's original workers to the offline CPU invocation.

    The operator identifies a trusted image independently. The immutable image
    and model path identify its artifact. A filename alone cannot name a model
    version, and no billing information is inferred from container timings.
    """
    if not _matches(_SHA256, image_sha256):
        raise ValueError("expected a local image digest")
    image = "sha256:" + image_sha256
    plan = _json(_evidence(read, "plan", limit=2**20, digest=outcome["plan_sha256"]), "plan")
    arms = _arms(plan)
    runtime, model = "/opt/llama-b12552/llama-completion", "/opt/qwen-model.gguf"
    execution = {}
    for slot, arm in arms.items():
        worker = outcome["workers"][slot]
        if worker["image"] != image:
            raise ValueError("unexpected offline image")
        prompt = _plan_prompt(arm)
        args = [
            "-i", "PATH=/usr/bin:/bin", "HOME=/tmp",
            "LD_LIBRARY_PATH=/opt/llama-b12552:/opt/debian/usr/lib/aarch64-linux-gnu",
            runtime, "-m", model, "-p", prompt.decode(), "-n", "192", "-c", "2048",
            "-t", "2", "--temp", "0", "--single-turn", "--no-display-prompt", "--simple-io",
        ]
        for kind in ("inspect", "after"):
            pin = worker["observed_inspection_sha256"][kind]
            raw = _evidence(read, f"generation/{slot}/generation.{kind}.json", digest=pin)
            container, = _json(raw, "local worker inspection")
            host, config = container["HostConfig"], container.get("Config")
            network = container.get("NetworkSettings")
            if (not isinstance(config, dict) or not isinstance(network, dict)
                    or not isinstance(network.get("Networks"), dict) or set(network["Networks"]) != {"none"}
                    or container["Image"] != image or container.get("Path") != "/usr/bin/env"
                    or container.get("Args") != args or config.get("Cmd") != args
                    or config.get("Entrypoint") != ["/usr/bin/env"] or config.get("Image") != image
                    or config.get("User") != "65534:65534" or container.get("Mounts") != []
                    or host.get("NetworkMode") != "none" or host.get("PidMode") != "" or host.get("IpcMode") != "private"
                    or host.get("ReadonlyRootfs") is not True or host.get("Privileged") is not False
                    or host.get("CapDrop") != ["ALL"] or host.get("SecurityOpt") != ["no-new-privileges"]
                    or host.get("Tmpfs") != {"/tmp": "rw,nosuid,nodev,noexec,size=64m"}
                    or host.get("Memory") != 2**31 or host.get("NanoCpus") != 2_000_000_000 or host.get("PidsLimit") != 32
                    or any(host.get(k) for k in ("Binds", "Mounts", "VolumesFrom", "Devices", "DeviceRequests", "CapAdd"))):
                raise ValueError("offline invocation or isolation mismatch")
        execution[slot] = dict(route="offline_container", image=image, runtime=runtime, model_path=model,
                               prompt_sha256=sha256(prompt).hexdigest(), output_sha256=worker["output_sha256"])
    return execution


def _join_path(value):
    # Accept simple literal names that Git emits without quoting and that can be
    # displayed as path labels. The reader never opens a path from a payload.
    return (_matches(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value) and len(value) <= 128
            and all(part.lower() not in (".", "..", ".git") and not part.startswith("-")
                    for part in value.split("/")))


def _join_identity(plan, result, *, generated=False):
    shared = {"base", "units", "state", "live_dispatch_authorized", "assignments", "task_id",
              "brief_sha256", "preview_sha256"}
    kind = "generated" if generated else "commit"
    if isinstance(plan, dict) and "context_files_sha256" in plan:
        shared.add("context_files_sha256")
    if generated:
        shared.add("generation_batch_sha256")
        if isinstance(plan, dict) and "output_repair" in plan:
            shared.add("output_repair")
    if (not isinstance(plan, dict) or not isinstance(result, dict)
            or plan.keys() != shared | {"expected_tree", "root", "run", "context_path", "context_sha256", "sources"}
            or result.keys() != shared | {"tree", "checkpoint_sha256", "patch_sha256", "review_plan",
                                          "candidate_executed", "tests_executed"}
            or any(plan[key] != result[key] for key in shared)
            or not all(_review_required(row) for row in (plan, result))
            or result["candidate_executed"] is not False or result["tests_executed"] is not False):
        raise ValueError(f"expected an offline, unexecuted {kind} join")
    units = plan["units"]
    pins = {"brief_sha256", "preview_sha256", "context_sha256"} | (shared & {"context_files_sha256"})
    if generated:
        pins.add("generation_batch_sha256")
        valid_units = units is None and plan["expected_tree"] is None and _matches(_GIT_ID, result["tree"])
        if "output_repair" in shared and any(type(row["output_repair"]) is not int or row["output_repair"] != 1
                                             for row in (plan, result)):
            raise ValueError("invalid generated join repair budget")
    else:
        valid_units = (isinstance(units, list) and len(units) == 2
                       and all(_matches(_GIT_ID, oid) for oid in [plan["expected_tree"], *units])
                       and units[0] != units[1] and plan["base"] not in units
                       and result["tree"] == plan["expected_tree"])
    sources = plan["sources"]
    if (not valid_units or not _matches(_GIT_ID, plan["base"])
            or not _matches(r"[a-z0-9][a-z0-9-]{0,79}", plan["task_id"])
            or not all(_matches(_SHA256, plan[key]) for key in pins)
            or not all(_matches(_SHA256, result[key]) for key in ("checkpoint_sha256", "patch_sha256"))
            or not isinstance(sources, dict) or sources.keys() != _JOIN_SOURCES
            or not all(_matches(_SHA256, value) for value in sources.values())
            or not all(isinstance(plan[key], str) and plan[key].startswith("/") and plan[key].isprintable()
                       for key in ("root", "run"))):
        raise ValueError(f"invalid {kind} join identity")
    assignments = plan["assignments"]
    if (not isinstance(assignments, dict) or assignments.keys() != set(_SLOTS)
            or not all(isinstance(paths, list) and len(paths) == 1 and _join_path(paths[0])
                       for paths in assignments.values())):
        raise ValueError(f"expected one literal file per {kind} assignment")
    left, right = (assignments[slot][0] for slot in _SLOTS)
    if (left == right or left.startswith(right + "/") or right.startswith(left + "/")
            or not _join_path(plan["context_path"]) or plan["context_path"] in (left, right)):
        raise ValueError("expected disjoint assignments and an unchanged context path")
    return {left, right}


def _join_tests(review_plan, changed, *, generated=False):
    kind = "generated" if generated else "commit"
    if not isinstance(review_plan, dict) or review_plan.keys() != {"tests", "affected", "review"}:
        raise ValueError(f"invalid {kind} join review plan")
    tests, affected, review = (review_plan[key] for key in ("tests", "affected", "review"))
    if (not isinstance(tests, dict) or tests.keys() != {"selected", "unmapped", "full_suite"}
            or tests["unmapped"] != [] or tests["full_suite"] is not False
            or not isinstance(review, dict) or review.keys() != {"pending", "unmapped", "unassigned"}):
        raise ValueError("expected a fully mapped test selection")
    for entries in (affected, tests["selected"]):
        if (not isinstance(entries, list) or len(entries) > 128 or not all(map(_join_path, entries))
                or entries != sorted(set(entries))):
            raise ValueError(f"invalid {kind} join review paths")
    pending = review["pending"]
    if (not isinstance(pending, list) or len(pending) > 128
            or not all(isinstance(owner, str) and 0 < len(owner) <= 128 and owner.isprintable()
                       for owner in pending) or pending != sorted(set(pending))
            or not pending or not set(affected).issuperset(changed)
            or review["unmapped"] != [] or review["unassigned"] != []
            or not tests["selected"] or changed.intersection(tests["selected"])):
        raise ValueError(f"inconsistent {kind} join review scope")
    return tests["selected"]


def _git_blob_oid(data):
    # This is the Git object format used in the full-index diff header.
    return sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


def _verify_append_patch(path, source, content, patch):
    """Verify an LF-only, single-hunk append to an ordinary Git text file."""
    if not path.endswith(".py") or (source and not source.endswith(b"\n")) or b"\r" in content:
        raise ValueError("unsupported generated join source format")
    source_lines = source.split(b"\n")[:-1]
    context = source_lines[-3:]
    additions = content[len(source):].split(b"\n")[:-1]
    start = len(source_lines) - len(context) + 1

    def line_range(first, count):
        return str(first) if count == 1 else f"{first},{count}"

    old_range = line_range(start if context else 0, len(context))
    new_range = line_range(start, len(context) + len(additions))
    header = (f"diff --git a/{path} b/{path}\n"
              f"index {_git_blob_oid(source)}..{_git_blob_oid(content)} 100644\n"
              f"--- a/{path}\n+++ b/{path}\n@@ -{old_range} +{new_range} @@\n").encode()
    body = (b"".join(b" " + line + b"\n" for line in context)
            + b"".join(b"+" + line + b"\n" for line in additions))
    if patch != header + body:
        raise ValueError("patch differs from the canonical generated append")


def _record_pin(row):
    return sha256(_record(row).encode()).hexdigest()


def _lesson_binding(item, task, pin):
    """Check the direct offline repair observation and its assignment-specific review."""
    proposal = item["lesson_proposal"]
    lesson = proposal["lesson"]
    evidence = lesson["offline_provenance"]
    delta = evidence["comparison"]
    text = lesson["text"]
    failed, passed = lesson["failed_receipt_sha256"], lesson["passed_receipt_sha256"]
    require(proposal["scope"] == "offline_factory_repair_observation" and proposal["state"] == "review_required")
    require(proposal["manifest_sha256"] == _record_pin(evidence)
            and evidence["live_dispatch_authorized"] is False and evidence["outcomes_verified_by_ci"] is False)
    require(isinstance(delta["fixed"], list) and delta["fixed"] and isinstance(evidence["tests"], dict)
            and set(delta["fixed"]) <= evidence["tests"].keys()
            and delta["regressed"] == [] and delta["still_failing"] == [])
    require(_matches(_SHA256, failed) and _matches(_SHA256, passed) and failed != passed
            and failed == delta["previous_execution_sha256"] and passed == evidence["execution_sha256"])
    require(lesson["task_id"] != task and all(_matches(r"[a-z0-9]+(?:-[a-z0-9]+)*", lesson[k])
                                                for k in ("task_id", "lesson_id")))
    require(isinstance(text, str) and text.strip() and text.isprintable() and len(text.encode()) <= 1024)

    review = item["lesson_review"]
    author, reviewer = proposal["author"], review["reviewer"]
    require(all(isinstance(name, str) and name.isprintable() and name.strip() == name
                and 0 < len(name) <= 100 for name in (author, reviewer)) and author.casefold() != reviewer.casefold())
    proposal_pin = _record_pin(proposal)
    require(pin == item["lesson_review_sha256"] == _record_pin(review))
    require(review["live_dispatch_authorized"] is False and review == dict(
        reviewer=reviewer, task=task, slot=item["slot"], path=item["paths"][0],
        instruction_sha256=sha256(item["instruction"].encode()).hexdigest(),
        proposal_sha256=proposal_pin, verdict="approve", state="review_required", live_dispatch_authorized=False))
    return dict(lesson_review_sha256=pin, lesson_proposal_sha256=proposal_pin,
                reference_sha256=sha256(text.encode()).hexdigest())


def _join_lesson(raw, arms, pin):
    """Verify one previously reviewed input. This grants no authority to select or run it."""
    task = arms["left"]["task_id"]
    require(_matches(_SHA256, pin) and sha256(raw).hexdigest() == arms["left"]["brief_sha256"])
    brief = _json(raw, "lesson brief")
    require(brief.keys() == {"task_id", "output_format", "arms"} and brief["task_id"] == task
            and brief["output_format"] == "function-v1" and isinstance(brief["arms"], list)
            and len(brief["arms"]) == 2 and {item["slot"] for item in brief["arms"]} == set(_SLOTS))
    binding = None
    for item in brief["arms"]:
        slot = item["slot"]
        arm = arms[slot]
        instruction = arm["instruction"]
        require(item["paths"] == [arm["path"]] and item["instruction"] == instruction
                and instruction.isprintable() and len(instruction.encode()) <= 2048)
        fields = {"slot", "paths", "instruction"}
        expected = {"base", "brief_sha256", "instruction", "live_dispatch_authorized", "output_format",
                    "path", "preview_sha256", "slot", "source", "source_sha256", "state", "task_id"}
        if "lesson_proposal" in item:
            require(binding is None)
            fields.update({"lesson_proposal", "lesson_review", "lesson_review_sha256"})
            pins = _lesson_binding(item, task, pin)
            require(pins.items() <= arm.items() and arm["reference"] == item["lesson_proposal"]["lesson"]["text"])
            expected.update(pins)
            expected.add("reference")
            binding = dict(slot=slot, **pins)
        require(item.keys() == fields and arm.keys() == expected)
    require(binding is not None)
    return binding


def _join_generation(read, join_plan, plan_sha256, lesson_pin):
    outcome = verify_outcome(read, plan_sha256=plan_sha256, batch_sha256=join_plan["generation_batch_sha256"])
    plan = _json(_evidence(read, "plan", limit=2**20, digest=plan_sha256), "generation plan")
    if plan["budget"].get("output_repair") != join_plan.get("output_repair"):
        raise ValueError("generation and join repair budgets differ")
    arms = _arms(plan)
    lesson = None
    if lesson_pin is not None:
        require("output_repair" not in plan["budget"])
        lesson = _join_lesson(_evidence(read, "generation/brief.json"), arms, lesson_pin)
    edits = {}
    for slot, arm in arms.items():
        if (any(arm[key] != join_plan[key] for key in ("task_id", "base", "brief_sha256", "preview_sha256"))
                or [arm["path"]] != join_plan["assignments"][slot]):
            raise ValueError("generation and join assignments differ")
        output = _evidence(read, f"generation/{slot}/generation.stdout", limit=16384,
                           digest=outcome["workers"][slot]["output_sha256"])
        edits[slot] = (arm["source"].encode(), _worker_edit(arm, output, reviewed_lesson=lesson))
    return outcome, edits, lesson


def _join_workers(plan, files, *, edits=None):
    batch = _json(files["build-batch.json"], "build batch")
    if (not isinstance(batch, dict) or batch.keys() != {"jobs", "wall_seconds", "workers"}
            or type(batch["workers"]) is not int or batch["workers"] != 2
            or not isinstance(batch["jobs"], dict) or batch["jobs"].keys() != set(_SLOTS)):
        raise ValueError("expected an original two-worker build batch")
    jobs, workers = batch["jobs"], {}
    for i, slot in enumerate(_SLOTS):
        job = jobs[slot]
        path, = plan["assignments"][slot]
        patch = files[f"{slot}.patch"]
        pin = sha256(patch).hexdigest()
        if edits is None:
            identity = dict(commit=plan["units"][i])
        else:
            source, content = edits[slot]
            identity = dict(content_sha256=sha256(content).hexdigest())
        if (not isinstance(job, dict) or job.keys() != {"status", "value", "started_ns", "finished_ns"}
                or job["status"] != "ok" or job["value"] != dict(**identity, paths=[path], sha256=pin)):
            raise ValueError(f"{slot} build receipt differs from its assignment or patch")
        start, finish = job["started_ns"], job["finished_ns"]
        if type(start) is not int or type(finish) is not int or not 0 <= start < finish <= 2**63 - 1:
            raise ValueError(f"invalid {slot} build timing")
        if edits is None:
            header = f"diff --git a/{path} b/{path}\n".encode()
            if not patch.startswith(header) or b"\ndiff --git " in patch or len(patch) == len(header):
                raise ValueError(f"expected a one-file {slot} patch for its assigned path")
        else:
            _verify_append_patch(path, source, content, patch)
        workers[slot] = dict(**identity, path=path, patch_sha256=pin, duration_ns=finish - start)
    wall = batch["wall_seconds"]
    span = max(job["finished_ns"] for job in jobs.values()) - min(job["started_ns"] for job in jobs.values())
    if not _seconds(wall) or span / 1e9 > wall + _ROUNDING_SECONDS:
        raise ValueError("inconsistent build batch timing")
    return workers


def verify_join(read: Callable[[str], bytes], *, result_sha256: str,
                generation_plan_sha256: str | None = None, lesson_review_sha256: str | None = None) -> dict:
    """Verify the simple planner join through a caller-confined run reader.

    For generated joins the additional pin selects the original parent run,
    with the join in its fixed subdirectory. Both outputs are checked as data.
    The pin binds receipt contents. Git objects and context contents are outside
    this snapshot, so the matching tree and selection are retained claims.
    """
    if not _matches(_SHA256, result_sha256):
        raise ValueError("expected a SHA-256 join result pin")
    generated = generation_plan_sha256 is not None
    require(lesson_review_sha256 is None or (generated and _matches(_SHA256, lesson_review_sha256)))
    if generated and not _matches(_SHA256, generation_plan_sha256):
        raise ValueError("expected a SHA-256 generation plan pin")
    join_read = (lambda name: read("join/" + name)) if generated else read
    result = _json(_evidence(join_read, "result.json", limit=2**20, digest=result_sha256), "join result")
    names = ("plan.json", "build.started", "build-batch.json", "left.patch", "right.patch")
    files = {name: _evidence(join_read, name) for name in names}
    plan = _json(files["plan.json"], "join plan")
    changed = _join_identity(plan, result, generated=generated)
    reserved = b"reserved once\n"
    if (files["plan.json"] != (json.dumps(plan, indent=2, sort_keys=True) + "\n").encode()
            or files["build.started"] != reserved or _evidence(join_read, "join.started") != reserved):
        raise ValueError("invalid join plan encoding or phase reservation")
    # Match the planner checkpoint's canonical file digest map, including its spaces.
    pins = {name: sha256(raw).hexdigest() for name, raw in files.items()}
    checkpoint = sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
    if checkpoint != result["checkpoint_sha256"]:
        raise ValueError("join checkpoint digest mismatch")
    generation = edits = lesson = None
    if generated:
        generation, edits, lesson = _join_generation(read, plan, generation_plan_sha256, lesson_review_sha256)
    workers = _join_workers(plan, files, edits=edits)
    patch = _evidence(join_read, "joined.patch", limit=2 * 65536, digest=result["patch_sha256"])
    if patch != files["left.patch"] + files["right.patch"]:
        raise ValueError("joined patch differs from the ordered worker patches")
    selected = _join_tests(result["review_plan"], changed, generated=generated)
    outcome = dict(kind="generated_join" if generated else "commit_join",
                   plan_sha256=pins["plan.json"], task_id=plan["task_id"], base=plan["base"],
                   tree=result["tree"], checkpoint_sha256=checkpoint, patch_sha256=result["patch_sha256"],
                   workers=workers, selected_tests=selected, tests_executed=False,
                   candidate_executed=False, state="review_required", live_dispatch_authorized=False)
    if generated:
        outcome["generation"] = generation
    if lesson is not None:
        outcome["lesson"] = lesson
    return outcome
