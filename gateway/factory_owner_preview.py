"""Optional operator-installed plugin for the existing Telegram connection.

Stage this file as __init__.py, factory_owner_preview.yaml as plugin.yaml and
the two sibling Factory modules from the same release. Keep the operator's
result.json local and private. No Telegram credentials or new polling loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import stat
import struct
import time
import weakref
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .factory_pilot import (
    PREVIEW_READ_REQUESTS,
    direct_owner_message,
    is_preview_feedback,
    is_review_preference,
    matches_private_result,
    review_order_transition,
)
from .factory_result_bot import _RESERVED, _admits_message, _reply, _reserve_build, fresh_direct_message

_LOG = logging.getLogger(__name__)
_USAGE = (
    "Tap the command below to open the latest reviewed preview. "
    "You can also type it as a new message without punctuation.\n\n/factory_preview"
)
_CAPACITY_HELD = "Private build held for capacity. No work started."
_UNAVAILABLE = (
    "No prepared build is available. This request started no work. "
    "Send /factory_preview result for the last reviewed preview."
)
_UNCERTAIN = (
    "A build may already be reserved. Do not retry. "
    "Have the operator check the saved request."
)


def _private_bytes(path, *, mode=None, limit=1024, parent=None):
    effective_uid = getattr(os, "geteuid", None)
    if effective_uid is None or not hasattr(os, "O_NOFOLLOW"):
        raise RuntimeError("Private result delivery requires local file ownership checks.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or info.st_uid != effective_uid() or info.st_mode & 0o077
                or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
            raise ValueError("Expected a private operator receipt.")
        return stream.read(limit + 1)


# Exact release receipts, never destinations or paths from a caller.
_FIRST_RESULT = "e1aa8ebd48c7d70b3493f5a892f78b847f38fc1432331d565bef8bb9cd71689f"
_FOLLOW_UP_RESULT = "c73147a4f9fa809a61af67edc0475bec23554b154df596f7f8536c7a3f3e639e"
_FIRST_READY = "c75b9421e5da506624d320398c5a505bc1c456b7dbb30bc6a155ea7754794cbf"
_FIRST_RETURN = "16a99f66bab8e891b740c0886e9e4e1c8a55886bb1d099994688ff87fb4a3163"
_FOLLOW_UP_RETURN = "c8956c0e764d11fba86af22d1a07f036af7ea54b3e09a2adca3b8f1e08aec15d"
_FOLLOW_UP_HISTORY = "7e1d70dfab1de89e632981cbf5b3aef94087c1ee01bbbab5df3511462ad31ba0"


def _validated_result(*, released=False):
    raw = _private_bytes(Path(__file__).with_name("result.json"), mode=0o400 if released else None)
    record = json.loads(raw)
    if set(record) != {"owner_id", "bot_id", "brief_sha256", "url"}:
        raise ValueError("Unexpected receipt fields.")
    owner, bot = record["owner_id"], record["bot_id"]
    if (type(owner) is not int or type(bot) is not int or min(owner, bot) <= 0 or bot == owner
            or not (((not released or hashlib.sha256(raw).hexdigest() == "da91385bed92be1a59e5a004acff27f7b8edfa621ce54911c2aa88ac59b92e04")
                     and matches_private_result(bytes.fromhex(record["brief_sha256"]), record["url"]))
                    or (released and hashlib.sha256(raw).hexdigest() in (_FIRST_RESULT, _FOLLOW_UP_RESULT)))):
        raise ValueError("Unverified Factory destination.")
    return owner, bot, record["url"], bytes.fromhex(record["brief_sha256"]).hex()


def _read_result():
    return _validated_result()[:3]


def _owner_review():
    """Optional release-owned projection. Never echo artifact text or a private pin."""
    folder = Path(__file__).parent
    try:
        raw = _private_bytes(folder / "review.json", mode=0o400)
        policy = _private_bytes(folder / "result.json", mode=0o400)
        row = json.loads(raw)
        if not isinstance(row, dict) or raw != (json.dumps(row, sort_keys=True) + "\n").encode("ascii"):
            return None
        if (row.get("result_sha256") != hashlib.sha256(policy).hexdigest()
                or not isinstance(row.get("status_sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", row["status_sha256"])
                or row.get("selection") != "rolled_back"):
            return None
        if set(row) == {"result_sha256", "status_sha256", "source_admissions", "browser_cases", "guided", "selection"}:
            admissions, cases = row["source_admissions"], row["browser_cases"]
            if (not isinstance(admissions, list) or len(admissions) != 2
                    or any(type(n) is not int or not 0 <= n <= 2 for n in admissions)
                    or type(cases) is not int or not 1 <= cases <= 100000 or row["guided"] is not False):
                return None
            return hashlib.sha256(raw).digest(), (
                f"Drafts passing first source review: {admissions[1]}/2 this build, {admissions[0]}/2 earlier.\n"
                f"Browser checks passed: {cases:,}. No hint was applied. "
                "These results alone cannot show whether a lesson helped."
            )
        if (set(row) != {"result_sha256", "status_sha256", "rejections", "matched_cases", "lesson", "selection"}
                or row["lesson"] != "inline-restricted-arithmetic"):
            return None
        counts, matched = row["rejections"], row["matched_cases"]
        if (not isinstance(counts, list) or len(counts) != 2
                or any(type(n) is not int or not 1 <= n <= 4096 for n in counts)
                or type(matched) is not int or not 1 <= matched <= 100000):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return hashlib.sha256(raw).digest(), (
        f"Review: both first drafts were rejected before execution "
        f"({counts[0]} and {counts[1]} source issues). The correction matched all {matched} cases.\n"
        "Lesson for review: use only permitted inputs and operators, without function calls. "
        "The hint was withdrawn. A future comparison requires separate approval."
    )


def _lesson_binding():
    """Use only installer-owned input, pinned again at plugin registration."""
    try:
        raw = _private_bytes(Path(__file__).with_name("lesson.json"), mode=0o400, limit=4096)
        binding = json.loads(raw)
        shadow = binding["shadow"]
        if (binding["result_sha256"] != _FOLLOW_UP_RESULT
                or hashlib.sha256(_private_bytes(Path(__file__).with_name("result.json"),
                                                 mode=0o400)).hexdigest() != binding["result_sha256"]
                or shadow["comparison"]["brief_sha256"] != _validated_result(released=True)[3]
                or shadow["comparison"]["scope_sha256"] != shadow["origin"]["scope_sha256"]
                or shadow["eligible"] is not True
                or shadow["comparison"]["findings"] != {"left": {}, "right": {}}
                or set(shadow["origin"]["findings"]) != {"left", "right"}
                or not all(isinstance(row, dict) and row
                           and all(type(n) is int and 1 <= n <= 2048 for n in row.values())
                           for row in shadow["origin"]["findings"].values())
                or {key for row in shadow["origin"]["findings"].values() for key in row}
                != {"function_call", "unsupported_literal"}):
            return None
        return hashlib.sha256(raw).digest(), binding
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None


def _invocation_summary(binding):
    """Display a sealed factory status --invocations export, never raw job text."""
    if binding is None or binding != _lesson_binding():
        return None
    try:
        raw = _private_bytes(Path(__file__).with_name("invocations.json"), mode=0o400, limit=8192)
        record = json.loads(raw)
        sample = binding[1]["shadow"]["comparison"]
        if (record["scope"] != "original_generation" or record["state"] != "review_required"
                or record["live_dispatch_authorized"] is not False
                or any(record[k] != sample[k] for k in ("receipt_sha256", "plan_sha256", "brief_sha256"))
                or set(record["jobs"]) != {"left", "right"}):
            return None
        durations = []
        for slot in ("left", "right"):
            job = record["jobs"][slot]
            seconds = job["seconds"]
            if (job["provider"] != "local" or job["route"] != "offline_container"
                    or job["runtime"] != "/opt/llama-b12552/llama-completion"
                    or job["model"] is not None or job["cost"] is not None
                    or type(seconds) not in (int, float) or not 0 <= seconds <= 86400
                    or not all(re.fullmatch("[0-9a-f]{64}", job[k]) for k in (
                        "job_sha256", "attempt_sha256", "terminal_sha256", "output_sha256", "joined_source_sha256"))):
                return None
            durations.append(f"{seconds:.1f}s")
        if any(record["jobs"]["left"][k] == record["jobs"]["right"][k]
               for k in ("job_sha256", "attempt_sha256")):
            return None
        return hashlib.sha256(raw).digest(), (
            f"Original build: two local CPU workers. Left {durations[0]}, right {durations[1]}. "
            "Both outputs traced to the joined files. Model version and cost unknown."
        )
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None


def _lesson_reply(binding, args):
    """Read or change one pinned private preference under the canonical profile lock."""
    import fcntl

    if binding is None or binding != _lesson_binding():
        raise ValueError("Lesson binding changed")
    policy_pin, policy = binding
    shadow = policy["shadow"]
    scope = shadow["origin"]["scope_sha256"]
    if not re.fullmatch("[0-9a-f]{64}", scope):
        raise ValueError("Unexpected review scope")
    name = scope + ".json"
    directory = Path(policy["directory"])
    if directory.name != "factory-review-lessons" or directory.resolve(strict=True) != directory:
        raise ValueError("Invalid operator directory")
    with ExitStack() as stack:
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        uid = getattr(os, "geteuid")()
        if ((info.st_dev, info.st_ino) != (policy["device"], policy["inode"])
                or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("Operator profile changed")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def read():
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
                node = os.fstat(f.fileno())
                if (not stat.S_ISREG(node.st_mode) or node.st_uid != uid or node.st_nlink != 1
                        or stat.S_IMODE(node.st_mode) != 0o600 or not 0 < node.st_size <= 8192):
                    raise ValueError("Invalid private receipt")
                return f.read(8193)

        def encode(row):
            return (json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()

        raw = read()
        current = json.loads(raw)
        if encode(current) != raw:
            raise ValueError("Review receipt changed")
        review_order_transition(shadow, current, "status")
        if args != "lesson":
            action, _, code = args.partition(" ")
            expected = hashlib.sha256(policy_pin + action.encode() + raw).hexdigest()[:32]
            if code != expected or action not in ("prioritize", "rollback"):
                return "Review decision is stale. Use /factory_preview lesson for the current status."
            promote = action == "prioritize"
            current = review_order_transition(shadow, current, "promote" if promote else "rollback",
                                              hashlib.sha256(raw).hexdigest() if promote else None)
            data = encode(current)
            temp = ".review-" + secrets.token_hex(16)
            handle = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(handle, "wb") as out:
                    os.fchmod(out.fileno(), 0o600)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                if (binding != _lesson_binding() or not os.path.samestat(info, directory.lstat())
                        or read() != raw):
                    raise ValueError("Review changed before selection")
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass
            raw = read()
            if raw != data:
                raise ValueError("Review write unconfirmed")
        phase = current["phase"]
        if phase == "rolled_back":
            return "Review priority withdrawn. Default order restored. Worker instructions are unchanged."
        active = phase == "active"
        command = "rollback" if active else "prioritize"
        code = hashlib.sha256(policy_pin + command.encode() + raw).hexdigest()[:32]
        title = "Review priority active." if active else "Pending your review. No priority applied."
        return (title + "\nCheck function calls and unsupported literals first on matching arithmetic reviews. "
                "Both earlier files flagged. Neither follow-up file flagged. "
                "Worker instructions stay unchanged. No build starts.\n\n"
                + ("Restore default order" if active else "Prioritize these checks")
                + f" by sending this exact command:\n/factory_preview {command} {code}")


def _feedback_draft(binding, request, *, released=False):
    """Keep one private, immutable request per reviewed brief. Never run it."""
    owner, bot, destination, brief = _validated_result(released=released)
    if (owner, bot, destination) != binding:
        raise ValueError("Preview changed.")
    with ExitStack() as stack:
        fd = _draft_directory(stack, "factory-feedback", create=True)
        draft = dict(brief_sha256=brief, request=request, state="review_required", live_dispatch_authorized=False)
        name = brief + ".json"
        return _save_draft(fd, name, (json.dumps(draft, sort_keys=True) + "\n").encode())


def _draft_directory(stack, folder, *, create):
    home = Path(__file__).parent.resolve(strict=True).parents[1]
    directory = home / folder
    uid = getattr(os, "geteuid")()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def private_dir(path, *, parent_fd=None):
        fd = os.open(path, flags, dir_fd=parent_fd)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Expected a private directory.")
        return fd

    parent = private_dir(home)
    if not create:
        return private_dir(directory.name, parent_fd=parent)
    try:
        os.mkdir(directory.name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    else:
        os.fsync(parent)
    return private_dir(directory.name, parent_fd=parent)


def _save_draft(fd, name, data):
    temp = ".draft-" + secrets.token_hex(16)
    handle = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            # Never follow a link or replace an existing request.
            prior = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(prior.st_mode) or prior.st_nlink != 1 or prior.st_uid != os.fstat(fd).st_uid
                    or stat.S_IMODE(prior.st_mode) != 0o600):
                raise ValueError("Unsafe feedback destination.")
            return False
    finally:
        os.unlink(temp, dir_fd=fd)
    os.fsync(fd)
    return True


_INTAKE_HELP = (
    "New task: /factory_preview feedback New(task-name) Describe one visible outcome.\n"
    "Private dashboard: /factory_preview feedback Status(task-name)\n"
    "Use a unique lowercase name (letters, digits, hyphens, up to 32 characters). "
    "No secrets or personal details. A brief only requests review."
)


def _publish_intake(parent, identity, data):
    import errno

    try:
        os.stat(identity, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        return  # The caller verifies the existing receipt before replying.

    stage = ".intake-" + secrets.token_hex(16)
    name = identity + ".json"
    os.mkdir(stage, mode=0o700, dir_fd=parent)
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd), "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.fsync(fd)
        try:
            os.rename(stage, identity, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            os.unlink(name, dir_fd=fd)
            os.rmdir(stage, dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(fd)


def _task_release(*, standalone=False):
    """Read installer-owned status. An intake cannot supply a destination."""
    folder = Path(__file__).parent
    try:
        filename = "standalone-task.json" if standalone else "released-task.json"
        raw = _private_bytes(folder / filename, mode=0o400)
        record = json.loads(raw)
        fields = {"receipt_sha256", "source_release", "plugin_sha256"}
        if standalone:
            fields.update(("preview_path", "artifact_sha256"))
        if (not isinstance(record, dict) or set(record) != fields
                or raw != (json.dumps(record, sort_keys=True) + "\n").encode("ascii")
                or not re.fullmatch("[0-9a-f]{64}", record["receipt_sha256"])
                or not re.fullmatch("[0-9a-f]{40}", record["source_release"])):
            return None
        plugin = _private_bytes(folder / "__init__.py", mode=0o400, limit=128 * 1024)
        if hashlib.sha256(plugin).hexdigest() != record["plugin_sha256"]:
            return None
        if standalone:
            path = record["preview_path"]
            if (not re.fullmatch(r"/[a-z][a-z0-9-]{0,31}/[a-z][a-z0-9-]{0,31}", path)
                    or not re.fullmatch("[0-9a-f]{64}", record["artifact_sha256"])):
                return None
            return record["receipt_sha256"], record["source_release"], path, record["artifact_sha256"]
        return record["receipt_sha256"], record["source_release"]
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
        return None


def _intake_reply(owner, bot, request, message_id, sent_at, *, dashboard=False,
                  completed=None, task_release=None, standalone=None):
    """Independent of the displayed preview. Message content stays inert."""
    match = re.fullmatch(r"(New|Status)\(([a-z][a-z0-9-]{0,31})\)(?: ([A-Za-z].*))?", request)
    if not match:
        return _INTAKE_HELP
    action, task, goal = match.groups()
    create = action == "New"
    if create != bool(goal):
        return _INTAKE_HELP
    identity = hashlib.sha256(f"factory-intake-v1:{owner}:{bot}:{task}".encode()).hexdigest()
    name = identity + ".json"

    def encode(text, number, timestamp):
        if (type(number) is not int or number <= 0 or type(timestamp) is not float or timestamp <= 0
                or not isinstance(text, str) or not re.fullmatch(r"[A-Za-z].*", text)
                or not is_preview_feedback(f"/factory_preview feedback New({task}) {text}")):
            raise ValueError("Invalid intake")
        record = dict(task_id=task, intake_sha256=identity, goal=text, message_id=number,
                      received_at=timestamp, state="review_required", live_dispatch_authorized=False)
        return (json.dumps(record, sort_keys=True, allow_nan=False) + "\n").encode()

    with ExitStack() as stack:
        try:
            fd = _draft_directory(stack, "factory-intake", create=create)
            if create:
                # A completed task directory is never empty. Concurrent
                # publishers cannot replace it, even across a process crash.
                _publish_intake(fd, identity, encode(goal, message_id, sent_at))
            folder = os.open(identity, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, folder)
            info = os.fstat(folder)
            if (info.st_uid != os.fstat(fd).st_uid or stat.S_IMODE(info.st_mode) != 0o700
                    or os.listdir(folder) != [name]):
                raise ValueError("Invalid task directory")
            raw = _private_bytes(name, parent=folder, mode=0o600)
        except FileNotFoundError:
            if create:
                raise
            return f"No intake found for {task}."
        row = json.loads(raw)
        if raw != encode(row["goal"], row["message_id"], row["received_at"]):
            raise ValueError("Mismatched intake")
        if create and row["goal"] != goal:
            return f"Task {task} already exists. Nothing replaced. Choose another name."
        if not create and dashboard:
            # The released preview belongs to the previous build. The named
            # intake is a request only and cannot supply a URL or a completion.
            build = "Last completed build unavailable. No verified link to display."
            if completed is not None:
                receipt, destination = completed
                build = (f"Last completed build · {receipt[:12]} (separate from this request)\n"
                         f"Private preview: {destination}\n"
                         f"Build receipt: {receipt}")
            pin = hashlib.sha256(raw).hexdigest()
            if standalone is not None and standalone[0] == pin:
                # Never show an unrelated previous build alongside this task's link.
                return (f"Factory · {task}\nStandalone preview · {standalone[1][:12]}\n"
                        f"{standalone[2]}\n"
                        "This preview was supplied separately. The worker request remains under review.\n"
                        f"Brief SHA-256: {pin}")
            status = ("Next blocker — scope and worker plan need review. "
                      "Execution requires separate approval and capacity.")
            if task_release is not None and task_release[0] == pin:
                status = (f"Source release · {task_release[1][:12]} delivered through the operator.\n"
                          "Next check — confirm the feature works. Worker approval remains separate.")
            return (f"Factory · {task}\n"
                    f"Current goal — {row['goal']}\n"
                    f"{status}\n"
                    f"Brief SHA-256: {pin}\n\n"
                    f"{build}")
        return (f"Task {task} — saved for review. No build started.\n"
                f"Brief SHA-256: {hashlib.sha256(raw).hexdigest()}\n"
                "Next: review scope and worker plan. Execution requires separate approval and capacity.\n"
                f"/factory_preview feedback Status({task})")


async def _request_build(sent_at):
    """Connect only to the one local operator waiting for this gateway."""
    directory = Path(__file__).resolve().parents[2] / "factory-build"
    uid = getattr(os, "geteuid")()
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return "unavailable"
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != uid or directory.resolve(strict=True) != directory):
        raise ValueError("Expected an operator-only directory.")
    offer = directory / "offer"
    try:
        raw = _private_bytes(offer, mode=0o400)
    except FileNotFoundError:
        return "unavailable"
    match = re.fullmatch(
        rb"([0-9a-f]{64}) ([1-9][0-9]{0,9}) ([1-9][0-9]{0,9}) ([1-9][0-9]{0,11}) ([1-9][0-9]{0,11})\n",
        raw,
    )
    if not match:
        raise ValueError("Unrecognized build offer.")
    pin = match[1].decode("ascii")
    operator, gateway, created, expires = map(int, match.groups()[1:])
    now = time.time()
    if (gateway != os.getpid() or not 5 <= expires - created <= 900
            or not created < sent_at <= now < expires or now - sent_at > 30):
        raise ValueError("No current offer for this command.")
    address = directory / "request.sock"
    node = address.lstat()
    if (not stat.S_ISSOCK(node.st_mode) or stat.S_IMODE(node.st_mode) != 0o600
            or node.st_uid != uid or node.st_nlink != 1):
        raise ValueError("Expected a private operator stream.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.setblocking(False)
        async with asyncio.timeout(5):
            await asyncio.get_running_loop().sock_connect(channel, str(address))
        peer = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, peer_uid, _ = struct.unpack("iII", peer)
        if (pid != operator or peer_uid != uid or not os.path.samestat(node, address.lstat())
                or _private_bytes(offer, mode=0o400) != raw or time.time() >= expires):
            raise ValueError("Build operator changed.")
        try:
            return await _reserve_build(channel, pin)
        except (OSError, RuntimeError):
            # The operator may have committed before the acknowledgement was lost.
            return "uncertain"


def _direct_bot(source, owner, expected_bot):
    ref = getattr(source, "_transport_adapter_ref", None)
    adapter = ref() if callable(ref) else None
    if (adapter is None or getattr(adapter, "_owner_profile", None) is not None
            or source.platform.value != "telegram" or source.chat_type != "dm"
            or source.is_bot or source.thread_id is not None or source.profile is not None
            or source.user_id != str(owner) or source.chat_id != str(owner)
            or source.delivered_via_upstream_relay or source.profile_route_rejected):
        return None
    bot = adapter._bot
    return bot if bot.id == expected_bot else None


# Release template. Inserted into the owner plugin only for a reviewed revision.
def _register_return(ctx, binding, policy_pin):
    """One foreground operator handoff. Loading the plugin never sends anything."""
    if policy_pin not in (_FIRST_RESULT, _FOLLOW_UP_RESULT):
        raise ValueError("Unverified return policy.")
    follow_up = policy_pin == _FOLLOW_UP_RESULT
    expected = _FOLLOW_UP_RETURN if follow_up else _FIRST_RETURN
    owner, bot_id, destination = binding
    home = Path(__file__).resolve(strict=True).parents[2]
    feedback = home / "factory-feedback"
    directory = home / "factory-return"

    def private(path):
        effective_uid = getattr(os, "geteuid", None)
        if effective_uid is None:
            return False
        info = path.lstat()
        return (path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == effective_uid())

    def verified(attempt, runner, *, consumed=False):
        if not all(private(p) for p in (home, feedback, directory)):
            return False
        policy = _private_bytes(Path(__file__).with_name("result.json"), mode=0o400)
        if hashlib.sha256(policy).hexdigest() != policy_pin:
            return False
        record_data = json.loads(policy)
        if (record_data["owner_id"], record_data["bot_id"], record_data["url"]) != binding:
            return False
        required = {expected}
        if follow_up:
            # The original delivery must be complete. Never consume or reset its markers.
            entries = {_FIRST_RETURN + suffix for suffix in (".ready", ".spent", ".confirmed")}
            entries.add(expected + ".ready")
            if consumed:
                entries.add(expected + ".spent")
                if _private_bytes(directory / (expected + ".spent"), mode=0o400) != (expected + "\n").encode():
                    return False
            if {entry.name for entry in directory.iterdir()} != entries:
                return False
            prior_ready = _private_bytes(directory / (_FIRST_RETURN + ".ready"), mode=0o400)
            if hashlib.sha256(policy + b"\0" + prior_ready).hexdigest() != _FIRST_READY:
                return False
            for suffix in (".spent", ".confirmed"):
                if _private_bytes(directory / (_FIRST_RETURN + suffix), mode=0o400) != (_FIRST_RETURN + "\n").encode():
                    return False
            required.add(_FOLLOW_UP_HISTORY)
        for draft in feedback.iterdir():
            if not required or not re.fullmatch(r"[a-f0-9]{64}\.json", draft.name):
                return False
            raw = _private_bytes(draft, mode=0o600)
            pin = hashlib.sha256(policy + b"\0" + raw).hexdigest()
            if pin not in required or json.loads(raw)["brief_sha256"] + ".json" != draft.name:
                return False
            required.remove(pin)
        if required:
            return False
        ready = directory / (expected + ".ready")
        state = runner.session_runtime_descriptor
        instance, epoch = state["instance_id"], state["authority_epoch"]
        if (state["state"] != "ready" or runner._draining is not False
                or not isinstance(instance, str) or not instance or type(epoch) is not int):
            return False
        context = f"{attempt}:{os.getpid()}:{instance}:{epoch}".encode("ascii")
        stamp = hashlib.sha256(context).hexdigest()
        return (_private_bytes(ready, mode=0o400) == (stamp + "\n").encode("ascii")
                and 0 <= time.time() - ready.lstat().st_ctime < 60)

    def record(suffix):
        parent = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            with os.fdopen(os.open(expected + suffix, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   0o400, dir_fd=parent), "wb") as stream:
                stream.write((expected + "\n").encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(parent)
        finally:
            os.close(parent)

    async def deliver(params, *, session_id=None, **kwargs):
        refused = {"confirmed": False}
        if (session_id is not None or kwargs or type(params) is not dict or set(params) != {"attempt"}
                or type(params["attempt"]) is not str or not re.fullmatch("[0-9a-f]{64}", params["attempt"])):
            return refused
        try:
            from gateway.config import Platform
            from gateway.outbound.send import _dispatch_on_gateway_loop
            from gateway.outbound.senders import _live_adapter
            from hermes_cli.profiles import get_active_profile_name

            if get_active_profile_name() != "default":
                return refused
            runner, adapter = _live_adapter(Platform.TELEGRAM, str(owner))
            if (runner is None or adapter is None or getattr(adapter, "_owner_profile", None) is not None
                    or not runner._gateway_loop.is_running()):
                return refused
            bot = adapter._bot

            async def send():
                if (asyncio.get_running_loop() is not runner._gateway_loop
                        or get_active_profile_name() != "default" or adapter._bot is not bot
                        or bot.id != bot_id or bot._LOGGER.isEnabledFor(logging.DEBUG)):
                    return False
                active, current = _live_adapter(Platform.TELEGRAM, str(owner))
                if active is not runner or current is not adapter or not verified(params["attempt"], runner):
                    return False
                # Consume before the API call. An ambiguous response is terminal.
                record(".spent")
                if not verified(params["attempt"], runner, consumed=True):
                    return False
                if await _reply(bot, owner, "Private preview. " + destination) is not True:
                    return False
                record(".confirmed")
                _LOG.info("Factory owner reviewed return confirmed")
                return True

            ok = await _dispatch_on_gateway_loop(runner, send, "Factory return unavailable")
            return {"confirmed": ok is True}
        except Exception:
            # Never forward an exception containing API arguments to a session.
            return refused

    ctx.register_rpc("deliver_reviewed", deliver)


def register(ctx):
    rpc = callable(getattr(ctx, "register_rpc", None))
    # The fork can verify the sealed follow-up without a delivery RPC.
    lesson = _lesson_binding()
    invocations = _invocation_summary(lesson)
    released = rpc or lesson is not None
    task_release = _task_release() if released else None
    standalone = _task_release(standalone=True) if released else None

    def current_result():
        return _validated_result(released=True)[:3] if released else _read_result()

    owner, bot_id, destination = current_result()
    review = _owner_review() if released else None
    ready = datetime.now(timezone.utc)
    pending = None
    last_id = 0

    def observe(*, event, **_):
        # This hook precedes authorization. It may only witness the exact raw
        # update. Never override routing, send, or retain the message itself.
        nonlocal pending, last_id
        text = getattr(event, "text", None)
        feedback = is_preview_feedback(text)
        decision = lesson is not None and is_review_preference(text)
        # Invalid named briefs can only select static help, never intake.
        invalid_brief = (not feedback and isinstance(text, str) and len(text) <= 4096
                         and text.startswith("/factory_preview feedback New(")
                         and text.isascii() and text.isprintable() and not text.endswith(" "))
        if not (decision or feedback or invalid_brief or text in PREVIEW_READ_REQUESTS
                or text == "/factory_preview build"):
            return
        try:
            args = text.partition(" ")[2]
            action = args.partition(" ")[0]
            source, raw = event.source, event.raw_message
            bot = _direct_bot(source, owner, bot_id)
            if (bot is None or raw.get_bot() is not bot or raw.business_connection_id is not None
                    or text != raw.text
                    or event.internal is not False
                    or type(raw.message_id) is not int or raw.message_id <= last_id
                    or str(raw.message_id) != source.message_id or event.message_id != source.message_id):
                return
            if decision or invalid_brief:
                if (event.message_type.value != "command" or not fresh_direct_message(raw, ready)
                        or not direct_owner_message(raw, owner)
                        or not any(e.type == "bot_command" and e.offset == 0 and e.length == len("/factory_preview")
                                   for e in raw.entities)):
                    return
                action = "lesson" if decision else "brief_help"
            elif text in PREVIEW_READ_REQUESTS and (event.message_type.value == "text" or action == "result."):
                # Telegram can deliver pasted slash text without a command entity.
                # After normal authorized dispatch this may only show static help.
                if (event.message_type.value not in ("command", "text")
                        or not fresh_direct_message(raw, ready) or not direct_owner_message(raw, owner)):
                    return
                action = "usage"
            elif (event.message_type.value != "command"
                  or not _admits_message(raw, owner, ready, result=action == "result",
                                         named_build=action == "build", feedback=feedback)):
                return
            last_id = raw.message_id
            pending = (weakref.ref(source), time.monotonic() + 30, action, raw.date.timestamp(),
                       hashlib.sha256(args.encode()).digest())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return

    async def dispatch(args, *, source=None, platform=None):
        # Only the normal authorized slash-command path can spend a witness.
        nonlocal pending
        if pending is None or source is None or pending[0]() is not source:
            return
        _, expires, action, sent_at, args_pin = pending
        pending = None
        try:
            if (platform != "telegram" or not isinstance(args, str) or time.monotonic() >= expires
                    or hashlib.sha256(args.encode()).digest() != args_pin
                    or source.message_id != str(last_id)):
                return
            bot = _direct_bot(source, owner, bot_id)
            if bot is None or current_result() != (owner, bot_id, destination):
                return
            # PTB logs complete API parameters and responses at debug level.
            if bot._LOGGER.isEnabledFor(logging.DEBUG):
                _LOG.warning("Factory owner delivery disabled during transport debug logging")
                return
            if action == "brief_help":
                await _reply(bot, owner, (
                    "Request not saved. Use at most 240 characters after feedback, including New(task-name). "
                    "Use English letters, digits, spaces and only these punctuation marks: , . ' ! ? ( ) -"
                ))
                return
            if action == "lesson":
                try:
                    reply = _lesson_reply(lesson, args)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                    reply = "Review status unconfirmed. Check /factory_preview lesson before taking any action."
                await _reply(bot, owner, reply)
                return
            if action == "usage":
                await _reply(bot, owner, _USAGE)
                _LOG.info("Factory owner usage reply confirmed")
                return
            if action == "feedback":
                if args == "feedback":
                    reply = ("Send /factory_preview feedback followed by one short change for this preview "
                             "(up to 240 characters). Use plain English without secrets or personal details. "
                             "Normal chat processing applies. The first request is saved for review. No build starts.")
                elif args.startswith(("feedback New(", "feedback Status(")):
                    try:
                        completed = None
                        if (args.startswith("feedback Status(") and lesson is not None
                                and invocations is not None and _invocation_summary(lesson) == invocations):
                            completed = (lesson[1]["shadow"]["comparison"]["receipt_sha256"], destination)
                        verified = None
                        if args.startswith("feedback Status(") and task_release and task_release == _task_release():
                            verified = task_release
                        preview = None
                        if (args.startswith("feedback Status(") and standalone
                                and standalone == _task_release(standalone=True)):
                            origin = urlsplit(destination)
                            if origin.scheme == "https" and origin.hostname and origin.username is None:
                                preview = (standalone[0], standalone[1],
                                           origin._replace(path=standalone[2], query="", fragment="").geturl())
                        reply = _intake_reply(
                            owner, bot_id, args.partition(" ")[2], last_id, sent_at,
                            dashboard=released, completed=completed, task_release=verified, standalone=preview,
                        )
                    except (OSError, ValueError, KeyError, TypeError, RecursionError):
                        reply = "Task intake unconfirmed. Check status before submitting again."
                elif _feedback_draft(
                    (owner, bot_id, destination), args.partition(" ")[2],
                    **({"released": True} if released else {}),
                ):
                    reply = "Change request saved for review. No build started."
                else:
                    reply = "A request already exists for this preview. Nothing was replaced."
                await _reply(bot, owner, reply)
                _LOG.info("Factory owner feedback reply confirmed")
                return
            if action == "build":
                status = await _request_build(sent_at)
                if status == "unavailable":
                    await _reply(bot, owner, _UNAVAILABLE)
                    _LOG.info("Factory owner no-offer notice confirmed")
                elif status == "uncertain":
                    await _reply(bot, owner, _UNCERTAIN)
                    _LOG.info("Factory owner reservation uncertainty notice confirmed")
                elif status == "held":
                    await _reply(bot, owner, _CAPACITY_HELD)
                    _LOG.info("Factory owner build capacity hold confirmed")
                elif status == "accepted":
                    await _reply(bot, owner, _RESERVED)
                    _LOG.info("Factory owner build reservation confirmed")
                return
            if action == "":
                reply = ("Private preview. " + destination + "\n\n"
                         "/factory_preview result — open this preview\n"
                         "/factory_preview feedback — suggest a change for review\n\n" + _INTAKE_HELP)
                if review is not None and _owner_review() == review:
                    reply += "\n\n" + review[1]
                if invocations is not None and _invocation_summary(lesson) == invocations:
                    reply += "\n\n" + invocations[1]
                if lesson is not None:
                    reply += "\n\n/factory_preview lesson — review checks and current priority"
                await _reply(bot, owner, reply)
            elif action == "result":
                await _reply(bot, owner, "Private preview. " + destination)
            else:
                return
        except Exception:
            # Dispatch exceptions can fall through to ordinary agent handling.
            # Never log the transport exception or retry an uncertain send.
            _LOG.warning("Factory owner delivery unconfirmed")
            return
        _LOG.info("Factory owner protected delivery confirmed")

    # A command received mid-turn must never steer or interrupt ordinary work.
    # Some busy dispatches bypass the observer and therefore return no result.
    if ctx.register_command(
        "factory_preview", dispatch, description="Open the Factory preview and see commands",
        busy_policy="dispatch",
    ) is None:
        raise RuntimeError("Factory command unavailable.")
    ctx.register_hook("pre_gateway_dispatch", observe)
    if rpc:
        policy_pin = hashlib.sha256(_private_bytes(Path(__file__).with_name("result.json"), mode=0o400)).hexdigest()
        if policy_pin in (_FIRST_RESULT, _FOLLOW_UP_RESULT):
            _register_return(ctx, (owner, bot_id, destination), policy_pin)
