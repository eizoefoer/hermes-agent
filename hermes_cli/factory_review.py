"""Local handoff for an independently pinned Factory correction or first join.

No live worker, candidate, shell, or provider is started here. Writes are
confined to private reviews and explicitly requested test bundles, previews and briefs. Pins
protect transitions. The original export must come from a trusted source.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import secrets
from contextlib import contextmanager

from hermes_cli.factory_budget import assess_budget
from hermes_cli.factory_comparison import _worker_edit, checked_inputs, compare_correction, digest, document, require
from hermes_cli.factory_outcome import _SHA256, _arms, _join_path, _matches, verify_join, verify_local_execution, verify_outcome


@contextmanager
def _directory(path, *, parent=None):
    """Walk each component without following links, including the run root."""
    if parent is None:
        path = path.absolute()
        fd = os.open(path.anchor, os.O_DIRECTORY | os.O_RDONLY)
        parts = path.parts[1:]
    else:
        require(not path.is_absolute())
        fd = os.dup(parent)
        parts = path.parts
    try:
        for part in parts:
            require(part != "..")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(path, limit=1 << 20, *, parent=None, private=False):
    with _directory(path.parent, parent=parent) as directory:
        if private:
            folder = os.fstat(directory)
            require(folder.st_uid == getattr(os, "geteuid")() and stat.S_IMODE(folder.st_mode) == 0o700)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
        if private:
            require(info.st_uid == folder.st_uid and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
        data = source.read(limit + 1)
        require(len(data) == info.st_size)
    return data


def _test_files(args, outcome, read):
    """Recover the exact selected files without executing the original workers."""
    require(outcome.get("kind") == "generated_join")
    selected = outcome["selected_tests"]
    inputs = [(args.selected_test_file, args.selected_test_sha256)]
    inputs.extend(getattr(args, "additional_selected_test", None) or [])
    require(len(inputs) == len(selected))
    files = {}
    for path, (test_file, pin) in zip(selected, inputs, strict=True):
        files[path] = _read(Path(test_file), limit=65536)
        require(digest(files[path]) == pin)
    for arm in document(read("plan"))["arms"]:
        slot = arm["slot"]
        worker = outcome["workers"][slot]
        content = _worker_edit(arm, read(f"generation/{slot}/generation.stdout"),
                               reviewed_lesson=outcome.get("lesson"))
        require(digest(content) == worker["content_sha256"] and len(content) <= 65536)
        files[worker["path"]] = content
    require(len(files) == len(selected) + 2)
    return files


def _test_tar(files):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.mode = 0o644
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return buf.getvalue()


def _context_map(raw, assembly, selection, plan):
    """The original source preview pins the map even on joins predating its separate digest."""
    require(digest(raw) == assembly["preview_sha256"])
    preview = document(raw)
    require(all(preview[key] == assembly[key] for key in (
        "assignments", "task_id", "base", "brief_sha256", "context_path", "context_sha256",
    )) and preview["review_plan"] == selection)
    pins = preview["file_sha256"]
    require(isinstance(pins, dict))
    context = digest(json.dumps(pins, sort_keys=True).encode())
    require(preview["context_files_sha256"] == context == assembly.get("context_files_sha256", context))
    for arm in plan["arms"]:
        require(pins[arm["path"]] == arm["source_sha256"])
    return pins, context


def _test_bundle(args, outcome, read):
    """Package an entire pinned context. Only the operator supplies filesystem paths."""
    files = _test_files(args, outcome, read)
    assembly = document(read("join/plan.json"))
    selection = document(read("join/result.json"))["review_plan"]
    pins, context = _context_map(_read(args.source_preview), assembly, selection, document(read("plan")))
    require(len(pins) <= 256)
    for path in outcome["selected_tests"]:
        require(pins[path] == digest(files[path]))
    for name, source in getattr(args, "test_support", None) or ():
        require(name in pins and name not in files and _join_path(name))
        files[name] = _read(Path(source), limit=65536)
        require(digest(files[name]) == pins[name])

    # Reject missing helpers and file/directory collisions before staging.
    require(files.keys() == pins.keys())
    for name in files:
        require(_join_path(name) and not any(str(parent) in files for parent in Path(name).parents))
    archive = _test_tar(files)
    require(len(archive) <= 1 << 20)
    return archive, dict(filename=args.join_sha256 + ".tests.tar", sha256=digest(archive),
                         files={name: digest(data) for name, data in files.items()}), context


def _check_failure_sections(lines, failures):
    """A comparison must cover a single report, including all failure details."""
    rule, separator = "=" * 70, "-" * 70
    start = next(i for i, line in enumerate(lines) if not line or line.startswith((rule, separator)))
    index = start + int(not lines[start])
    end = len(lines) - 4  # The common reader already verified the final summary.
    for _ in range(failures):
        require(index + 3 < end and lines[index] == rule and lines[index + 1].startswith("FAIL: ")
                and lines[index + 2] == separator and lines[index + 3])
        index += 3
        while index < end and lines[index] != rule:
            line = lines[index].lstrip()
            require(not line.startswith((separator, rule, "FAIL:", "ERROR:", "Ran ", "OK", "FAILED"))
                    and not (line.startswith("test") and " ... " in line))
            index += 1
    require(index == end)


def _initial_suite(evidence, bundle, outcome, read, *, matching=False):
    """Correlate the original Factory export with a full bundle, without asserting who ran it."""
    from hermes_cli.factory_comparison import _entries, _transcript

    directory, manifest = evidence
    with _directory(Path(directory)) as root:
        checked = checked_inputs(lambda name: _read(Path(name), parent=root), manifest)
        original = document(checked("initial-review.json"))
        require(original["candidate_executed"] is False and original["tests_executed"] is False)
        refs = original["sha256"]
        # The operator export and the join receipt serialize the same object differently.
        joined = checked("joined.json")
        require(_encode(document(joined)) == _encode(document(read("join/result.json"))))
        require(refs["joined.json"] == digest(joined))
        require(checked("plan") == read("plan") and refs["plan"] == digest(read("plan")))
        patch = checked("join/joined.patch")
        require(patch == read("join/joined.patch") and refs["join/joined.patch"] == digest(patch))
        for slot in ("left", "right"):
            name = f"generation/{slot}/generation.stdout"
            require(refs[name] == digest(read(name)) == digest(_read(Path(name), parent=root)))
        require({key[4:]: value for key, value in refs.items() if key.startswith("app/")} == bundle["files"])
        # Only the already validated bundle supplies relative application names.
        for path, pin in bundle["files"].items():
            require(digest(_read(Path("app") / path, limit=65536, parent=root)) == pin)
        frozen = _entries(checked("frozen.sha256"))
        selected = outcome["selected_tests"]
        for path in selected:
            require([v for k, v in frozen.items() if k.endswith("/seed/" + path)] == [bundle["files"][path]])
        log = checked("initial-tests.log")
        code = checked("initial-tests.exit")
    cases, failed, failures = _transcript(log, code, selected)
    if not failures:
        # Success has one row per method, no detail section and a four-line footer.
        # A second result or error after a blank line must never project as a pass.
        require(log.decode("utf-8").splitlines()[len(cases):-4] in ([], [""]))
    elif matching:
        _check_failure_sections(log.decode("utf-8").splitlines(), failures)
    tests = []
    for path in selected:
        prefix = path.removesuffix(".py") + "."
        failed_count = sum(case.startswith(prefix) for case in failed)
        tests.append(dict(path=path, test_sha256=bundle["files"][path],
                          test_count=sum(case.startswith(prefix) for case in cases),
                          failed_test_count=failed_count, verdict="fail" if failed_count else "pass"))
    observed = dict(origin="retained_initial_suite", ci_verified=False, manifest_sha256=manifest,
                    archive_sha256=bundle["sha256"], log_sha256=digest(log), exit_sha256=digest(code),
                    test_count=len(cases), failed_test_count=len(failed), failure_count=failures,
                    verdict="fail" if failures else "pass", tests=tests)
    if matching:
        # Compare identities, not just counts. Never return method names or the transcript.
        observed["methods_sha256"] = digest(_encode(sorted(cases)))
    return observed


def _observed_test(args, outcome, read):
    """Bind every selected test exit to the reviewed generated pair. Never trust or echo its streams."""
    selected = outcome["selected_tests"]
    files = _test_files(args, outcome, read)
    raw = _read(args.execution, limit=65536)
    require(digest(raw) == args.execution_sha256)
    # The producer emits an object for one suite and an ordered array with
    # explicit paths for larger selections. Neither format admits partial results.
    multiple = len(selected) > 1
    rows = document(raw) if multiple else [document(raw)]
    require(isinstance(rows, list) and len(rows) == len(selected))
    fields = {"archive", "exit", "observed", "result", "state", "stderr", "test", "tree"}
    if multiple:
        fields.add("path")
    tests = []
    for path, row in zip(selected, rows, strict=True):
        require(isinstance(row, dict) and row.keys() == fields and (not multiple or row["path"] == path))
        require(row["state"] == "review_required" and row["result"] == args.join_sha256
                and row["tree"] == outcome["tree"] and type(row["exit"]) is int and 0 <= row["exit"] <= 255
                and isinstance(row["observed"], str) and isinstance(row["stderr"], str))
        pin = digest(files[path])
        require(pin == row["test"])
        tests.append(dict(path=path, exit=row["exit"], verdict="pass" if row["exit"] == 0 else "fail",
                          test_sha256=pin))

    archive_pin = digest(_test_tar(files))
    require(all(row["archive"] == archive_pin for row in rows))
    observed = dict(execution_sha256=args.execution_sha256, archive_sha256=archive_pin,
                    origin="operator_supplied", ci_verified=False)
    if not multiple:
        return dict(observed, **tests[0])
    return dict(observed, tests=tests, verdict="fail" if any(test["exit"] for test in tests) else "pass")


def _bind_inspections(read, outcome):
    # The operator export pins the IDs and timing, not every inspection field.
    # Bind snapshot bytes at first observation for subsequent drift detection.
    for slot, worker in outcome["workers"].items():
        worker["observed_inspection_sha256"] = {
            kind: digest(read(f"generation/{slot}/generation.{kind}.json"))
            for kind in ("inspect", "after")
        }


def retain_function_output(read, *, plan_sha256, batch_sha256, image_sha256, lesson_review_sha256=None):
    """Recover one edit as data when both jobs finished but one output cannot join.

    The caller confines reads to an unjoined run and verifies the spent claim.
    No code is executed, no files are written and no replacement is authorized.
    """
    from hermes_cli.factory_comparison import WorkerFormatError
    from hermes_cli.factory_outcome import _evidence, _join_lesson

    # Use the same bytes throughout validation and extraction.
    files = {}

    def snapshot(name):
        if name not in files:
            files[name] = read(name)
        return files[name]

    outcome = verify_outcome(snapshot, plan_sha256=plan_sha256, batch_sha256=batch_sha256)
    plan = document(snapshot("plan"))
    arms = _arms(plan)
    require(plan["budget"] == {"generation": 2})
    require(all(arm.get("output_format") == "function-v1" for arm in arms.values()))
    brief_pin = arms["left"]["brief_sha256"]
    brief = _evidence(snapshot, "generation/brief.json", digest=brief_pin)
    lesson = None
    if lesson_review_sha256 is not None:
        lesson = _join_lesson(brief, arms, lesson_review_sha256)
    else:
        require(all("reference" not in arm and "lesson_review_sha256" not in arm for arm in arms.values()))
        assignments = [dict(slot=slot, paths=[arms[slot]["path"]], instruction=arms[slot]["instruction"])
                       for slot in ("left", "right")]
        # The producer accepts either assignment order and emits a canonical plan.
        original = document(brief)
        require(any(original == dict(task_id=outcome["task_id"], output_format="function-v1", arms=order)
                    for order in (assignments, assignments[::-1])))

    _bind_inspections(snapshot, outcome)
    verify_local_execution(snapshot, outcome, image_sha256)
    edits, rejected = {}, {}
    for slot, arm in arms.items():
        raw = snapshot(f"generation/{slot}/generation.stdout")
        try:
            edits[slot] = _worker_edit(arm, raw, reviewed_lesson=lesson)
        except WorkerFormatError as exc:
            rejected[slot] = exc.reason
    require(len(edits) == len(rejected) == 1)
    (retained, data), = edits.items()
    (failed, reason), = rejected.items()
    workers = outcome["workers"]
    result = dict(
        state="review_required", live_dispatch_authorized=False, retry_authorized=False,
        task_id=outcome["task_id"], plan_sha256=plan_sha256, batch_sha256=batch_sha256,
        brief_sha256=brief_pin, retained_slot=retained, rejected_slot=failed, rejection=reason,
        output_sha256=workers[retained]["output_sha256"], file_sha256=digest(data),
        rejected_output_sha256=workers[failed]["output_sha256"],
    )
    if lesson is not None:
        result.update(lesson_slot=lesson["slot"], lesson_review_sha256=lesson["lesson_review_sha256"])
    return result, data


def _check_worker_jobs(read, checked, outcome):
    observed = document(checked("workers.json"))["jobs"]
    require(observed.keys() == outcome["workers"].keys())
    for slot, worker in outcome["workers"].items():
        inspection, = document(read(f"generation/{slot}/generation.after.json"))
        job = observed[slot]
        require(job["container"] == inspection["Id"] and all(
            job[key] == inspection["State"][key] for key in ("StartedAt", "FinishedAt", "ExitCode")
        ) and all(job[key] == worker[key] for key in ("image", "output_sha256", "seconds")))


def collect(args, root, *, worker_files=None):
    data = {}

    def read(name):
        if name not in data:
            data[name] = _read(Path(name), parent=root)
        return data[name]

    # A first join has no behavioural verdict or newly earned lesson. Never infer this
    # format from a missing or failed correction manifest.
    join_pin = getattr(args, "join_sha256", None)
    require((join_pin is None) != (args.manifest_sha256 is None))
    generation_pin = getattr(args, "generation_plan_sha256", None)
    require(generation_pin is None or join_pin is not None)
    lesson_pin = getattr(args, "lesson_review_sha256", None)
    require(lesson_pin is None or generation_pin is not None)
    if join_pin is not None:
        require(args.action in {"review", "status", "resume"})
    if join_pin is not None or getattr(args, "generated_review_sha256", None) is not None:
        files = {
            "plan.json", "build.started", "build-batch.json", "left.patch", "right.patch",
            "join.started", "joined.patch", "result.json",
        }
        if join_pin is not None and generation_pin is None:
            require(set(os.listdir(root)) == files)
            return verify_join(read, result_sha256=join_pin), lambda: None, read
        # A generation export has a separate join directory. Never open
        # producer-reported paths or look for a later corrected application.
        with _directory(Path("join"), parent=root) as join:
            require(set(os.listdir(join)) == files)
            for name in files:
                data["join/" + name] = _read(Path(name), parent=join)
    if join_pin is not None:
        outcome = verify_join(read, result_sha256=join_pin, generation_plan_sha256=generation_pin,
                              lesson_review_sha256=lesson_pin)
        _bind_inspections(read, outcome["generation"])
        return outcome, lambda: None, read

    checked = checked_inputs(read, args.manifest_sha256)
    batch = document(checked("joined.json"))["generation_batch_sha256"]
    outcome = verify_outcome(read, plan_sha256=digest(checked("plan")), batch_sha256=batch)
    _check_worker_jobs(read, checked, outcome)
    _bind_inspections(read, outcome)

    def compare():
        return compare_correction(read, checked, outcome, worker_files=worker_files)

    return outcome, compare, read


def _generated_review(args, read, state, pin, result, worker_files):
    """Connect a correction to an existing first review using one input snapshot."""
    from argparse import Namespace

    outcome = result["outcome"]
    raw = _read(Path(digest(read("join/plan.json")) + ".json"), parent=state)
    require(digest(raw) == pin)
    first = document(raw)
    require(_encode(first) == raw and first["phase"] == first["state"] == "review_required"
            and first["live_dispatch_authorized"] is False and first["comparison"] is None)
    # The producer's stdout and its on-disk result differ in whitespace.
    # Compare all fields (including checkpoint, tree, assignments and suites).
    require(_encode(document(read("join/result.json"))) == _encode(document(read("joined.json"))))
    joined = verify_join(read, result_sha256=first["join_sha256"],
                         generation_plan_sha256=outcome["plan_sha256"])
    _bind_inspections(read, joined["generation"])
    require(_encode(joined) == _encode(first["outcome"])
            and _encode(joined["generation"]) == _encode(outcome))
    comparison = result["comparison"]
    require(joined["patch_sha256"] == comparison["original_patch_sha256"])
    changed = comparison["changed_slot"]
    for slot, worker in joined["workers"].items():
        files = worker_files[slot]
        require(worker["content_sha256"] == files["initial_sha256"]
                and files["retained"] is (slot != changed))
    # Check the original reservation in the same snapshot as its join. The
    # correction does not inherit the workers' claim or acquire a new one.
    original = Namespace(**dict(vars(args), action="status", join_sha256=first["join_sha256"],
                                generation_plan_sha256=outcome["plan_sha256"]))
    provenance = _build_lineage(original, read, joined, admission=None, previous=first)
    recorded = {"build_lineage": first["build_lineage"]} if "build_lineage" in first else {}
    require(_encode(provenance) == _encode(recorded))
    retained, = worker_files.keys() - {changed}
    return dict(receipt_sha256=pin, join_sha256=first["join_sha256"],
                changed_slot=changed, retained_slot=retained, **provenance)


def _join_inputs_sha256(units, expected_tree, context_sha256, local_image_sha256, *, intake_pin=None):
    inputs = dict(
        units=units, expected_tree=expected_tree, context_sha256=context_sha256,
        local_image_sha256=local_image_sha256,
    )
    if intake_pin is not None:
        require(_matches(_SHA256, intake_pin) and local_image_sha256 is not None)
        inputs["intake_receipt_sha256"] = intake_pin
    return digest(_encode(inputs))


def _build_lineage(args, read, outcome, admission, previous=None):
    """Match independently pinned historical inputs, without granting authority.

    The join's plan.json describes patch assembly. The claim pins a different
    plan containing the original worker assignments. Neither proves who executed
    those assignments or that the recorded quota is available now.
    """
    options = ("build_claim", "build_claim_sha256", "worker_plan")
    supplied = [getattr(args, name, None) is not None for name in options]
    if admission is not None:
        # Only the foreground join can attach a claim to a new review.
        require(not any(supplied) and args.action == "review" and args.join_sha256)
        claim_path, claim_pin, raw = admission
    elif any(supplied):
        require(all(supplied) and args.action == "status" and getattr(args, "join_sha256", None))
        claim_path, claim_pin = args.build_claim, args.build_claim_sha256
        raw = _read(args.worker_plan, 512 * 1024)
    else:
        return {}
    # Use the same cached bytes that passed verify_join, including the
    # assembly plan bound to the result through its checkpoint.
    generation_pin = getattr(args, "generation_plan_sha256", None)
    prefix = "join/" if generation_pin is not None else ""
    joined = document(read(prefix + "result.json"))
    worker_pin = digest(raw)
    require(generation_pin is None or worker_pin == generation_pin)
    plan = document(raw)
    arms = _arms(plan)
    # Use the producer's two fixed budgets with strict JSON number types.
    require(_encode(plan["budget"]) in (b'{"generation":2}\n', b'{"generation":2,"output_repair":1}\n'))
    for slot, arm in arms.items():
        require(all(arm[key] == joined[key] for key in ("brief_sha256", "preview_sha256", "task_id", "base")))
        require([arm["path"]] == joined["assignments"][slot])

    def read_claim(directory, name, pin, phase, decision):
        data = _read(Path(name), 65536, parent=directory)
        require(digest(data) == pin)
        row = document(data)
        require(data == _encode(row) and row["state"] == "review_required"
                and row["live_dispatch_authorized"] is False and row["phase"] == phase)
        require(row["brief_sha256"] == joined["brief_sha256"] and row["plan_sha256"] == worker_pin)
        require(isinstance(row["reservation"], list))
        device, inode = row["reservation"]
        require(type(device) is int and device >= 0 and type(inode) is int and inode > 0)
        # Historical status accepts copied evidence. A bundle order change
        # must protect the original reservation, never a relocated claim.
        if (admission is not None or getattr(args, "reviewed_comparison_sha256", None) is not None
                or getattr(args, "review_lesson", None) is not None
                or getattr(args, "source_advice", None) is not None):
            info = os.fstat(directory)
            require((device, inode) == (info.st_dev, info.st_ino))
        budget = row["budget"]
        require(budget["live_dispatch_authorized"] is False and budget["decision"] == decision)
        require(_matches(_SHA256, budget["receipt_sha256"]))
        require(datetime.fromisoformat(row["assessed_at"]).tzinfo is not None)
        return row

    name = claim_path.name
    require(name in ("capacity.json", "resume.json"))
    resumed = name == "resume.json"
    held = None
    with _directory(claim_path.parent) as fd:
        claim = read_claim(fd, name, claim_pin, "claimed", "recovered" if resumed else "ready")
        require(("resumed_from" in claim) == resumed)
        if resumed:
            held = read_claim(fd, "capacity.json", claim["resumed_from"], "waiting_for_capacity", "hold")
            require("resumed_from" not in held and held["reservation"] == claim["reservation"])
            require(held["budget"]["receipt_sha256"] != claim["budget"]["receipt_sha256"])
            require(datetime.fromisoformat(held["assessed_at"]) < datetime.fromisoformat(claim["assessed_at"]))
    if "policy" in claim["budget"] or (held and "policy" in held["budget"]):
        from hermes_cli.factory_pro100 import check_record

        check_record(claim, held)
        require(generation_pin is not None)
        for worker in outcome["generation"]["workers"].values():
            require(worker["image"] == "sha256:" + claim["budget"]["local_image_sha256"])
    lineage = dict(claim_sha256=claim_pin, worker_plan_sha256=worker_pin,
                   brief_sha256=joined["brief_sha256"], resumed_from=claim.get("resumed_from"))
    if not resumed:
        ready_pin = claim.get("intake_receipt_sha256")
        if admission is not None:
            require(ready_pin == getattr(args, "intake_receipt_sha256", None))
        if "intake_receipt_sha256" in claim:
            require(generation_pin is not None and _matches(_SHA256, ready_pin))
            lineage["intake_receipt_sha256"] = ready_pin
    # Earlier claims bind only the worker plan. A transferred join must
    # match both halves of its stronger binding or fail without a verdict.
    key = "join_inputs_sha256"
    if key in claim["budget"] or (held is not None and key in held["budget"]):
        if held is None:
            raise ValueError("expected an original join hold")
        assembly = document(read(prefix + "plan.json"))
        image = None
        if generation_pin is not None:
            workers = outcome["generation"]["workers"]
            require(workers["left"]["image"] == workers["right"]["image"])
            image = workers["left"]["image"].removeprefix("sha256:")
        # A previously recorded intake pin is evidence only if both independently
        # pinned reservation records bind it. It never supplies a new approval.
        intake_pin = (getattr(args, "intake_receipt_sha256", None) if admission is not None else
                      (previous or {}).get("build_lineage", {}).get("intake_receipt_sha256"))
        expected = _join_inputs_sha256(assembly["units"], assembly["expected_tree"],
                                       assembly["context_sha256"], image, intake_pin=intake_pin)
        if intake_pin is not None:
            lineage["intake_receipt_sha256"] = intake_pin
        require(held["budget"].get(key) == claim["budget"].get(key) == expected)
        lineage[key] = expected
    return {"build_lineage": lineage}


def _quota(args, now, previous_pin=None):
    if args.quota is None and args.quota_sha256 is None and previous_pin is None:
        return None
    require(args.quota and args.quota_sha256)
    result = assess_budget(
        _read(args.quota, 65536), expected_sha256=args.quota_sha256, now=now,
        previous=_read(args.previous_quota, 65536) if previous_pin else None,
        previous_sha256=previous_pin,
    )
    if previous_pin is not None:
        if result["decision"] != "recovered":
            raise ValueError("fresh paired recovery required")
    elif result["decision"] == "hold" and result["reason"] not in {
        "quota_exhausted", "quota_reserve", "explicit_limit"
    }:
        raise ValueError("invalid or stale budget input")
    return dict(result, receipt_sha256=args.quota_sha256)


def _encode(obj):
    return (json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def _transition(args, now, outcome, compare, old, *, paired=False):
    action = args.action
    joined = getattr(args, "join_sha256", None) is not None
    identity = {"join_sha256": args.join_sha256} if joined else {"manifest_sha256": args.manifest_sha256}
    if action == "review" and old is None:
        budget = _quota(args, now)
        held = budget is not None and budget["decision"] == "hold"
        return dict(**identity, outcome=outcome, budget=budget,
                    phase="waiting_for_capacity" if held else "review_required",
                    comparison=None if held else compare(), live_dispatch_authorized=False,
                    state="review_required")
    require(old is not None and identity.items() <= old.items()
            and old["outcome"] == outcome and old["state"] == "review_required"
            and old["live_dispatch_authorized"] is False)
    if joined and not paired:
        require(old["phase"] in {"waiting_for_capacity", "review_required"})
    if old["phase"] == "waiting_for_capacity":
        require(old["comparison"] is None and old["budget"]["decision"] == "hold")
    else:
        require(old["phase"] in {"review_required", "prioritized", "rolled_back"}
                and old["comparison"] == compare())
    if action == "review":
        # An unpinned duplicate may only reproduce the exact original snapshot.
        initial = _transition(args, now, outcome, lambda: old["comparison"], None)
        require(_encode(initial) == _encode(old))
        return old
    if action in {"status", "preview", "follow-up"}:
        return old
    if action == "resume":
        require(old["phase"] == "waiting_for_capacity" and args.previous_quota)
        recovery = _quota(args, now, old["budget"]["receipt_sha256"])
        return dict(old, phase="review_required", recovery=recovery, comparison=compare(),
                    resumed_from=args.expect_sha256)
    # A user can change only their own review order. No executable patch, test
    # omission, change to a source review, or approval can result.
    if action == "prioritize":
        require(old["phase"] == "review_required" and old["comparison"]["lesson"]["eligible"])
        return dict(old, phase="prioritized", prioritized_from=args.expect_sha256)
    require(action == "rollback" and old["phase"] == "prioritized")
    return dict(old, phase="rolled_back", restored_from=args.expect_sha256)


def _save(directory, name, prior, encoded, *, can_create=None, exact_mode=False):
    """Publish a private file. A lapsed creation window leaves no claim."""
    temporary = ".review-" + secrets.token_hex(16)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            if exact_mode:
                # A restrictive umask must not strand a non-replayable file.
                os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if prior is None:
            if can_create is not None and not can_create():
                return False
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            require(_read(name, parent=directory) == prior)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
    os.fsync(directory)
    return True


def _stage_once(state, name, data, *, existing=False):
    try:
        info = os.stat(name, dir_fd=state, follow_symlinks=False)
    except FileNotFoundError:
        require(not existing)
        _save(state, name, None, data, exact_mode=True)
        info = os.stat(name, dir_fd=state, follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1 and info.st_uid == os.fstat(state).st_uid)
    require(_read(name, parent=state) == data)


def _stage_preview(state, checked, comparison, page_pin, *, existing=False):
    """Stage the operator-pinned render without executing or publishing it."""
    require(comparison["corrected_passed"] is True and comparison["regressions"] == [])
    return _save_capture(state, checked, page_pin, "browser", existing=existing)


def _save_capture(state, checked, page_pin, browser, *, existing=False):
    require(checked("render.exit") == checked(browser + ".exit") == b"0\n")
    page = checked("index.html")
    require(page.strip() and digest(page) == page_pin)
    # The approved browser export records the response body digest. A join's
    # preview_sha256 describes a source preview, not the rendered page.
    captures = [line for line in checked(browser + ".log").splitlines() if b"Exact response SHA-256" in line]
    require(captures == [b"Synthetic owner received 200. Exact response SHA-256 " + page_pin.encode("ascii")])
    brief = document(checked("joined.json"))["brief_sha256"]
    require(_matches(_SHA256, brief))
    name = Path(brief + ".html")
    _stage_once(state, name, page, existing=existing)
    return dict(filename=name.name, brief_sha256=brief, sha256=page_pin, published=False)


def _first_pass_preview(state, evidence, bundle, outcome, read, page_pin, *, existing=False):
    """Check the original passing export. Never substitute a corrected result."""
    from hermes_cli.factory_comparison import _entries, _transcript

    directory, pin = evidence
    with _directory(Path(directory)) as root:
        manifest = _read(Path("verified-inputs.sha256"), parent=root)
        require(digest(manifest) == pin)
        entries = _entries(manifest)
        # This export predates the plan entry. Its single joined result identifies
        # the label prefix. Never open a pathname supplied by the manifest.
        labels = [k for k in entries if k == "joined.json" or k.endswith("/joined.json")]
        require(len(labels) == 1)
        prefix = labels[0].removesuffix("joined.json")
        require(prefix + "initial-review.json" not in entries)

        def checked(name):
            data = _read(Path(name), parent=root)
            require(digest(data) == entries[prefix + name])
            return data

        require(_encode(document(checked("joined.json"))) == _encode(document(read("join/result.json"))))
        patch = checked("join/joined.patch")
        require(patch == read("join/joined.patch"))
        review = document(checked("source-review.json"))
        require(review["verdict"] == "advisory_static_source_pass" and review.get("issues", []) == []
                and review["approval_authority"] is False and review["live_dispatch_authorized"] is False
                and review["patch_sha256"] == digest(patch) and review["app_sha256"] == bundle["files"])
        renderer = review["renderer"]
        require(entries[renderer["path"]] == renderer["sha256"])
        _check_worker_jobs(read, checked, outcome["generation"])
        app = prefix + "app/"
        require({k[len(app):]: v for k, v in entries.items() if k.startswith(app)} == bundle["files"])
        for name in bundle["files"]:
            checked("app/" + name)
        log = checked("tests.log")
        cases, _, failures = _transcript(log, checked("tests.exit"), outcome["selected_tests"])
        require(not failures and log.decode("utf-8").splitlines()[len(cases):-4] in ([], [""]))
        return _save_capture(state, checked, page_pin, "browser2", existing=existing)


def _check_alternate_response(response, identity, candidate):
    """Check observed transport evidence. This does not authorize a request."""
    model = identity["alternate"]
    usage = response["usage"]
    costs = usage["cost_details"]
    require({"upstream_inference_cost", "upstream_inference_prompt_cost",
             "upstream_inference_completions_cost"} <= costs.keys()
            and all(type(v) in (int, float) and v == 0 for v in (usage["cost"], *costs.values()))
            and usage["is_byok"] is False
            and all(type(usage[k]) is int and usage[k] >= 0 for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
            and usage["prompt_tokens"] + usage["completion_tokens"] == usage["total_tokens"])
    choice, = response["choices"]
    message = choice["message"]
    require(response["status"] == 200 and response["transport_validated"] is True
            and response["resolved_model"] == model and response["provider"] == identity["upstream"]
            and response["failure"] is None and response["generated_code_executed"] is False
            and response["state"] == "review_required" and response["live_dispatch_authorized"] is False
            and isinstance(response["response_id"], str) and response["response_id"].strip()
            and choice["finish_reason"] == "stop" and message["role"] == "assistant"
            and not any(message.get(k) for k in ("tool_calls", "function_call", "refusal"))
            and message["content"].strip() and message["content"].encode() == candidate
            and response["candidate_sha256"] == digest(candidate))


def _qualification(args, arm, suite_pins, name):
    """Bind a trusted prior review to one exact prompt. No transport or retry authority."""
    from hermes_cli.factory_outcome import _plan_prompt

    root = args.qualification_root.absolute()
    pin = args.qualification_review_sha256
    raw = _read(root / "review.json", 65536, private=True)
    require(digest(raw) == pin)
    review = document(raw)
    binding = review["binding"]
    identity = binding["identity"]
    pins = binding["transport_sha256"]
    require(review["independent"] is True and review["passed"] is True
            and isinstance(review["reviewer"], str) and review["reviewer"].strip()
            and review["suite_sha256"] in suite_pins
            and binding.keys() == {"identity", "phase", "transport_sha256"}
            and binding["phase"] == "qualification")
    prompt = _plan_prompt(arm)
    require(identity["task_id"] == arm["task_id"] and identity["slot"] == arm["slot"]
            and identity["prompt_sha256"] == digest(prompt)
            and all(isinstance(identity[k], str) and identity[k].isprintable() and identity[k].strip()
                    for k in ("primary", "primary_provider", "alternate", "provider", "route", "upstream"))
            and identity["primary"] == args.primary_model and identity["primary_provider"] == args.primary_provider
            and args.primary_provider.strip().casefold() not in {
                identity[k].strip().casefold() for k in ("provider", "upstream", "route")
            }
            and identity["primary"] != identity["alternate"])
    names = {"candidate.txt", "prompt.txt", "response.json", "attempt.json", "request.started", "preflight.json"}
    require(pins.keys() == names)
    evidence = {key: _read(root / key, private=True) for key in names}
    require(all(digest(data) == pins[key] for key, data in evidence.items())
            and evidence["prompt.txt"] == prompt and evidence["request.started"] == b"reserved once\n")
    expected = dict(phase="qualification", identity=identity)
    attempt = document(evidence["attempt.json"])
    response = document(evidence["response.json"])
    preflight = document(evidence["preflight.json"])
    model = identity["alternate"]
    require(preflight["route"] == identity["route"] and preflight["model"]["id"] == model
            and preflight["endpoint_model"] == model and preflight["key"]["authentication_state"] == "authenticated"
            and preflight["key"]["capacity_state"] == "healthy")
    for row in (attempt, response):
        require(_encode(row["binding"]) == _encode(expected) and row["requested_model"] == model
                and row["route"] == identity["route"] and row["provider_allow_fallbacks"] is False
                and row["tools"] == [])
    require(attempt["public_synthetic_only"] is True and attempt["prompt_sha256"] == digest(prompt)
            and type(attempt["attempts"]) is int and attempt["attempts"] == 1
            and type(attempt["retry_allowance"]) is int and attempt["retry_allowance"] == 0)
    _check_alternate_response(response, identity, evidence["candidate.txt"])
    packet = (json.dumps(arm, sort_keys=True) + "\n").encode()
    receipt = _encode(dict(task_id=arm["task_id"], slot=arm["slot"], brief_sha256=arm["brief_sha256"],
                           plan_sha256=args.plan_sha256, worker_input_sha256=digest(packet),
                           prompt_sha256=digest(prompt), qualification_review_sha256=pin,
                           response_sha256=pins["response.json"], suite_sha256=review["suite_sha256"],
                           state="review_required", retry_authorized=False, live_dispatch_authorized=False))
    return name.with_suffix(".qualification.json"), receipt


def _scope_files(args, name, changed, pins, selection, arms):
    """Freeze inputs for stage-tests. Never resolve a filename from the preview."""
    from hermes_cli.offline_factory_review_plan import review_plan

    raw = _read(args.context_file, 65536)
    require(digest(raw) == args.context_sha256)
    context = document(raw)
    require(isinstance(context, dict) and context.keys() == {"dependencies", "coverage", "ownership", "approved"})
    require(context["approved"] == [])
    expected = review_plan(json.dumps(dict(context, changed=sorted(changed))).encode())
    require(_encode(expected) == _encode(selection))
    paths = {item for key in ("dependencies", "coverage") for pair in context[key] for item in pair}
    paths.update(path for path, _ in context["ownership"])
    require(paths == pins.keys() and len(paths) <= 128 and "context.json" not in paths)
    folded = {path.lower() for path in paths}
    require(len(folded) == len(paths) and all(_join_path(path) for path in paths))
    for path in folded:
        require(not any(str(parent) in folded for parent in Path(path).parents))

    supplied = dict(args.scope_file)
    require(len(supplied) == len(args.scope_file) and supplied.keys() == paths - changed)
    baseline = {arm["path"]: arm["source"].encode() for arm in arms.values()}
    result, exports = {}, []
    for index, path in enumerate(sorted(supplied)):
        data = _read(Path(supplied[path]), 65536)
        require(digest(data) == pins[path])
        filename = name.with_suffix(f".input-{index}.bin")
        result[path] = dict(filename=filename.name, sha256=pins[path])
        baseline[path] = data
        exports.append((filename, data))
    # The final archive is checked again after the workers change the sources.
    require(len(_test_tar(baseline)) <= 1 << 20)
    return result, exports


def _intake_scope(args, data, name):
    """Bind the two existing check-context exports without executing repository code."""
    from hermes_cli.factory_outcome import _GIT_ID, _join_tests, _plan_prompt

    inputs = (args.worker_plan, args.source_preview, args.plan_sha256, args.base, args.context_sha256)
    alternate = (args.qualification_root, args.qualification_review_sha256, args.qualification_slot,
                 args.primary_provider, args.primary_model)
    qualify = any(item is not None for item in alternate)
    require(not qualify or (all(alternate) and all(inputs)))
    snapshot = args.context_file is not None or args.scope_file is not None
    require(not snapshot or (args.context_file and args.scope_file and all(inputs)))
    if all(item is None for item in inputs):
        return {}, ()
    require(all(inputs) and _matches(_GIT_ID, args.base) and _matches(_SHA256, args.context_sha256))
    plan_raw = _read(args.worker_plan.absolute(), 512 * 1024, private=True)
    require(digest(plan_raw) == args.plan_sha256)
    plan = document(plan_raw)
    arms = _arms(plan)
    require(plan.keys() == {"arms", "budget", "workers", "state", "live_dispatch_authorized"}
            and plan["budget"] == {"generation": 2} and type(plan["budget"]["generation"]) is int)
    raw = _read(args.source_preview.absolute(), private=True)
    preview = document(raw)
    brief = document(data)
    assignments = {item["slot"]: item["paths"] for item in brief["arms"]}
    changed = {paths[0] for paths in assignments.values()}
    binding = dict(task_id=brief["task_id"], brief_sha256=digest(data), base=args.base,
                   preview_sha256=digest(raw))
    for item in brief["arms"]:
        arm = arms[item["slot"]]
        source = arm["source"]
        require(arm == dict(binding, slot=item["slot"], path=item["paths"][0],
                            instruction=item["instruction"], output_format="function-v1",
                            source=source, source_sha256=arm["source_sha256"],
                            state="review_required", live_dispatch_authorized=False)
                and "\r" not in source and (not source or source.endswith("\n"))
                and len(_plan_prompt(arm)) <= 1536)
    scope = dict(binding, assignments=assignments, context_path="context.json", context_sha256=args.context_sha256)
    selection = preview["review_plan"]
    tests = _join_tests(selection, changed)
    pins, _ = _context_map(raw, scope, selection, plan)
    require(preview.keys() == (scope.keys() - {"preview_sha256"}) | {
        "review_plan", "file_sha256", "context_files_sha256", "changed", "state",
        "tests_executed", "candidate_executed", "live_dispatch_authorized",
    } and preview["changed"] == sorted(changed) and preview["state"] == "review_required"
            and all(preview[key] is False for key in ("live_dispatch_authorized", "tests_executed", "candidate_executed"))
            and all(_matches(_SHA256, pins[path]) for path in selection["affected"] + tests))
    # Stage the plan last. A partial write can only resume with identical inputs.
    impact_name = name.with_suffix(".impact.json")
    plan_name = name.with_suffix(".plan.json")
    extras, files = {}, [(impact_name, raw)]
    if snapshot:
        extras["scope_files"], inputs_for_tests = _scope_files(args, name, changed, pins, selection, arms)
        files.extend(inputs_for_tests)
    if qualify:
        filename, receipt = _qualification(args, arms[args.qualification_slot], {pins[t] for t in tests}, name)
        extras.update(qualification_filename=filename.name, qualification_sha256=digest(receipt))
        plan_name = name.with_suffix(f".qualified-{digest(receipt)}.plan.json")
        files.append((filename, receipt))
    files.append((plan_name, plan_raw))
    return (dict(**extras, plan_sha256=digest(plan_raw), preview_sha256=digest(raw), base=args.base,
                 context_sha256=args.context_sha256, plan_filename=plan_name.name,
                 preview_filename=impact_name.name, selected_tests=tests,
                 pending_reviewers=selection["review"]["pending"]),
            tuple(files))


def _intake_pin(receipt):
    """Hash the same bytes the prepare-intake operator captured on stdout."""
    return digest((json.dumps(receipt, sort_keys=True, allow_nan=False) + "\n").encode())


def _check_failed_reservation(claim, held, context_pin, intake_pin):
    """Require the same named Pro reservation as the foreground join."""
    from hermes_cli.factory_pro100 import check_record

    if held is not None:
        check_record(held)
    check_record(claim, held)
    budget = claim["budget"]
    if "policy" not in budget:
        # Older review-only records have no local account or image binding.
        return
    require(_matches(_SHA256, intake_pin))
    if held is None:
        require(budget["decision"] == "ready" and claim.get("intake_receipt_sha256") == intake_pin)
    else:
        expected = _join_inputs_sha256(None, None, context_pin, budget["local_image_sha256"],
                                       intake_pin=intake_pin)
        require(budget["decision"] == "recovered"
                and held["budget"]["join_inputs_sha256"] == budget["join_inputs_sha256"] == expected)


def _match_failed_assignment(args, qualification, *, intake_pin=None):
    """Match sealed evidence after the operator has verified the original attempt.

    The caller must retain the qualification pin before generation and obtain the
    checkpoint pin independently. Matching is not proof of chronology or authority.
    """
    import fcntl

    from hermes_cli.factory_outcome import _GIT_ID

    root = args.failed_builds.absolute()
    brief = qualification["brief_sha256"]
    failed = qualification["slot"]
    sibling = "right" if failed == "left" else "left"
    marker = Path(brief + ".retained.json")
    with _directory(root) as builds, _directory(Path(brief), parent=builds) as slot:
        fcntl.flock(slot, fcntl.LOCK_SH | fcntl.LOCK_NB)
        require(brief + ".result.json" not in os.listdir(builds) and "review" not in os.listdir(slot))
        with _directory(Path("generated"), parent=slot) as generated:
            require("join" not in os.listdir(generated))
        raw = _read(marker, 4096, parent=builds, private=True)
        require(digest(raw) == args.checkpoint_sha256)
        record = document(raw)
        require(raw == (json.dumps(record, sort_keys=True, allow_nan=False) + "\n").encode()
                and record["state"] == "review_required" and record["retry_authorized"] is False
                and record["live_dispatch_authorized"] is False and record["claim_sha256"] == args.claim_sha256
                and record["plan_sha256"] == qualification["plan_sha256"] and record["brief_sha256"] == brief
                and _matches(_GIT_ID, record["main"]) and _matches(_SHA256, record["output_sha256"])
                and record["retained_slot"] == sibling and _matches(_SHA256, record["attempt_sha256"])
                and ("failed_slot" in record) != ("rejected_slot" in record)
                and record.get("failed_slot", record.get("rejected_slot")) == failed)
        fields = {"main", "claim_sha256", "state", "live_dispatch_authorized", "retry_authorized",
                  "retained_slot", "brief_sha256", "plan_sha256", "batch_sha256", "output_sha256",
                  "file_sha256", "attempt_sha256"}
        if "rejected_slot" in record:
            require(record.keys() == fields | {"rejected_slot", "rejected_output_sha256", "rejection"}
                    and _matches(_SHA256, record["rejected_output_sha256"]) and record["rejection"])
        else:
            require(record.keys() == fields | {"failed_slot"})

        def check(filename, pin):
            data = _read(Path(filename), parent=slot, private=True)
            require(data and digest(data) == pin)

        from hermes_cli.private_preview import _capacity_record

        def claim_record(name, phase, previous=None):
            data = _read(Path(name), 65536, parent=slot, private=True)
            row = document(data)
            expected = _capacity_record(slot, brief, args.plan_sha256, row["budget"],
                                        datetime.fromisoformat(row["assessed_at"]),
                                        intake_pin=row.get("intake_receipt_sha256"))
            if "intake_receipt_sha256" in row:
                require(row["intake_receipt_sha256"] == intake_pin)
            if previous is not None:
                expected["resumed_from"] = previous
            require(expected["phase"] == phase and data == _encode(expected))
            return digest(data), row

        resumed = "resume.json" in os.listdir(slot)
        claim, row = claim_record("capacity.json", "waiting_for_capacity" if resumed else "claimed")
        held = row if resumed else None
        if resumed:
            claim, row = claim_record("resume.json", "claimed", claim)
        require(claim == args.claim_sha256)
        _check_failed_reservation(row, held, args.context_sha256, intake_pin)
        # Rehash the same fixed input set as the foreground checkpoint writer.
        # Never trust a caller-supplied list of files or execute retained source.
        names = ["plan", "generation/plan.json", "generation/brief.json",
                 "generation/generation.started", "generation/generation-batch.json"]
        names.extend(f"generation/{side}/{leaf}" for side in (failed, sibling)
                     for leaf in ("generation.stdout", "result.json", "prompt.txt",
                                  "generation.inspect.json", "generation.after.json"))
        inputs = {key: digest(_read(Path("generated") / key, parent=slot, private=True)) for key in names}
        require(digest(_encode(inputs)) == record["attempt_sha256"]
                and inputs["plan"] == inputs["generation/plan.json"] == args.plan_sha256
                and inputs["generation/brief.json"] == brief
                and inputs["generation/generation.started"] == digest(b"reserved once\n")
                and inputs["generation/generation-batch.json"] == record["batch_sha256"]
                and inputs[f"generation/{sibling}/generation.stdout"] == record["output_sha256"]
                and inputs[f"generation/{failed}/prompt.txt"] == qualification["prompt_sha256"])
        if "rejected_slot" in record:
            require(inputs[f"generation/{failed}/generation.stdout"] == record["rejected_output_sha256"])
        check("retained-worker.py.txt", record["file_sha256"])
        binding = dict(state="review_required", live_dispatch_authorized=False, retry_authorized=False,
                       task_id=qualification["task_id"], failed_slot=failed, retained_slot=sibling,
                       retained_file_sha256=record["file_sha256"], checkpoint_sha256=args.checkpoint_sha256,
                       claim_sha256=args.claim_sha256, attempt_sha256=record["attempt_sha256"],
                       plan_sha256=args.plan_sha256, brief_sha256=brief, batch_sha256=record["batch_sha256"],
                       worker_input_sha256=qualification["worker_input_sha256"])
        with _directory(Path("failed-worker-input"), parent=slot) as packet:
            require(set(os.listdir(packet)) == {"binding.json", "worker-input.json"}
                    and _read(Path("binding.json"), 4096, parent=packet, private=True) == _encode(binding)
                    and digest(_read(Path("worker-input.json"), parent=packet, private=True))
                    == qualification["worker_input_sha256"])
        require(_read(marker, 4096, parent=builds, private=True) == raw
                and os.path.samestat(os.fstat(slot), os.stat(brief, dir_fd=builds, follow_symlinks=False)))
    return dict(binding, qualification_sha256=args.qualification_sha256,
                failure_kind="source_rejection" if "rejected_slot" in record else "execution_error")


def _prepare_intake(args, *, existing=False):
    """Turn independently pinned operator instructions into an inert worker brief."""
    import fcntl
    from hermes_cli.factory_feedback import is_preview_feedback

    intake = args.intake.absolute()
    state = args.state_dir.absolute()
    instructions = args.instructions.absolute()
    require(not state.is_relative_to(intake.parent) and not intake.is_relative_to(state)
            and not instructions.is_relative_to(state) and not instructions.is_relative_to(intake.parent))
    raw = _read(intake, 1024, private=True)
    require(digest(raw) == args.expect_sha256)
    row = document(raw)
    identity = row["intake_sha256"]
    task = row["task_id"]
    require(_matches(_SHA256, identity) and intake.parent.name == identity and intake.name == identity + ".json")
    require(row.keys() == {"intake_sha256", "task_id", "goal", "message_id", "received_at",
                           "state", "live_dispatch_authorized"}
            and row["state"] == "review_required" and row["live_dispatch_authorized"] is False
            and type(row["message_id"]) is int and row["message_id"] > 0
            and type(row["received_at"]) is float and row["received_at"] > 0
            and _matches(r"[a-z][a-z0-9-]{0,31}", task) and _matches(r"[A-Za-z].*", row["goal"])
            and is_preview_feedback(f"/factory_preview feedback New({task}) {row['goal']}")
            and raw == (json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode())

    spec_raw = _read(instructions, 16384, private=True)
    require(digest(spec_raw) == args.instructions_sha256)
    spec = document(spec_raw)
    require(spec.keys() == {"intake_sha256", "left", "right"} and spec["intake_sha256"] == digest(raw))
    arms = []
    for slot in ("left", "right"):
        item = spec[slot]
        path, text = item["path"], item["instruction"]
        require(item.keys() == {"path", "instruction"} and _join_path(path) and path.endswith(".py")
                and isinstance(text, str) and text.strip() and text.isprintable() and len(text.encode()) <= 2048)
        arms.append(dict(slot=slot, paths=[path], instruction=text))
    a, b = (Path(arm["paths"][0].lower()) for arm in arms)
    require(not a.is_relative_to(b) and not b.is_relative_to(a))

    # Keep the exact existing planner schema. The receipt, never the chat
    # text, identifies the immutable handoff in the operator's review state.
    data = _encode(dict(task_id=task, arms=arms, output_format="function-v1"))
    name = Path("intake-" + digest(raw) + ".json")
    scope, exports = _intake_scope(args, data, name)
    pins = (args.checkpoint_sha256, args.claim_sha256, args.qualification_sha256)
    matching = args.failed_builds is not None or any(pin is not None for pin in pins)
    if existing:
        require(not matching and scope.get("scope_files"))
    if matching:
        require(args.failed_builds is not None and all(_matches(_SHA256, pin) for pin in pins)
                and scope.get("qualification_sha256") == args.qualification_sha256)
    with _directory(state) as fd:
        info = os.fstat(fd)
        require(info.st_uid == getattr(os, "geteuid")() and stat.S_IMODE(info.st_mode) == 0o700)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(_read(intake, 1024, private=True) == raw and _read(instructions, 16384, private=True) == spec_raw)
        if exports:
            # Plan publication freezes the choice, including no alternate.
            entries = set(os.listdir(fd))
            attachment = name.with_suffix(".qualification.json").name
            qualified = {entry for entry in entries if entry.startswith(name.stem + ".qualified-")}
            if "qualification_sha256" in scope:
                require(name.with_suffix(".plan.json").name not in entries)
                if qualified:
                    require(qualified == {scope["plan_filename"]} and attachment in entries)
            else:
                require(not qualified and attachment not in entries)
        _stage_once(fd, name, data, existing=matching or existing)
        for filename, content in exports:
            _stage_once(fd, filename, content, existing=matching or existing)
        result = dict(**scope, task_id=task, filename=name.name, sha256=digest(data), intake_sha256=digest(raw),
                      instructions_sha256=digest(spec_raw), state="review_required", live_dispatch_authorized=False)
        if matching:
            receipt = _read(Path(scope["qualification_filename"]), parent=fd, private=True)
            require(digest(receipt) == args.qualification_sha256)
            result["recovery"] = _match_failed_assignment(args, document(receipt), intake_pin=_intake_pin(result))
    return result


def _follow_up(state, plan, brief, feedback, instructions):
    """Prepare a private brief for review. No chat content becomes an instruction."""
    from hermes_cli.factory_feedback import is_preview_feedback

    require(feedback.name == brief + ".json")
    raw = _read(feedback, 1024, private=True)
    draft = document(raw)
    require(isinstance(draft, dict) and draft.keys() == {
        "brief_sha256", "request", "state", "live_dispatch_authorized",
    })
    require(raw == (json.dumps(draft, sort_keys=True) + "\n").encode()
            and draft["brief_sha256"] == brief and draft["state"] == "review_required"
            and draft["live_dispatch_authorized"] is False and isinstance(draft["request"], str)
            and is_preview_feedback("/factory_preview feedback " + draft["request"]))

    # Only the operator supplies the new instructions. No inherited references,
    # repairs, destinations, execution permissions or candidate approval.
    spec = document(_read(instructions, 16384, private=True))
    pin = digest(raw)
    require(isinstance(spec, dict) and spec.keys() == {"feedback_sha256", "left", "right"}
            and spec["feedback_sha256"] == pin)
    source = _arms(document(plan))
    arms = []
    for slot in ("left", "right"):
        arm, text = source[slot], spec[slot]
        require(arm["brief_sha256"] == brief and arm.get("output_format") == "function-v1"
                and isinstance(text, str) and text.strip() and text.isprintable() and len(text.encode()) <= 2048)
        arms.append(dict(slot=slot, paths=[arm["path"]], instruction=text))
    data = _encode(dict(task_id="follow-up-" + pin, arms=arms, output_format="function-v1"))
    name = Path("follow-up-" + brief + ".json")
    _stage_once(state, name, data)
    return dict(filename=name.name, sha256=digest(data), feedback_sha256=pin,
                state="review_required", live_dispatch_authorized=False)


def _match_inputs(read, outcome, observation, bundle_context=None):
    """Compare the actual pinned inputs, excluding only per-run identity and one reviewed lesson."""
    plan = document(read("plan"))
    brief = read("generation/brief.json")
    require(plan["budget"] == {"generation": 2})
    lesson = outcome.get("lesson")
    if lesson is None:
        # Unguided status normally needs no brief export. For a control, require
        # the original instructions with no extra guidance, repair or reference.
        assignments = [dict(slot=a["slot"], paths=[a["path"]], instruction=a["instruction"]) for a in plan["arms"]]
        require(document(brief) == dict(task_id=outcome["task_id"], arms=assignments, output_format="function-v1"))
    assembly = document(read("join/plan.json"))
    selection = document(read("join/result.json"))["review_plan"]
    if "context_files_sha256" not in assembly:
        # Earlier joins pinned the complete file map through the source preview.
        # A full bundle verified the operator's source preview including every
        # test and helper. Do not reopen it or guess its location.
        if bundle_context is None:
            files, bundle_context = _context_map(read("preview"), assembly, selection, plan)
            for row in observation.get("tests", [observation]):
                require(files[row["path"]] == row["test_sha256"])
        assembly["context_files_sha256"] = bundle_context
    containers, runtime = set(), []
    for arm in plan["arms"]:
        require(arm.pop("brief_sha256") == digest(brief))
        arm.pop("preview_sha256")
        slot = arm["slot"]
        if lesson and slot == lesson["slot"]:
            # _join_lesson has already checked the exact four fields and their source.
            for field in ("reference", "reference_sha256", "lesson_review_sha256", "lesson_proposal_sha256"):
                arm.pop(field)
        for phase in ("inspect", "after"):
            inspection, = document(read(f"generation/{slot}/generation.{phase}.json"))
            containers.add(inspection["Id"])
            config = inspection["Config"]
            # verify_local_execution already bound Cmd to the exact prompt.
            # Only the daemon-assigned hostname varies with container identity.
            require(config.pop("Hostname") == inspection["Id"][:12])
            config.pop("Cmd")
            runtime.append((config, inspection["HostConfig"]))
    for field in ("run", "root", "generation_batch_sha256", "brief_sha256", "preview_sha256"):
        assembly.pop(field)
    return digest(_encode([plan, assembly, selection, runtime])), containers


def _repair_observation(draft, read, status, manifest_pin):
    """Project a proposed lesson from the verified correction, never an approval."""
    from hermes_cli.factory_outcome import _record_pin

    path, pin = draft
    raw = _read(Path(path), limit=4096, private=True)
    require(digest(raw) == pin)
    item = document(raw)
    require(isinstance(item, dict) and item.keys() == {"author", "task_id", "lesson_id", "focus_tags", "text"})
    author = item.pop("author")
    text = item["text"]
    for value, limit in ((author, 100), (text, 1000)):
        require(isinstance(value, str) and value.isprintable() and value == value.strip() and 0 < len(value) <= limit)
    tags = item["focus_tags"]
    require(len(text.encode()) <= 1024 and isinstance(tags, list) and 1 <= len(tags) <= 12)
    for label in [item["task_id"], item["lesson_id"], *tags]:
        require(isinstance(label, str) and len(label) <= 80 and _matches(r"[a-z0-9]+(?:-[a-z0-9]+)*", label))
    require(len(set(tags)) == len(tags) and item["task_id"] == status["outcome"]["task_id"])

    # compare_correction checked both test exits, method identities, frozen
    # files and the reviewed source delta. Use only that same cached snapshot.
    delta = status["comparison"]
    require(status["phase"] == "review_required" and delta["failed_methods"]
            and delta["corrected_passed"] and not delta["regressions"])
    before, after = read("initial-tests.log"), read("tests.log")
    _check_failure_sections(before.decode().splitlines(), delta["initial_failure_count"])
    require(after.decode().splitlines()[len(delta["baseline_order"]):-4] in ([], [""]))
    failed, passed = digest(before), digest(after)
    fixed = sorted({method.split(".")[0] + ".py" for method in delta["failed_methods"]})
    joined = document(read("joined.json"))
    tests = {name: digest(read("app/" + name)) for name in joined["review_plan"]["tests"]["selected"]}
    require(set(fixed) <= tests.keys() and failed != passed)
    evidence = dict(
        draft_sha256=pin, base=joined["base"], context_files_sha256=joined["context_files_sha256"],
        correction_manifest_sha256=manifest_pin, correction_receipt_sha256=status["receipt_sha256"],
        generated_review=status["generated_review"], source_review_sha256=delta["source_review_sha256"],
        changed_slot=delta["changed_slot"], worker_files=status["worker_files"],
        local_execution=status["local_execution"], tests=tests,
        execution_kind="retained_unittest_transcript", execution_sha256=passed,
        initial_exit_sha256=digest(read("initial-tests.exit")), exit_sha256=digest(read("tests.exit")),
        comparison=dict(previous_execution_sha256=failed, fixed=fixed, regressed=[], still_failing=[]),
        outcomes_verified_by_ci=False, live_dispatch_authorized=False,
    )
    lesson = dict(item, tags=tags, failed_receipt_sha256=failed, passed_receipt_sha256=passed,
                  offline_provenance=evidence)
    return dict(scope="offline_factory_repair_observation", state="review_required", author=author,
                manifest_sha256=_record_pin(evidence), lesson=lesson)


def _lesson_delta(control, guided):
    """Recommend human review only for a clean improvement in observed suite exits."""
    slot = guided["outcome"]["lesson"]["slot"]
    sibling = "right" if slot == "left" else "left"
    before, after = control["local_execution"], guided["local_execution"]
    require(before[sibling] == after[sibling] and before[slot]["prompt_sha256"] != after[slot]["prompt_sha256"])
    old, new = control["observed_test"], guided["observed_test"]
    if "methods_sha256" in old:
        require(old["methods_sha256"] == new["methods_sha256"])
        evidence = dict(origin="retained_initial_suite", control_manifest_sha256=old["manifest_sha256"],
                        control_archive_sha256=old["archive_sha256"], control_log_sha256=old["log_sha256"])
    else:
        evidence = dict(origin="operator_supplied", control_execution_sha256=old["execution_sha256"])
    fixed, regressed, remaining = [], [], []
    for a, b in zip(old.get("tests", [old]), new.get("tests", [new]), strict=True):
        require(a["path"] == b["path"] and a["test_sha256"] == b["test_sha256"])
        # Both readers verify a file verdict. Only separate execution captures
        # have per-file exit codes. Do not manufacture them from a suite exit.
        if b["verdict"] == "fail":
            (remaining if a["verdict"] == "fail" else regressed).append(a["path"])
        elif a["verdict"] == "fail":
            fixed.append(a["path"])
    changed = (before[slot]["output_sha256"] != after[slot]["output_sha256"]
               and old["archive_sha256"] != new["archive_sha256"])
    recommend = changed and fixed and not regressed and not remaining
    return dict(control_receipt_sha256=control["receipt_sha256"], control_join_sha256=control["join_sha256"],
                control_plan_sha256=control["outcome"]["generation"]["plan_sha256"],
                fixed=fixed, regressed=regressed, still_failing=remaining, changed=changed, ci_verified=False,
                recommendation="consider_for_review" if recommend else "withhold", **evidence)


def _initial_review(result):
    initial = dict(result, phase="review_required")
    for field in ("prioritized_from", "restored_from", "order_evidence_sha256"):
        initial.pop(field, None)
    return initial


def _review_order(action, result, evidence, *, eligible):
    """Reconstruct the pinned review chain before changing a private review preference."""
    phase = result["phase"]
    initial = _initial_review(result)
    priority = dict(initial, phase="prioritized", prioritized_from=digest(_encode(initial)),
                    order_evidence_sha256=evidence)
    restored = dict(priority, phase="rolled_back", restored_from=digest(_encode(priority)))
    chain = {"review_required": initial, "prioritized": priority, "rolled_back": restored}
    require(_encode(result) == _encode(chain[phase]))
    if phase != "review_required" or action == "prioritize":
        require(eligible)
    if action == "prioritize":
        require(phase == "review_required")
        return priority
    if action == "rollback":
        require(phase == "prioritized")
        return restored
    require(action == "status")
    return result


def _source_guidance(args, action, result, lineage, original):
    """Attribute an independently reviewed source check. It is not a test comparison."""
    check_path, check_pin, draft_path, draft_pin = args.source_advice
    check_raw = _read(Path(check_path), 16384, private=True)
    draft_raw = _read(Path(draft_path), 8192, private=True)
    require(digest(check_raw) == check_pin and digest(draft_raw) == draft_pin)
    check, draft = document(check_raw), document(draft_raw)
    require(check["state"] == draft["state"] == "review_required" and check["source_gate"] == "rejected")
    require(draft["live_dispatch_authorized"] is False and all(check[key] is False for key in (
        "live_dispatch_authorized", "approval_authority", "retry_authorized", "candidate_executed", "tests_executed")))
    outcome = result["outcome"]
    generation = outcome["generation"]
    require(check["receipt_sha256"] == digest(original) and check["join_sha256"] == result["join_sha256"]
            and check["plan_sha256"] == generation["plan_sha256"] and check["batch_sha256"] == generation["batch_sha256"]
            and check["workers"].keys() == generation["workers"].keys() == {"left", "right"})
    advice = check["advice"]
    text = draft["text"]
    require(advice["scope"] == "static_review_only" and advice["state"] == "review_required"
            and advice["applied"] is advice["live_dispatch_authorized"] is False
            and advice["proposal_sha256"] == draft_pin and advice["lesson_id"] == draft["lesson_id"]
            and _matches(r"[a-z0-9]+(?:-[a-z0-9]+)*", draft["lesson_id"]) and len(draft["lesson_id"]) <= 80
            and type(advice["same_build"]) is bool and advice["text"] == text and isinstance(text, str)
            and text.isprintable() and text.strip() == text and 0 < len(text.encode()) <= 1024)
    issues = {}
    for slot, worker in generation["workers"].items():
        row = check["workers"][slot]
        require(row["joined_file_sha256"] == outcome["workers"][slot]["content_sha256"])
        for key in ("output_sha256", "image", "seconds", "model", "route", "cost"):
            require(_encode(row[key]) == _encode(worker[key]))
        counts = row["issues"]
        require(isinstance(counts, dict) and row["source_gate"] == ("rejected" if counts else "needs_review"))
        require(all(_matches(r"[a-z][a-z0-9_]{0,63}", k) and type(v) is int and 1 <= v <= 2048
                    for k, v in counts.items()))
        if counts:
            issues[slot] = counts
    slots = advice["slots"]
    require(isinstance(slots, list) and slots and len(set(slots)) == len(slots) and set(slots) <= issues.keys())
    pin = digest(_encode(["static_review_only", digest(original), check_pin, draft_pin]))
    if action != "status":
        require(args.reviewed_source_sha256 == pin)
    updated = _review_order(action, result, pin, eligible=bool(slots))
    lineage["source_review"] = dict(
        source_sha256=pin, check_sha256=check_pin, original_receipt_sha256=digest(original),
        issues=issues, source_gate="rejected", scope="static_review_only", same_build=advice["same_build"],
        candidate_executed=False, tests_executed=False, approval_authority=False, retry_authorized=False,
        live_dispatch_authorized=False,
    )
    lineage["lesson_proposal"] = dict(
        scope="static_review_only", state="review_required", lesson_id=draft["lesson_id"],
        proposal_sha256=draft_pin, slots=slots, text=text, live_dispatch_authorized=False,
    )
    lineage["reviewer_hints"] = {slot: text for slot in slots} if updated["phase"] == "prioritized" else {}
    return updated


def _lesson_step(action, old, sample, approval):
    """One operator's review order. No free text, worker guidance or admission."""
    def validate(row, origin):
        keys = {"scope_sha256", "receipt_sha256", "plan_sha256", "brief_sha256"}
        require(row.keys() == keys | {"findings", "source_sha256"})
        require(all(_matches(_SHA256, row[key]) for key in keys))
        require(_matches(_SHA256, row["source_sha256"]) if origin else row["source_sha256"] is None)
        require(row["findings"].keys() == {"left", "right"})
        for counts in row["findings"].values():
            require(counts.keys() <= {"function_call", "unsupported_literal"}
                    and all(type(n) is int and 1 <= n <= 2048 for n in counts.values()))

    def distinct(first, second):
        return all(first[key] != second[key] for key in ("brief_sha256", "plan_sha256", "receipt_sha256"))

    validate(sample, action == "propose")
    require(action == "promote" or approval is None)
    origin = sample if old is None else old["origin"]
    validate(origin, True)
    require(origin["scope_sha256"] == sample["scope_sha256"] and any(origin["findings"].values()))
    proposed = dict(phase="proposed", origin=origin, scope="static_review_order",
                    worker_guidance=False, live_dispatch_authorized=False, state="review_required")
    if old is None:
        require(action == "propose")
        return proposed
    # Reconstruct every predecessor, including the exact scope the owner selected.
    phase = old["phase"]
    if phase == "proposed":
        require(_encode(old) == _encode(proposed))
        if action == "status":
            return old
        require(action == "shadow")
        comparison = sample
    else:
        comparison = old["comparison"]
    validate(comparison, False)
    require(distinct(origin, comparison) and comparison["scope_sha256"] == origin["scope_sha256"])
    shadow = dict(proposed, phase="shadow", comparison=comparison, proposed_from=digest(_encode(proposed)),
                  eligible=not any(comparison["findings"].values()))
    if phase == "proposed":
        return shadow
    from hermes_cli.factory_feedback import review_order_transition

    if action == "apply":
        require(phase == "active" and distinct(sample, origin) and distinct(sample, comparison))
        return review_order_transition(shadow, old, "status")
    if action == "promote":
        require(sample == comparison)
    return review_order_transition(shadow, old, action, approval)


