"""Compare a retained two-worker edit and its independently reviewed correction.

This reads the existing Factory corrected-run format. It never imports the
submitted files, executes transcript content, or grants approval.
"""

import ast
from collections import Counter
from hashlib import sha256
import json
import re

from hermes_cli.offline_factory_review_plan import _object


def digest(data):
    return sha256(data).hexdigest()


def document(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_object,
                      parse_constant=lambda _: _invalid())


def _invalid():
    raise ValueError("invalid evidence")


def require(condition):
    if not condition:
        _invalid()


def _entries(raw):
    """Index the operator-pinned list as data. Never open a path from the list."""
    entries = {}
    for line in raw.decode("utf-8").splitlines():
        checksum, sep, name = line.partition("  ")
        require(sep and re.fullmatch("[a-f0-9]{64}", checksum) and name and name not in entries)
        entries[name] = checksum
    return entries


def checked_inputs(read, pin):
    raw = read("verified-inputs.sha256")
    require(digest(raw) == pin)
    entries = _entries(raw)
    roots = [name[:-4] for name in entries if name.endswith("/plan") or name == "plan"]
    require(len(roots) == 1)

    def checked(name):
        raw = read(name)
        require(digest(raw) == entries[roots[0] + name])
        return raw

    return checked


# We support verbose unittest output with successful tests and assertion
# failures, including parameterized subtests. Other runners need their own reader.
_CASE = re.compile(r"(test\w*) \(((test\w*)\.\w+\.\1)\) \.\.\. (ok|FAIL|)$")
_SUBCASE = re.compile(r"  (test\w*) \(((test\w*)\.\w+\.\1)\) \(.*\) \.\.\. FAIL")


def _transcript(raw, exit_code, suites):
    lines = raw.decode("utf-8").splitlines()
    require(exit_code in (b"0\n", b"1\n") and len(lines) >= 5)
    failures = Counter()
    cases = {}
    parent = None
    for line in lines:
        if not line or line.startswith("=" * 70) or line.startswith("-" * 70):
            break
        row = _CASE.fullmatch(line)
        if row:
            parent = row[2]
            require(parent not in cases)
            cases[parent] = row[4]
            if row[4] == "FAIL":
                failures[parent] += 1
        else:
            sub = _SUBCASE.fullmatch(line)
            require(sub and sub[2] == parent and not cases[parent])
            failures[parent] += 1
    require(cases and {name.split(".")[0] + ".py" for name in cases} == set(suites))
    require(all((status == "ok") == (name not in failures) for name, status in cases.items()))
    require(lines[-4] == "-" * 70 and lines[-2] == "")
    require(re.fullmatch(rf"Ran {len(cases)} tests? in [0-9]+(?:\.[0-9]+)?s", lines[-3]))
    count = sum(failures.values())
    require(lines[-1] == (f"FAILED (failures={count})" if count else "OK"))
    require(exit_code == (b"1\n" if count else b"0\n"))
    details = Counter()
    for line in lines:
        if line.startswith("FAIL: "):
            detail = re.fullmatch(r"FAIL: (test\w*) \(((test\w*)\.\w+\.\1)\)(?: \(.*\))?", line)
            require(detail)
            details[detail[2]] += 1
    require(details == failures)
    return list(cases), list(failures), count


class WorkerFormatError(ValueError):
    """A known function-v1 output rejection, distinct from unverified evidence."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _worker_edit(arm, raw, *, reviewed_lesson=None):
    """Match the function-v1 producer's append rule without executing its output."""
    require(arm.get("output_format") == "function-v1")
    if "reference" in arm:
        require(reviewed_lesson and reviewed_lesson["slot"] == arm["slot"]
                and reviewed_lesson["lesson_review_sha256"] == arm["lesson_review_sha256"])
    text = raw.removesuffix(b" [end of text]\n\n\n").decode()
    if text.startswith("```"):
        block = re.fullmatch(r"```python\r?\n(.*?\n)```[ \t\r\n]*", text, re.S)
        if block is None:
            raise WorkerFormatError("python_block", "expected one Python block")
        text = block[1]
    try:
        body = ast.parse(text).body
    except (SyntaxError, RecursionError, OverflowError):
        raise WorkerFormatError("invalid_python", "invalid worker function") from None
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef) or body[0].decorator_list:
        raise WorkerFormatError("single_function", "expected one undecorated function")
    if "reference" in arm:
        # Match the producer's reference-only rule without rewriting worker bytes.
        import io
        import tokenize

        if (any(isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str) for n in ast.walk(body[0]))
                or any(t.type == tokenize.COMMENT for t in tokenize.generate_tokens(io.StringIO(text).readline))):
            raise WorkerFormatError("reference_prose", "reference-only output contains prose or comments")
    source = arm["source"]
    return ((source + "\n\n" if source else "") + text + ("" if text.endswith("\n") else "\n")).encode()