def _review_lesson(args, result, lineage, read, uid):
    """Bind the existing verified join and claim to a private review-only preference."""
    import ast
    import fcntl
    from hermes_constants import get_hermes_home

    action = args.review_lesson
    source = lineage.get("source_review")
    require((source is not None) == (action == "propose"))
    plan = document(read("plan"))
    arms = _arms(plan)
    require(plan["budget"] == {"generation": 2} and result["budget"] is None)
    scope, findings = {}, {}
    for slot, arm in arms.items():
        require(arm["output_format"] == "function-v1" and "reference" not in arm)
        scope[slot] = [arm["base"], arm["path"], arm["source_sha256"], arm["output_format"]]
        joined = _worker_edit(arm, read(f"generation/{slot}/generation.stdout"))
        require(digest(joined) == result["outcome"]["workers"][slot]["content_sha256"])
        prefix = arm["source"].encode()
        addition = joined[len(prefix) + (2 if prefix else 0):]
        require(0 < len(addition) <= 2048 and addition.isascii())
        counts = {}
        for node in ast.walk(ast.parse(addition.decode("ascii"))):
            if isinstance(node, ast.Call):
                counts["function_call"] = counts.get("function_call", 0) + 1
            if isinstance(node, ast.Constant) and (type(node.value) is not int or node.value not in (0, 1)):
                counts["unsupported_literal"] = counts.get("unsupported_literal", 0) + 1
        findings[slot] = counts
    if source is not None:
        require({k: v for k, v in findings.items() if v} == source["issues"])
    else:
        require(result["phase"] == "review_required")
    sample = dict(scope_sha256=digest(_encode([scope, args.local_image_sha256])),
                  receipt_sha256=args.expect_sha256, plan_sha256=args.generation_plan_sha256,
                  brief_sha256=lineage["build_lineage"]["brief_sha256"], findings=findings,
                  source_sha256=source["source_sha256"] if source else None)
    # Keep the decision outside run evidence. Only the operator of this private
    # profile can change it. A digest is a concurrency guard, never worker authority.
    store = get_hermes_home() / "factory-review-lessons"
    require(args.run.resolve().parent == args.build_claim.parent.resolve())
    for folder in (args.run.parent, args.state_dir):
        require(not store.resolve().is_relative_to(folder.resolve())
                and not folder.resolve().is_relative_to(store.resolve()))
    name = Path(sample["scope_sha256"] + ".json")
    with _directory(store) as fd:
        info = os.fstat(fd)
        require(info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "propose":
            raw = old = None
        else:
            raw = _read(name, 8192, parent=fd, private=True)
            old = document(raw)
            require(_encode(old) == raw)
            if action != "status" or args.lesson_state_sha256 is not None:
                require(digest(raw) == args.lesson_state_sha256)
        updated = _lesson_step(action, old, sample, args.approve_review_order)
        data = _encode(updated)
        if updated is not old:
            require(_save(fd, name, raw, data, exact_mode=True))
        require(_read(name, 8192, parent=fd, private=True) == data)
        policy = dict(updated, lesson_state_sha256=digest(data))
        if action == "apply":
            checks = sorted({key for issues in updated["origin"]["findings"].values() for key in issues})
            queue = [dict(slot=k, path=arms[k]["path"],
                          inspect={key: findings[k][key] for key in checks if key in findings[k]})
                     for k in sorted(findings)]
            queue.sort(key=lambda row: -sum(row["inspect"].values()))
            policy.update(applied_to=sample, review_first=checks, review_queue=queue)
        return policy


def _invocation_status(args, status, read, inputs, review):
    """Reconstruct the original pair from the pinned review, never a later correction.

    A container identifies a local attempt. Model version, price and any
    unobserved attempts cannot be recovered from filenames or quota samples.
    """
    outcome = status["outcome"]
    require(outcome["kind"] == "generated_join" and status["phase"] == "review_required")
    lineage = status["build_lineage"]
    with _directory(args.build_claim.parent) as root:
        info = os.fstat(root)
        reservation = [info.st_dev, info.st_ino]
        for name, handle in (("generated", inputs), ("review", review)):
            require(os.path.samestat(os.stat(name, dir_fd=root, follow_symlinks=False), os.fstat(handle)))
        claim = _read(Path(args.build_claim.name), 65536, parent=root, private=True)
        require(digest(claim) == lineage["claim_sha256"] == args.build_claim_sha256)
        require(document(claim)["reservation"] == reservation)

    generation = outcome["generation"]
    require(generation["plan_sha256"] == lineage["worker_plan_sha256"])
    jobs = {}
    for slot, worker in generation["workers"].items():
        path = "generation/" + slot
        observed = status["local_execution"][slot]
        after, = json.loads(read(path + "/generation.after.json"))
        attempt = digest(_encode(["offline_container", after["Id"]]))
        job = digest(_encode([lineage["claim_sha256"], generation["plan_sha256"], slot]))
        joined = outcome["workers"][slot]
        jobs[slot] = dict(
            job_sha256=job, attempt_sha256=attempt, terminal_sha256=digest(read(path + "/result.json")),
            provider="local", route=observed["route"], runtime=observed["runtime"],
            image=observed["image"], model_path=observed["model_path"], model=None, cost=None,
            prompt_sha256=observed["prompt_sha256"], source_sha256=worker["source_sha256"],
            output_sha256=observed["output_sha256"], joined_source_sha256=joined["content_sha256"],
            patch_sha256=joined["patch_sha256"], inspection_sha256=worker["observed_inspection_sha256"],
            seconds=worker["seconds"],
        )
    # Project only immutable facts. No clock, new attempt, receipt write or claim.
    report = dict(
        state="review_required", live_dispatch_authorized=False, scope="original_generation",
        reservation_sha256=digest(_encode(reservation)), claim_sha256=lineage["claim_sha256"],
        resumed_from=lineage["resumed_from"], brief_sha256=lineage["brief_sha256"],
        task_id=generation["task_id"], plan_sha256=generation["plan_sha256"],
        batch_sha256=generation["batch_sha256"], checkpoint_sha256=outcome["checkpoint_sha256"],
        join_sha256=args.join_sha256, receipt_sha256=status["receipt_sha256"], jobs=jobs,
        candidate_executed=outcome["candidate_executed"], tests_executed=outcome["tests_executed"],
    )
    # _build_lineage verified the ready claim or both sides of a transfer.
    # Keep older reports byte-compatible and never infer a name from a task ID.
    if "intake_receipt_sha256" in lineage:
        report["intake_receipt_sha256"] = lineage["intake_receipt_sha256"]
    return report


def run(args, *, now, expected_generation=None, admission=None):
    if getattr(args, "invocations", False):
        require(args.action == "status" and admission is expected_generation is None)
        require(args.join_sha256 and args.generation_plan_sha256 and args.local_image_sha256
                and args.build_claim and args.worker_plan and _matches(_SHA256, args.expect_sha256))
        require(all(getattr(args, key, None) is None for key in (
            "source_advice", "review_lesson", "lesson_draft", "compare_control", "compare_control_bundle",
            "test_bundle_sha256", "generated_review_sha256", "execution", "first_pass_evidence")))
    lesson = getattr(args, "review_lesson", None)
    if lesson is None:
        require(getattr(args, "lesson_state_sha256", None) is getattr(args, "approve_review_order", None) is None)
    else:
        follow = args.action == "follow-up" and lesson == "apply" and args.first_pass_evidence is not None
        require((args.action == "status" or follow) and expected_generation is admission is None
                and args.join_sha256 and args.generation_plan_sha256 and args.local_image_sha256
                and args.build_claim and args.worker_plan and _matches(_SHA256, args.expect_sha256)
                and (lesson == "propose") == (args.source_advice is not None)
                and (lesson == "promote") == (args.approve_review_order is not None)
                and (lesson != "propose" or args.lesson_state_sha256 is None)
                and not any((args.compare_control, args.compare_control_bundle, args.lesson_review_sha256,
                             args.execution, args.test_bundle_sha256 and not follow, args.lesson_draft)))
    source = getattr(args, "source_advice", None)
    reviewed_source = getattr(args, "reviewed_source_sha256", None)
    if source is not None:
        from argparse import Namespace

        require(args.action in {"status", "prioritize", "rollback"} and admission is expected_generation is None)
        require(args.join_sha256 and args.generation_plan_sha256 and args.local_image_sha256 and args.build_claim)
        require(all(getattr(args, k, None) is None for k in (
            "lesson_draft", "compare_control", "compare_control_bundle", "control_build_claim", "execution",
            "test_bundle_sha256", "reviewed_comparison_sha256", "generated_review_sha256")))
        require(reviewed_source is None if args.action == "status" else _matches(_SHA256, reviewed_source))
        target = args.state_dir.resolve(strict=True)
        claim_root = args.build_claim.parent.resolve(strict=True)
        require(args.run.resolve(strict=True).parent == claim_root)
        require(not target.is_relative_to(claim_root) and not claim_root.is_relative_to(target))
        require(args.worker_plan is not None and _matches(_SHA256, args.expect_sha256))
        require(not any(_matches(_SHA256, part) for part in target.parts))
        inspection = Namespace(**dict(vars(args), action="status"))
        return _run_one(inspection, now=now, source_action=args.action)
    require(reviewed_source is None)

    if getattr(args, "lesson_draft", None) is not None:
        require(args.action == "status" and args.manifest_sha256 and args.expect_sha256
                and getattr(args, "generated_review_sha256", None) and getattr(args, "local_image_sha256", None)
                and getattr(args, "compare_control", None) is None and getattr(args, "compare_control_bundle", None) is None)
    control = getattr(args, "compare_control", None)
    bundle = getattr(args, "compare_control_bundle", None)
    claim = getattr(args, "control_build_claim", None)
    reviewed = getattr(args, "reviewed_comparison_sha256", None)
    if bundle is not None and args.action in {"prioritize", "rollback"}:
        require(_matches(_SHA256, reviewed))
    else:
        require(reviewed is None)
    if control is None and bundle is None:
        require(claim is None)
        return _run_one(args, now=now, expected_generation=expected_generation, admission=admission)

    # Verify each receipt under its own lock. Compare the same immutable byte
    # snapshots we verified, never a status blob or a reopened run directory.
    from argparse import Namespace

    require(args.action in {"status", "prioritize", "rollback"} and admission is expected_generation is None)
    require(args.lesson_review_sha256 and args.local_image_sha256 and args.generation_plan_sha256)
    if bundle is not None:
        require(control is None and args.test_evidence and args.test_bundle_sha256)
        root, state, joined, plan, receipt, preview, archive, export, pin = bundle
        control_inputs = dict(source_preview=Path(preview), test_bundle_sha256=archive, test_evidence=(export, pin))
    else:
        require(args.execution)
        root, state, joined, plan, receipt, capture, pin = control
        control_inputs = dict(execution=Path(capture), execution_sha256=pin)
    inspection = Namespace(**dict(vars(args), action="status"))
    baseline = Namespace(**dict(vars(inspection), run=Path(root), state_dir=Path(state), join_sha256=joined,
                                generation_plan_sha256=plan, expect_sha256=receipt, lesson_review_sha256=None,
                                compare_control=None, compare_control_bundle=None, worker_plan=None,
                                build_claim=None, build_claim_sha256=None, **control_inputs))
    if claim is not None:
        worker_plan, claim_path, baseline.build_claim_sha256 = claim
        baseline.worker_plan, baseline.build_claim = Path(worker_plan), Path(claim_path)
    if args.action != "status":
        # The two run trees are evidence. Even an otherwise valid guided
        # receipt inside either tree must never be a write target.
        target = args.state_dir.resolve(strict=True)
        protected = [args.run, baseline.run]
        if bundle is not None:
            # Never change a control, a retained export or the original review
            # under an admitted build. Use a private copy for the review order.
            # Native slots are named by brief digest, even without a claim.
            # Keep the writable copy outside the whole slot, including nested
            # copies, even if the operator supplied relocated run evidence.
            require(not any(_matches(_SHA256, part) for part in target.parts))
            protected.append(baseline.state_dir)
            for item in (args, baseline):
                require(not target.is_relative_to(item.run.resolve(strict=True).parent / "review"))
                protected.append(Path(item.test_evidence[0]))
                if getattr(item, "build_claim", None) is not None:
                    protected.append(Path(item.build_claim).parent)
        for directory in protected:
            source = directory.resolve(strict=True)
            require(not target.is_relative_to(source) and not source.is_relative_to(target))
    plain, (original, workers) = _run_one(baseline, now=now, match=True)
    return _run_one(inspection, now=now, paired=(args.action, plain, original, workers))


def _run_one(args, *, now, expected_generation=None, admission=None, match=False, paired=None, source_action=None):
    """Recheck inputs on every read and serialize same-state operator handoff."""
    get_effective_uid = getattr(os, "geteuid", None)
    if get_effective_uid is None or os.name != "posix":
        raise ValueError("Factory review requires POSIX file ownership and locking")
    import fcntl

    require((args.quota is None) == (args.quota_sha256 is None))
    require((args.action == "resume") == (args.previous_quota is not None))
    require(args.action in ("review", "resume") or args.quota is None)
    require(args.action == "review" or args.expect_sha256)
    staging = args.action == "stage-tests"
    evidence = getattr(args, "test_evidence", None)
    bundle_pin = getattr(args, "test_bundle_sha256", None)
    follow_up = args.action == "follow-up"
    first = getattr(args, "first_pass_evidence", None)
    require((bundle_pin is not None) == (evidence is not None or first is not None))
    if first is not None:
        require(args.action in {"preview", "follow-up"} and evidence is None and not match and paired is None)
        require(_matches(_SHA256, args.page_sha256) and getattr(args, "generated_review_sha256", None) is None)
    if evidence is not None:
        require(args.action == "status")
    if staging or bundle_pin is not None:
        # Reuse every status gate, including any existing held/resumed claim binding.
        from argparse import Namespace

        require(args.source_preview and args.local_image_sha256 and args.generation_plan_sha256
                and args.join_sha256 and getattr(args, "execution", None) is None
                and getattr(args, "execution_sha256", None) is None)
        args = Namespace(**dict(vars(args), action="status"))
    else:
        require(getattr(args, "source_preview", None) is None and getattr(args, "test_support", None) is None)
    root = args.state_dir.absolute()
    source = args.run.absolute()
    require(not root.is_relative_to(source) and not source.is_relative_to(root))
    if first is not None:
        export = Path(first[0]).absolute()
        require(not root.is_relative_to(export) and not export.is_relative_to(root))
    with _directory(root) as fd, _directory(source) as inputs:
        info = os.fstat(fd)
        require(info.st_uid == get_effective_uid() and not info.st_mode & 0o077)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        observation = [getattr(args, k, None) for k in
                       ("execution", "execution_sha256", "selected_test_file", "selected_test_sha256")]
        extra_tests = getattr(args, "additional_selected_test", None)
        observe = not staging and bundle_pin is None and (any(v is not None for v in observation) or extra_tests is not None)
        if observe:
            require(args.action == "status" and all(v is not None for v in observation))
        generated_pin = getattr(args, "generated_review_sha256", None)
        image_pin = getattr(args, "local_image_sha256", None)
        page_pin = getattr(args, "page_sha256", None)
        for option in ("feedback", "instructions"):
            require((getattr(args, option, None) is not None) == follow_up)
        if args.action in {"preview", "follow-up"}:
            require(_matches(_SHA256, page_pin) and generated_pin is not None and image_pin is not None)
        elif first is None:
            require(page_pin is None)
        if generated_pin is not None:
            require(args.action in {"status", "preview", "follow-up"} and args.manifest_sha256 is not None)
        worker_files = {} if generated_pin is not None or getattr(args, "require_worker_files", False) else None
        if worker_files is not None:
            require(args.action in {"review", "status", "preview", "follow-up"} and args.manifest_sha256 is not None)
        outcome, compare, read = collect(args, inputs, worker_files=worker_files)
        if expected_generation is not None:
            # The foreground operator verified the image and both invocations
            # before assembly. Bind this write to that exact evidence snapshot.
            require(args.action == "review" and outcome["kind"] == "generated_join")
            require(_encode(outcome["generation"]) == _encode(expected_generation))
        if image_pin is not None:
            require(args.action in {"status", "preview", "follow-up"} and (
                args.manifest_sha256 is not None or outcome.get("kind") == "generated_join"
            ))
        name = Path(outcome["plan_sha256"] + ".json")
        try:
            raw = _read(name, parent=fd)
        except FileNotFoundError:
            require(args.expect_sha256 is None)
            raw = old = None
        else:
            if getattr(args, "reviewed_comparison_sha256", None) is not None and paired is not None:
                require(os.stat(name, dir_fd=fd, follow_symlinks=False).st_nlink == 1)
            old = document(raw)
            require(_encode(old) == raw and (args.expect_sha256 is None or digest(raw) == args.expect_sha256))
        if admission is not None:
            require(old is None)
        if generated_pin is not None:
            require(admission is None)
            lineage = {}  # Claim inputs belong to the original review below.
        else:
            lineage = _build_lineage(args, read, outcome, admission, previous=old)
        if old is not None and "build_lineage" in old:
            require("build_lineage" in lineage and old["build_lineage"] == lineage["build_lineage"])
        result = _transition(args, now, outcome, compare, old, paired=paired is not None or source_action is not None)
        if admission is not None:
            result = dict(result, **lineage)
        if getattr(args, "invocations", False):
            require(result is old and "build_lineage" in old and _encode(old["outcome"]) == _encode(outcome))
        if observe:
            require(result["phase"] == "review_required"
                    or (paired is not None and result["phase"] in {"prioritized", "rolled_back"}))
            lineage["observed_test"] = _observed_test(args, outcome, read)
        if worker_files is not None:
            # A budget hold defers comparison. Never save it as a checked pair.
            require(result["comparison"] is not None and worker_files.keys() == {"left", "right"})
            lineage["worker_files"] = worker_files
        if generated_pin is not None:
            lineage["generated_review"] = _generated_review(args, read, fd, generated_pin, result, worker_files)
        if image_pin is not None:
            # Use the inspection hashes pinned by the verified review. Keep
            # these derived observations out of the immutable review bytes.
            verified = result["outcome"]
            if verified.get("kind") == "generated_join":
                verified = verified["generation"]
            lineage["local_execution"] = verify_local_execution(
                lambda name: _read(Path(name), parent=inputs), verified, image_pin,
            )
        bundle_context = None
        if staging or bundle_pin is not None:
            require(result is old and (result["phase"] == "review_required"
                                       or (paired is not None and result["phase"] in {"prioritized", "rolled_back"})))
            data, details, bundle_context = _test_bundle(args, outcome, read)
            if not staging:
                require(details["sha256"] == bundle_pin)
            _stage_once(fd, Path(details["filename"]), data, existing=not staging)
            lineage["test_bundle"] = details
            if first is not None:
                lineage["preview"] = _first_pass_preview(fd, first, details, outcome, read, page_pin, existing=follow_up)
            elif evidence is not None:
                lineage["observed_test"] = _initial_suite(
                    evidence, details, outcome, read, matching=match or paired is not None,
                )
        if paired is not None:
            # Finish all matching under the guided lock, before the existing
            # compare-and-replace. Never write to the control or source inputs.
            action, plain, original, workers = paired
            observed = lineage["observed_test"]
            current, others = _match_inputs(read, outcome, observed, bundle_context)
            require(original == current and len(workers | others) == 4)
            delta = _lesson_delta(plain, dict(result, **lineage))
            lineage["lesson_comparison"] = delta
            if evidence is not None:
                delta["methods_sha256"] = observed.pop("methods_sha256")
                # Bind the operator's choice to both initial reviews and the
                # exact captures. The original receipt stays stable on rollback.
                initial = result.get("prioritized_from") or digest(_encode(result))
                claims = [plain.get("build_lineage"), lineage.get("build_lineage")]
                order_pin = digest(_encode([delta, initial, observed, claims]))
                if action != "status":
                    require(args.reviewed_comparison_sha256 == order_pin)
                delta["comparison_sha256"] = order_pin
            else:
                order_pin = digest(_encode([delta, observed["execution_sha256"]]))
            result = _review_order(action, result, order_pin,
                                   eligible=delta["recommendation"] == "consider_for_review")
        if source_action is not None:
            # Only the detached review changes. The original must still be present,
            # bound to the same claim and identical apart from the review order chain.
            require(_read(name, parent=fd, private=True) == raw and len(os.listdir(fd)) == 1)
            with _directory(args.build_claim.parent / "review") as original_fd:
                require(not os.path.samestat(os.fstat(fd), os.fstat(original_fd)))
                require(not os.path.samestat(os.stat(name, dir_fd=fd, follow_symlinks=False),
                                             os.stat(name, dir_fd=original_fd, follow_symlinks=False)))
                original = _read(name, parent=original_fd, private=True)
            initial = _initial_review(result)
            require(_encode(initial) == original and initial["build_lineage"] == lineage["build_lineage"]
                    and initial["comparison"] is None and initial["budget"] is None)
            result = _source_guidance(args, source_action, result, lineage, original)
        encoded = _encode(result)
        if result is not old:
            _save(fd, name, raw, encoded, exact_mode=source_action is not None)
        require(_read(name, parent=fd) == encoded)
        comparison = result["comparison"]
        if args.action in {"preview", "follow-up"}:
            checked = checked_inputs(read, args.manifest_sha256)
            lineage["preview"] = _stage_preview(fd, checked, comparison, page_pin, existing=follow_up)
        if getattr(args, "review_lesson", None) is not None:
            lineage["review_lesson"] = _review_lesson(args, result, lineage, read, get_effective_uid())
        if follow_up:
            # Passing originals bind the plan through the verified join. Correction
            # exports carry their own manifest entry for the same assignment data.
            plan = read("plan") if first is not None else checked("plan")
            brief = lineage["preview"]["brief_sha256"]
            lineage["follow_up"] = _follow_up(fd, plan, brief, args.feedback, args.instructions)
        if result["phase"] == "waiting_for_capacity":
            order = []
        elif comparison is None:
            order = outcome["selected_tests"]
            if result["phase"] == "prioritized" and source_action is None:
                fixed = set(lineage["lesson_comparison"]["fixed"])
                order = sorted(order, key=lambda path: path not in fixed)
        else:
            order = (comparison["lesson"]["order"] if result["phase"] == "prioritized"
                     else comparison["baseline_order"])
        status = dict(result, receipt_sha256=digest(encoded), order=order, **lineage,
                      quota_scope="historical observation only" if result["budget"] else "offline only")
        if getattr(args, "lesson_draft", None) is not None:
            status["lesson_proposal"] = _repair_observation(args.lesson_draft, read, status, args.manifest_sha256)
        if getattr(args, "invocations", False):
            return _invocation_status(args, status, read, inputs, fd)
        if match:
            return status, _match_inputs(read, outcome, lineage["observed_test"], bundle_context)
        return status


def command(args):
    try:
        if args.action == "prepare-intake":
            pin = getattr(args, "replacement_sha256", None)
            intake = getattr(args, "replacement_intake_sha256", None)
            if intake is not None:
                from hermes_cli.private_preview import prepare_named_replacement

                if pin is not None:
                    raise ValueError("Conflicting replacement phases")
                result = prepare_named_replacement(args, intake_sha256=intake)
            elif pin is not None:
                from hermes_cli.private_preview import verify_named_replacement

                result = verify_named_replacement(args, replacement_sha256=pin)
            else:
                result = _prepare_intake(args)
        else:
            result = run(args, now=datetime.now(timezone.utc))
    except (ValueError, TypeError, AttributeError, OSError, RuntimeError, ImportError,
            KeyError, IndexError, OverflowError):
        raise SystemExit("Factory review refused. Check the run, private directory, pins and phase.") from None
    print(json.dumps(result, sort_keys=True, allow_nan=False))