def compare_correction(read, checked, outcome, *, worker_files=None):
    """Bind both joins, the intact sibling, both source reviews and the frozen suites."""
    before = document(checked("joined.json"))
    after = document(checked("correction/joined.json"))
    plan = document(checked("plan"))
    original = document(checked("initial-review.json"))
    reviewed = document(checked("source-review.json"))
    require(before["generation_batch_sha256"] == outcome["batch_sha256"])
    require(all(before[k] == after[k] for k in (
        "task_id", "base", "context_files_sha256", "assignments", "review_plan")))
    require(before["task_id"] == outcome["task_id"])
    require(before["assignments"] == {arm["slot"]: [arm["path"]] for arm in plan["arms"]})
    require(all(arm["base"] == before["base"] and arm["brief_sha256"] == before["brief_sha256"]
                for arm in plan["arms"]))
    require(digest(checked("correction/brief.json")) == after["brief_sha256"])
    for result, prefix in ((before, ""), (after, "correction/")):
        require(result["state"] == "review_required" and result["live_dispatch_authorized"] is False
                and result["tests_executed"] is False and result["candidate_executed"] is False)
        require(digest(checked(prefix + "join/joined.patch")) == result["patch_sha256"])
    require(original["candidate_executed"] is False and original["tests_executed"] is False)
    refs = original["sha256"]
    require(refs["plan"] == outcome["plan_sha256"] and
            refs["joined.json"] == digest(checked("joined.json")) and
            refs["join/joined.patch"] == before["patch_sha256"])
    require(reviewed["verdict"] == "advisory_static_source_pass" and reviewed["issues"] == []
            and reviewed["approval_authority"] is False and reviewed["live_dispatch_authorized"] is False
            and reviewed["patch_sha256"] == after["patch_sha256"])
    coverage = before["review_plan"]["tests"]
    suites = coverage["selected"]
    require(suites and coverage["full_suite"] is False and coverage["unmapped"] == [])
    frozen = _entries(checked("frozen.sha256"))
    names = set(reviewed["app_sha256"])
    require(names == {path[4:] for path in refs if path.startswith("app/")} and len(names) <= 64)
    require(set(suites) <= names and len(suites) == len(set(suites)))
    changed = []
    for name in sorted(names):
        require(re.fullmatch(r"[a-zA-Z_]\w{0,127}\.py", name))
        old = digest(read("app/" + name))
        new = digest(checked("correction/app/" + name))
        require(old == refs["app/" + name] and new == reviewed["app_sha256"][name])
        if name in suites:
            require([v for k, v in frozen.items() if k.endswith("/seed/" + name)] == [old])
            require(old == new)
        if old != new:
            changed.append(name)
    paths = {slot: files[0] for slot, files in before["assignments"].items()}
    require(set(paths.values()) <= names and len(changed) == 1 and changed[0] in paths.values())
    for slot, worker in outcome["workers"].items():
        require(refs[f"generation/{slot}/generation.stdout"] == worker["output_sha256"])
    if worker_files is not None:
        # Both app snapshots and terminal outputs were checked above. Use the
        # same cached bytes, including the original of the corrected file.
        for arm in plan["arms"]:
            slot, name = arm["slot"], arm["path"]
            require(name not in suites)
            initial = read("app/" + name)
            require(_worker_edit(arm, read(f"generation/{slot}/generation.stdout")) == initial)
            corrected = checked("correction/app/" + name)
            worker_files[slot] = dict(initial_sha256=digest(initial), corrected_sha256=digest(corrected),
                                      retained=initial == corrected)
    baseline, failed, failures = _transcript(
        checked("initial-tests.log"), checked("initial-tests.exit"), suites)
    final, remaining, final_failures = _transcript(checked("tests.log"), checked("tests.exit"), suites)
    require(baseline == final)
    regressions = sorted(set(remaining) - set(failed))
    # This prioritizes the next human review. It neither rewrites the recorded
    # run nor attributes a model-learning gain to a reviewed correction.
    priority = failed + [case for case in baseline if case not in failed]
    return {
        "original_patch_sha256": before["patch_sha256"], "corrected_patch_sha256": after["patch_sha256"],
        "source_review_sha256": digest(checked("source-review.json")),
        "changed_slot": next(slot for slot, name in paths.items() if name == changed[0]),
        "baseline_order": baseline, "failed_methods": failed, "remaining_failures": remaining,
        "initial_failure_count": failures, "final_failure_count": final_failures,
        "regressions": regressions, "corrected_passed": not remaining,
        "lesson": {"action": "review_previous_failures_first", "order": priority,
                   "eligible": bool(failed and not remaining and priority != baseline),
                   "historical_first_failure": baseline.index(failed[0]) + 1 if failed else None,
                   "shadow_first_failure": 1 if failed else None},
    }
