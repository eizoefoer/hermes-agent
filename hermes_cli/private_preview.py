"""Single approved synthetic brief. Run inside the dedicated publisher sandbox."""
import hashlib
import os
import sys
import tempfile
from concurrent.futures import CancelledError, Future
from pathlib import Path


def stage(root, name, page):
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
        out.write(page)
    os.replace(out.name, root / name)
    if (root / name).read_bytes() != page:
        raise ValueError("preview readback failed")


def retain_staged(stream, directory):
    """Trusted parent only. Never forward HTML to the gateway or overwrite a build."""
    header, separator, page = stream.partition(b"\n")
    expected = b"staged 02f6e7ca0e05a86ca2c9eca8d7d1f28da416f2fa717ef7d44dcc2d19c433054c"
    if header != expected or not separator or len(page) != 10564:
        raise ValueError("invalid staged handoff")
    if hashlib.sha256(page).hexdigest() != "4a99dddbff7ae1549cf4d8b1bdcb4f9f17105315dfcdcc7eb45c9b32b1846062":
        raise ValueError("staged page mismatch")
    if (directory.is_symlink() or not directory.is_dir()
            or not hasattr(os, "geteuid") or directory.stat().st_uid != os.geteuid() or directory.stat().st_mode & 0o077):
        raise ValueError("private review directory required")
    target = directory / (expected.split()[1].decode("ascii") + ".html")
    with tempfile.NamedTemporaryFile(dir=directory) as tmp:
        tmp.write(page)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o400)
        os.fsync(tmp.fileno())
        os.link(tmp.name, target)
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if target.read_bytes() != page:
        raise ValueError("retained page mismatch")
    return header + separator


def publish_marks(page):
    if hashlib.sha256(page).hexdigest() != "71f8d56204bf0d825a2e2ddd0336b31163760fe357f1f2433cab27bc77c393a5":
        raise ValueError("unreviewed preview")
    root = Path('/tmp/preview')
    root.mkdir(mode=0o700)
    stage(root, "marks.html", page)


def publish():
    root = Path('/tmp/preview')
    root.mkdir(mode=0o700)
    cards = [(3, 4), (6, 7), (8, 9)]
    body = ''.join(f'<details><summary>{a} × {b}</summary>{a*b}</details>'
                   for a, b in cards)
    page = ("""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Quick recall</title><style>
body{margin:10vh auto;padding:0 6%;max-width:30rem;background:#102139;color:white;font:18px system-ui}
details{background:#213955;border-radius:16px;padding:20px;margin:16px 0;color:#85f4cc;font-size:2rem}
summary{cursor:pointer;color:white;font-size:1.3rem;line-height:48px}
</style><main><h1>Quick recall</h1><p>Tap a card to reveal its answer. Tap again to hide.</p>"""
            + body + '</main></html>').encode()
    stage(root, 'index.html', page)
    print(hashlib.sha256(page).hexdigest())


if __name__ == '__main__':
    if sys.argv[1:] != ['quick-recall']:
        sys.exit('Expected quick-recall')
    publish()


def deliver_review(peer, state, assess, *, guard=None):
    """Supervisor only. Consume the fixed delivery slot before starting the operator."""
    import socket
    try:
        return _deliver_review(peer, state, assess, guard)
    finally:
        # End the one-shot reply even if the supervisor retains the socket
        # while it records an operator failure. Preserve the original error.
        try:
            peer.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _deliver_review(peer, state, assess, guard):
    brief = bytearray()
    while len(brief) <= 4096:
        if guard is not None:
            guard(wait=True)
        part = peer.recv(4097 - len(brief))
        if not part:
            break
        brief.extend(part)
    if hashlib.sha256(brief).hexdigest() != "bc638de0f1386112e9bc94c0dd41a60e2ac8a3641413e0e98931e288ac86c726":
        raise ValueError("unexpected delivery brief")
    if (state.is_symlink() or not state.is_dir() or not hasattr(os, "geteuid") or state.stat().st_uid != os.geteuid()
            or state.stat().st_mode & 0o077):
        raise ValueError("private delivery root required")
    receipt = b"02f6e7ca0e05a86ca2c9eca8d7d1f28da416f2fa717ef7d44dcc2d19c433054c"
    if guard is not None:
        guard(wait=False)
    try:
        (state / receipt.decode("ascii")).mkdir(mode=0o700)
    except FileExistsError:
        peer.sendall(b"reserved " + receipt + b"\n")
        return False
    fd = os.open(state, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        page = assess(bytes(brief))
    except TimeoutError:
        peer.sendall(b"timeout " + receipt + b"\n")
        raise
    reply = retain_staged(b"staged " + receipt + b"\n" + page, state)
    peer.sendall(reply)
    return True


def deliver_points(peer, state, reviewer=None, *, open_reviewer=None, guard=None):
    """Accept an isolated socket or a trusted nonblocking supervisor launcher.

    The launcher returns a connected local socket. Its supervisor owns process
    cleanup after the reply, outside the gateway deadline.
    """
    if (reviewer is None) == (open_reviewer is None):
        raise ValueError("expected exactly one reviewer source")

    def assess(brief):
        import time
        deadline = time.monotonic() + 8
        if open_reviewer is None:
            return exchange(reviewer, brief, deadline)
        # Called only after validation and durable reservation. Pass no user input.
        import socket
        channel = open_reviewer()
        if not isinstance(channel, socket.socket):
            raise ValueError("expected a reviewer socket")
        with channel:
            return exchange(channel, brief, deadline)

    def exchange(reviewer, brief, deadline):
        import socket
        import time
        if reviewer.family != socket.AF_UNIX or reviewer.type != socket.SOCK_STREAM:
            raise ValueError("expected an isolated local reviewer stream")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("review deadline")
        reviewer.settimeout(remaining)
        reviewer.sendall(brief)
        reviewer.shutdown(socket.SHUT_WR)
        data = bytearray()
        while len(data) < 10565:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("review deadline")
            reviewer.settimeout(remaining)
            chunk = reviewer.recv(10565 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        page = bytes(data)
        if time.monotonic() >= deadline or page == b"assessment-timeout\n":
            raise TimeoutError("review deadline")
        if len(page) != 10564:
            raise ValueError("incomplete or excessive reviewer response")
        return page

    if reviewer is None:
        return deliver_review(peer, state, assess)
    with reviewer:
        return deliver_review(peer, state, assess, guard=guard)


def _gateway_command(owner_id):
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError("trusted operator owner required")
    return [sys.executable, "-IB", "-c",
            "import sys; from hermes_cli.gateway import run_private_preview_gateway; "
            "run_private_preview_gateway(owner_id=int(sys.argv[1]))", str(owner_id)]




def _preflight(state, reviewer):
    import socket
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    if (uid is None or not state.is_absolute() or state.resolve(strict=True) != state
            or not state.is_dir() or state.stat().st_uid != uid
            or state.stat().st_mode & 0o077):
        raise ValueError("private delivery root required")
    if uid == 0 or reviewer.family != socket.AF_UNIX or reviewer.type != socket.SOCK_STREAM:
        raise PermissionError("private operator stream required")
    reviewer.getpeername()
    reviewer.set_inheritable(False)
    reviewer.settimeout(5)
    if reviewer.recv(1) != b'R':
        raise RuntimeError("reviewer preflight failed")
    _require_ready(reviewer)


def _require_ready(reviewer):
    import select
    if select.select([reviewer], [], [], 0)[0]:
        raise RuntimeError("reviewer closed or sent unexpected data")


def _relay(peer, state, reviewer):
    import select
    import socket
    import time

    # Finish admission inside the isolated reviewer's 25-second idle window.
    deadline = time.monotonic() + 15

    def guard(*, wait):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("preview admission expired")
        if wait:
            ready, _, _ = select.select([peer, reviewer], [], [], remaining)
            if not ready:
                raise TimeoutError("preview admission expired")
        _require_ready(reviewer)

    guard(wait=True)
    peer.settimeout(1)
    if not peer.recv(1, socket.MSG_PEEK):
        return None
    return deliver_points(peer, state, reviewer=reviewer, guard=guard)


def serve_connected_preview(state, *, gateway, reviewer):
    """Trusted operator only. Consume two independently provisioned streams.

    The isolated gateway owns owner admission. The installer owns both
    processes and their lifetimes. Never accept descriptors from chat.
    """
    import socket
    with gateway, reviewer:
        if (gateway.family != socket.AF_UNIX or gateway.type != socket.SOCK_STREAM
                or os.path.samestat(os.fstat(gateway.fileno()), os.fstat(reviewer.fileno()))):
            raise PermissionError("distinct private gateway stream required")
        gateway.getpeername()
        gateway.set_inheritable(False)
        _preflight(state, reviewer)
        return _relay(gateway, state, reviewer)


def run_connected_preview(state, *, owner_id, reviewer):
    """Foreground launch. Leave ordinary gateway lifetime under operator control."""
    import socket
    import subprocess
    command = _gateway_command(owner_id)
    _preflight(state, reviewer)
    client, peer = socket.socketpair()
    with client, peer:
        gateway = subprocess.Popen(command, stdin=client, close_fds=True)
        client.close()
        with gateway:
            with peer, reviewer:
                outcome = _relay(peer, state, reviewer)
        if gateway.returncode:
            raise RuntimeError("gateway failed")
        return outcome


def _publish_budget_slot(parent, brief_pin, plan_pin, budget, now, *, admission_left, intake_pin=None):
    """Install a complete reservation or leave the brief key untouched."""
    import ctypes
    from contextlib import suppress
    import errno
    import secrets
    from hermes_cli.factory_review import _directory, _encode, _save

    # POSIX rename can replace an empty directory. An empty slot can be a
    # spent legacy reservation, even when its owner does not take a lock.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if sys.platform != "linux" or rename is None:
        raise OSError("budgeted reservations require Linux no-replace rename")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    temporary = ".capacity-" + secrets.token_hex(16)
    os.mkdir(temporary, mode=0o700, dir_fd=parent)
    with _directory(Path(temporary), parent=parent) as slot:
        try:
            record = _capacity_record(slot, brief_pin, plan_pin, budget, now, intake_pin=intake_pin)
            encoded = _encode(record)
            _save(slot, Path("capacity.json"), None, encoded)
            # Flushing the staged receipt may outlast the owner offer.
            if admission_left is not None:
                admission_left()
            if rename(parent, os.fsencode(temporary), parent, brief_pin.encode("ascii"), 1):  # RENAME_NOREPLACE
                error = ctypes.get_errno()
                if error == errno.EEXIST:
                    return False, None
                raise OSError(error, os.strerror(error))
            # Anchor continuation to the bytes we just published. Never
            # derive the expected pin by rereading a mutable state path.
            return True, hashlib.sha256(encoded).hexdigest()
        finally:
            # A raised exception after a successful rename must not unlink a
            # published receipt via the still-open directory descriptor.
            with suppress(FileNotFoundError):
                staging = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
                if os.path.samestat(staging, os.fstat(slot)):
                    with suppress(FileNotFoundError):
                        os.unlink("capacity.json", dir_fd=slot)
                    os.rmdir(temporary, dir_fd=parent)


def _reserve_planned_build(state, brief_pin, *, plan_pin, budget, now, admission_left, intake_pin=None):
    state = Path(state)
    if not state.is_absolute() or state.resolve(strict=True) != state:
        raise ValueError("private delivery root required")
    fd = os.open(state, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not hasattr(os, "geteuid") or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("private delivery root required")
        receipt_pin = None
        if budget is not None:
            accepted, receipt_pin = _publish_budget_slot(
                fd, brief_pin, plan_pin, budget, now, admission_left=admission_left, intake_pin=intake_pin,
            )
        else:
            if admission_left is not None:
                admission_left()
            try:
                os.mkdir(brief_pin, mode=0o700, dir_fd=fd)
                accepted = True
            except FileExistsError:
                accepted = False
        # A concurrent request may have just created an existing slot.
        os.fsync(fd)
        return accepted, receipt_pin
    finally:
        os.close(fd)


def _validate_planned_build(brief, plan, plan_sha256, build):
    from hermes_cli.factory_comparison import digest, document
    from hermes_cli.factory_outcome import _arms

    if (type(brief) is not bytes or not 0 < len(brief) <= 65536
            # Two 32 KiB sources can expand to six JSON bytes per source byte.
            or type(plan) is not bytes or not 0 < len(plan) <= 512 * 1024
            or not callable(build)
            or type(plan_sha256) is not str or digest(plan) != plan_sha256):
        raise ValueError("expected an operator-pinned build")
    planned = document(plan)
    arms = _arms(planned)
    brief_pin = digest(brief)
    budget = planned.get("budget")
    if (any(arm["brief_sha256"] != brief_pin for arm in arms.values())
            or not isinstance(budget, dict) or budget.keys() - {"generation", "output_repair"}
            or type(budget.get("generation")) is not int or budget["generation"] != 2):
        raise ValueError("unexpected brief or generation budget")
    if "output_repair" in budget and (
            type(budget["output_repair"]) is not int or budget["output_repair"] != 1):
        raise ValueError("unexpected output repair budget")
    return brief_pin


def _receive_planned_build(peer, pin, *, admission_left=None):
    import time

    expected = b"build " + pin + b"\n"
    # A preconnected supervisor may open a 15-minute admission window.
    # Both transports limit framing to five seconds once bytes arrive.
    peer.settimeout(910 if admission_left is None else admission_left())
    request = bytearray(peer.recv(len(expected) + 1))
    deadline = time.monotonic() + 5
    while request and len(request) <= len(expected):
        remaining = deadline - time.monotonic()
        if admission_left is not None:
            remaining = min(remaining, admission_left())
        if remaining <= 0:
            raise TimeoutError("build admission expired")
        peer.settimeout(remaining)
        part = peer.recv(len(expected) + 1 - len(request))
        if not part:
            break
        request.extend(part)
    if admission_left is not None:
        admission_left()
    if request != expected:
        raise ValueError("invalid build request")


def _budget_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _build_budget(raw, pin, now):
    """Only a valid, attributable hold may be saved for later recovery."""
    from hermes_cli.factory_budget import assess_budget

    if raw is None and pin is None:
        return None
    if type(raw) is not bytes or len(raw) > 65536:
        raise ValueError("expected a bounded quota receipt")
    decision = assess_budget(raw, expected_sha256=pin, now=now, require_account=True)
    if decision["decision"] == "hold" and decision["reason"] not in {
        "quota_exhausted", "quota_reserve", "explicit_limit",
    }:
        raise ValueError("invalid or stale build quota evidence")
    return dict(decision, receipt_sha256=pin)


def _capacity_record(slot, brief_pin, plan_pin, budget, now, *, intake_pin=None):
    # A copied hold must not create a second place to claim the same work.
    location = os.fstat(slot)
    record = dict(
        reservation=[location.st_dev, location.st_ino],
        brief_sha256=brief_pin, plan_sha256=plan_pin, budget=budget,
        phase="waiting_for_capacity" if budget["decision"] == "hold" else "claimed",
        assessed_at=now.isoformat(), state="review_required", live_dispatch_authorized=False,
    )
    if intake_pin is not None:
        from hermes_cli.factory_outcome import _matches, _SHA256

        if budget["decision"] != "ready" or not _matches(_SHA256, intake_pin):
            raise ValueError("invalid ready intake binding")
        record["intake_receipt_sha256"] = intake_pin
    return record


def _commit_planned_build(
    peer, state, brief, brief_pin, pin, build, quota, quota_sha256, *, admission_left=None,
    join_hold=None, pro100=None,
):
    import socket

    # Reassess at the actual handoff. Evidence may have expired while waiting
    # for the owner. A duplicate cannot opt out of an existing reservation.
    from contextlib import ExitStack

    with ExitStack() as locks:
        if pro100 is None:
            now = _budget_now()
            budget = _build_budget(quota, quota_sha256, now)
            check = admission_left
        else:
            budget, now, current = locks.enter_context(pro100.reserve(state, brief_pin, _budget_now))

            def check():
                if admission_left is not None:
                    admission_left()
                if not current():
                    raise ValueError("local quota read expired")

        if join_hold is not None and budget["decision"] == "hold":
            budget["join_inputs_sha256"] = join_hold[0]
        accepted, receipt_pin = _reserve_planned_build(
            state, brief_pin, plan_pin=pin.decode("ascii"), budget=budget, now=now,
            admission_left=check,
            # Holds already commit to the receipt in join_inputs_sha256.
            intake_pin=(join_hold[2] if join_hold and len(join_hold) == 3 and budget["decision"] == "ready"
                        else None),
        )
    status = b"accepted" if accepted else b"reserved"
    if accepted and budget is not None and budget["decision"] == "hold":
        accepted = None
        status = b"held"
        if join_hold is not None and join_hold[1] is not None:
            # The operator needs this independent pin to resume. Do not
            # announce a hold if recording it failed. The slot stays spent.
            join_hold[1](receipt_pin)
    try:
        peer.settimeout(5)
        peer.sendall(status + b" " + pin + b"\n")
        peer.shutdown(socket.SHUT_WR)
    finally:
        # The durable reservation commits the request. Losing the reply
        # must neither suppress the callback nor permit another attempt.
        if accepted:
            if join_hold is None:
                build(brief)
            else:
                build(brief, claim=("capacity.json", receipt_pin))
    return accepted, receipt_pin


def resume_planned_build(
    state, *, brief: bytes, plan: bytes, plan_sha256: str, build, expect_sha256: str,
    previous_quota: bytes, quota: bytes, quota_sha256: str, _claim_open=None,
    _join_inputs_sha256=None, _pro100=None, _queued=False,
):
    """Continue a held offline reservation once. No new Telegram request.

    As at first admission, the trusted operator supplies the approved callback
    and independently pinned inputs. A receipt never supplies execution authority
    or an executable target. A lost or failed callback still consumes the claim.
    """
    from datetime import datetime
    from hermes_cli.factory_budget import assess_budget
    from hermes_cli.factory_comparison import digest, document, require
    from hermes_cli.factory_review import _directory, _encode, _read, _save

    brief_pin = _validate_planned_build(brief, plan, plan_sha256, build)
    root = Path(state)
    require(root.is_absolute() and root.resolve(strict=True) == root)
    require(type(_queued) is bool and (not _queued or _pro100 is not None))
    if _pro100 is None:
        require(type(quota) is bytes and 0 < len(quota) <= 65536)
        require(type(previous_quota) is bytes and 0 < len(previous_quota) <= 65536)
    else:
        require(quota is previous_quota is quota_sha256 is _claim_open is None and _join_inputs_sha256 is not None)
    uid = getattr(os, "geteuid", None)
    require(uid is not None)
    from contextlib import ExitStack

    with ExitStack() as locks, _directory(root) as parent, _directory(Path(brief_pin), parent=parent) as slot:
        for fd in (parent, slot):
            info = os.fstat(fd)
            require(info.st_uid == uid() and not info.st_mode & 0o077)
        # Only an untouched hold can transfer. The exclusive publication below
        # also covers concurrent resumes that both reached this read.
        require(os.listdir(slot) == ["capacity.json"])
        raw = _read(Path("capacity.json"), 65536, parent=slot)
        require(digest(raw) == expect_sha256)
        saved = document(raw)
        require(isinstance(saved, dict) and saved.get("phase") == "waiting_for_capacity")
        require(isinstance(saved.get("assessed_at"), str))
        then = datetime.fromisoformat(saved["assessed_at"])
        if _pro100 is not None:
            original = saved["budget"]
            require(original["decision"] == "hold" and original["join_inputs_sha256"] == _join_inputs_sha256)
            require(raw == _encode(_capacity_record(slot, brief_pin, plan_sha256, original, then)))
            from hermes_cli.factory_pro100 import verify_queued_resume

            decision, now, current = locks.enter_context(
                _pro100.reserve(root, brief_pin, _budget_now, held=saved)
            )

            queued = verify_queued_resume(parent, _pro100, brief_pin, saved, now) if _queued else None

            def _claim_open():
                return (queued is None or queued()) and current()

            resumed = _capacity_record(slot, brief_pin, plan_sha256, decision, now)
        else:
            original = _build_budget(previous_quota, digest(previous_quota), then)
            if _join_inputs_sha256 is not None:
                original["join_inputs_sha256"] = _join_inputs_sha256
            require(raw == _encode(_capacity_record(slot, brief_pin, plan_sha256, original, then)))
            now = _budget_now()
            decision = assess_budget(
                quota, expected_sha256=quota_sha256, now=now, require_account=True,
                previous=previous_quota, previous_sha256=original["receipt_sha256"],
            )
            require(decision["decision"] == "recovered" and then < now)
            if _join_inputs_sha256 is not None:
                decision["join_inputs_sha256"] = _join_inputs_sha256
            resumed = _capacity_record(slot, brief_pin, plan_sha256, dict(decision, receipt_sha256=quota_sha256), now)
        resumed["resumed_from"] = expect_sha256
        # Recheck after flushing, immediately before publishing the claim.
        # Once published, expiry must not suppress the callback.
        encoded = _encode(resumed)
        if not _save(slot, Path("resume.json"), None, encoded, can_create=_claim_open):
            return None
    if _join_inputs_sha256 is None:
        build(brief)
    else:
        build(brief, claim=("resume.json", digest(encoded)))
    return True


def deliver_planned_build(
    peer, state, *, brief: bytes, plan: bytes, plan_sha256: str, build,
    quota: bytes | None = None, quota_sha256: str | None = None,
):
    """Admit one offline build on a connected stream from the local supervisor.

    The operator must separately authorize and supply the frozen brief, plan,
    pin, and trusted callback. The callback must recheck the actual plan and
    impact with the planner before dispatching. The reply reports reservation
    only. This function closes the stream. The supervisor owns the callback's
    execution limits. For quota-bound work supply both an independently
    pinned Plus receipt and its SHA-256. The unmetered offline path needs
    neither. Budgeted reservations require Linux no-replace rename.
    Returns True for a build, False for a duplicate, or None for a
    durable hold. Only resume_planned_build can spend that hold.
    """
    import socket

    if (not isinstance(peer, socket.socket) or peer.family != socket.AF_UNIX
            or peer.type != socket.SOCK_STREAM):
        raise ValueError("connected local stream required")
    with peer:
        peer.getpeername()
        brief_pin = _validate_planned_build(brief, plan, plan_sha256, build)
        pin = plan_sha256.encode("ascii")
        _receive_planned_build(peer, pin)
        accepted, _ = _commit_planned_build(peer, state, brief, brief_pin, pin, build, quota, quota_sha256)
        return accepted


def serve_planned_build(
    directory, state, *, gateway_pid: int, brief: bytes, plan: bytes, plan_sha256: str,
    build, timeout: int = 300, quota: bytes | None = None, quota_sha256: str | None = None,
    recovery: Future[tuple[bytes, str]] | None = None,
    _join_hold=None, _pro100=None, _check_intake=None,
):
    """Offer one foreground admission to the operator-verified local gateway PID.

    The operator supplies the private directory, frozen inputs and trusted
    callback. The Linux directory must support an anonymous file so readiness
    can be published atomically without replacing any existing entry.
    See deliver_planned_build for budget inputs and return values.

    For a budgeted offer the supervisor may supply a one-shot future carrying
    the next independently pinned (receipt bytes, SHA-256) observation. Only a
    new hold waits, after closing the gateway connection, within the original
    deadline. On recovery the same callback runs once. Timeout or cancellation
    leaves the hold for explicit resume. Invalid evidence raises without a
    claim. This operation never polls a provider or requests a new sample.
    """
    import socket
    import stat
    import struct
    import time
    from contextlib import ExitStack

    if recovery is not None and (quota is None or not isinstance(recovery, Future)):
        raise ValueError("recovery requires a budgeted offer and a single quota future")
    if type(gateway_pid) is not int or gateway_pid <= 0:
        raise ValueError("expected the verified gateway PID")
    if type(timeout) is not int or not 5 <= timeout <= 900:
        raise ValueError("expected a build admission lifetime of 5 to 900 seconds")
    geteuid = getattr(os, "geteuid", None)
    if (sys.platform != "linux" or geteuid is None or not hasattr(socket, "SO_PEERCRED")
            or not hasattr(os, "O_PATH") or not hasattr(os, "O_TMPFILE")):
        raise OSError("private build admission requires Linux local peer credentials and file handles")
    brief_pin = _validate_planned_build(brief, plan, plan_sha256, build)
    if _pro100 is None:
        _build_budget(quota, quota_sha256, _budget_now())
    else:
        if _join_hold is None or not (quota is quota_sha256 is recovery is None):
            raise ValueError("expected an offline Pro 100 join")
        # Check the entire budgeted state before advertising anything.
        # Release the lock while waiting, then re-read under lock at claim.
        with _pro100.reserve(state, brief_pin, _budget_now):
            pass
    directory = Path(directory)
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("private offer directory required")
    if len(os.fsencode(directory / "request.sock")) >= 108:
        raise ValueError("private offer socket path is too long")
    uid = geteuid()

    with ExitStack() as handles, ExitStack() as withdraw:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        handles.callback(os.close, dir_fd)

        def entry(name):
            return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)

        def require_current(current, owned, mode):
            if (not os.path.samestat(current, owned) or current.st_uid != uid
                    or stat.S_IMODE(current.st_mode) != mode):
                raise PermissionError("private offer directory or entry changed")

        def withdraw_entry(name, owned):
            try:
                if os.path.samestat(entry(name), owned):
                    os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass

        directory_info = os.fstat(dir_fd)
        require_current(directory.lstat(), directory_info, 0o700)
        try:
            entry("offer")
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("private build offer already exists")

        listener = handles.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        # Pin the directory for bind, which has no dir_fd argument.
        listener.bind(f"/proc/self/fd/{dir_fd}/request.sock")
        request_info = entry("request.sock")
        if request_info.st_uid != uid or not stat.S_ISSOCK(request_info.st_mode):
            raise PermissionError("private build socket changed")
        withdraw.callback(withdraw_entry, "request.sock", request_info)
        request_fd = os.open("request.sock", os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd)
        handles.callback(os.close, request_fd)
        if not os.path.samestat(os.fstat(request_fd), request_info):
            raise PermissionError("private build socket changed")
        os.chmod(f"/proc/self/fd/{request_fd}", 0o600)
        listener.listen(1)

        marker_fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o400, dir_fd=dir_fd)
        handles.callback(os.close, marker_fd)
        now = time.time()
        created = int(now)
        expires = created + timeout
        deadline = time.monotonic() + (expires - now)

        def time_left():
            return min(deadline - time.monotonic(), expires - time.time())

        def admission_left():
            remaining = time_left()
            if remaining <= 0:
                raise TimeoutError("build admission expired")
            return remaining

        marker = f"{plan_sha256} {os.getpid()} {gateway_pid} {created} {expires}\n".encode("ascii")
        if os.write(marker_fd, marker) != len(marker):
            raise OSError("incomplete private build offer")
        os.fchmod(marker_fd, 0o400)
        marker_info = os.fstat(marker_fd)
        require_current(directory.lstat(), directory_info, 0o700)
        require_current(entry("request.sock"), request_info, 0o600)
        if marker_info.st_uid != uid or stat.S_IMODE(marker_info.st_mode) != 0o400:
            raise PermissionError("private build offer ownership or permissions changed")
        admission_left()
        # linkat publishes the completed inode and refuses to replace an offer.
        os.link(f"/proc/self/fd/{marker_fd}", "offer", dst_dir_fd=dir_fd, follow_symlinks=True)
        withdraw.callback(withdraw_entry, "offer", marker_info)
        listener.settimeout(admission_left())
        peer, _ = listener.accept()
        with peer:
            listener.close()
            credentials = struct.Struct("=iII")
            pid, peer_uid, _ = credentials.unpack(
                peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
            )
            if pid != gateway_pid or peer_uid != uid:
                raise PermissionError("unexpected private gateway peer")
            pin = plan_sha256.encode("ascii")
            _receive_planned_build(peer, pin, admission_left=admission_left)
            require_current(directory.lstat(), directory_info, 0o700)
            require_current(entry("request.sock"), request_info, 0o600)
            require_current(entry("offer"), marker_info, 0o400)
            withdraw.close()
            if _check_intake is not None:
                _check_intake()
            accepted, hold_pin = _commit_planned_build(
                peer, state, brief, brief_pin, pin, build, quota, quota_sha256,
                admission_left=admission_left, join_hold=_join_hold, pro100=_pro100,
            )

    if accepted is not None or recovery is None:
        return accepted
    try:
        update = recovery.result(timeout=admission_left())
        admission_left()
    except (TimeoutError, CancelledError):
        return None
    if not isinstance(update, tuple) or len(update) != 2:
        raise ValueError("expected one independently pinned quota update")
    fresh, fresh_pin = update
    if _check_intake is not None:
        _check_intake()
    return resume_planned_build(
        state, brief=brief, plan=plan, plan_sha256=plan_sha256, build=build,
        expect_sha256=hold_pin, previous_quota=quota, quota=fresh, quota_sha256=fresh_pin,
        _claim_open=lambda: time_left() > 0,
        _join_inputs_sha256=_join_hold[0] if _join_hold is not None else None,
    )


def _generate_for_join(factory, root, pinned, brief, plan, plan_sha256, task, image_pin):
    """Generate once and check both actual isolated executions before assembly."""
    from hermes_cli import factory_review
    from hermes_cli.factory_comparison import document, require
    from hermes_cli.factory_outcome import verify_local_execution, verify_outcome

    root.mkdir(mode=0o700)
    with (root / "plan").open("xb") as stream:
        stream.write(plan)
        stream.flush()
        os.fsync(stream.fileno())
    generation = root / "generation"
    report = document(factory("generate-local", *pinned, "--plan-sha256", plan_sha256,
                              "--run", generation, data=brief))
    require(report["state"] == "review_required" and report["candidate_executed"] is False
            and report["live_dispatch_authorized"] is False and report["task_id"] == task
            and report["plan_sha256"] == plan_sha256)
    files = {}

    def read(name):
        if name not in files:
            files[name] = factory_review._read(root / name)
        return files[name]

    require(read("generation/brief.json") == brief)
    outcome = verify_outcome(read, plan_sha256=plan_sha256, batch_sha256=report["generation_batch_sha256"])
    factory_review._bind_inspections(read, outcome)
    execution = verify_local_execution(read, outcome, image_pin)
    return outcome, execution


def serve_planned_join(
    directory, state, *, gateway_pid: int, brief: bytes, plan: bytes, plan_sha256: str,
    units: tuple[str, str] | None, expected_tree: str | None, context_sha256: str, factory,
    local_image_sha256: str | None = None, inspect_local=None, lesson_review_sha256: str | None = None,
    timeout: int = 300, quota: bytes | None = None, quota_sha256: str | None = None,
    recovery: Future[tuple[bytes, str]] | None = None,
    on_hold=None, pro100=None, named_intake=None,
):
    """Offer one approved pair, join once and retain its private review.

    The trusted foreground operator binds factory(*args, data=bytes) to its
    isolated offline profile and fixed source repository. It returns stdout
    bytes or raises on failure. No commands, paths or code come from Telegram.
    Supply exact commits and tree, or set both to None and explicitly opt
    into two local function workers with an independently verified image
    digest. The operator must bind that exact offline profile and approve
    both prompts for local container metadata. Supply inspect_local(base, paths)
    returning that profile's LOCAL_IMAGE and tree_entries(root, base, paths).
    To include one direct reviewed lesson, also supply its independent
    review digest. This is an operator input, never a gateway argument.
    The optional pro100 binding is only for the verified network-disabled
    local pair. It reads the account at offer and claim. No hosted fallback.

    For a named intake, pass (prepare_intake_args, receipt_sha256) from
    the trusted operator. Pin the exact prepare-intake stdout including its
    newline. Keep original inputs and private staged files available. This
    requires a budgeted local pair and never grants execution authority.

    Return False for a duplicate, None for a capacity hold, or the persisted
    review. For a budgeted join, retain the worker plan and capacity
    record (also resume.json on recovery) for later Factory status.
    A gateway acknowledgement means reservation only. Even a failed
    worker consumes it. No candidate or selected test is executed here.

    To resume in a later process instead of waiting on a future, provide
    on_hold(pin). Save that independent digest with the operator's trusted
    inputs. Only a new hold invokes it, before acknowledgement. If the
    callback fails, the reservation remains and no hold is acknowledged.
    No approval comes from the digest.
    """
    if pro100 is not None:
        pro100.validate_route(state, local_image_sha256, units, quota, quota_sha256, recovery)
    if on_hold is not None and (not callable(on_hold) or (quota is None and pro100 is None) or recovery is not None):
        raise ValueError("expected a budgeted offer and one recovery mode")

    if named_intake is not None and pro100 is None and (quota is None or quota_sha256 is None):
        raise ValueError("named intake requires a budgeted offer")

    def offer(build, binding, check_intake):
        hold = (binding, on_hold) if quota is not None or pro100 is not None else None
        if named_intake is not None:
            hold = (binding, on_hold, named_intake[1])
        return serve_planned_build(
            directory, state, gateway_pid=gateway_pid, brief=brief, plan=plan, plan_sha256=plan_sha256,
            build=build, timeout=timeout, quota=quota, quota_sha256=quota_sha256, recovery=recovery,
            _join_hold=hold,
            _pro100=pro100, _check_intake=check_intake,
        )

    return _planned_join(state, brief, plan, plan_sha256, units, expected_tree, context_sha256,
                         factory, local_image_sha256, inspect_local, lesson_review_sha256, offer, named_intake)


def resume_planned_join(
    state, *, brief: bytes, plan: bytes, plan_sha256: str,
    units: tuple[str, str] | None, expected_tree: str | None, context_sha256: str, factory,
    expect_sha256: str, previous_quota: bytes | None = None, quota: bytes | None = None,
    quota_sha256: str | None = None, pro100=None, queued: bool = False, named_intake=None,
    local_image_sha256: str | None = None, inspect_local=None, lesson_review_sha256: str | None = None,
):
    """Resume one pre-dispatch join hold without another gateway request.

    The operator must again authorize the trusted offline profile and supply
    the original inputs (including the same independent review pin for a
    guided worker), the on_hold pin and the two quota observations.
    With pro100, supply the original local binding instead of serialized
    quota inputs. For queued=True, also require the sealed release binding
    and its rollover hint. Manual joins retain their original admission path.
    The claim is spent even if a subsequent worker fails.
    """
    if pro100 is not None:
        pro100.validate_route(state, local_image_sha256, units, quota, quota_sha256, previous_quota)

    def resume(build, binding, check_intake):
        return resume_planned_build(
            state, brief=brief, plan=plan, plan_sha256=plan_sha256, build=build,
            expect_sha256=expect_sha256, previous_quota=previous_quota, quota=quota,
            quota_sha256=quota_sha256, _join_inputs_sha256=binding, _pro100=pro100, _queued=queued,
        )

    return _planned_join(state, brief, plan, plan_sha256, units, expected_tree, context_sha256,
                         factory, local_image_sha256, inspect_local, lesson_review_sha256, resume, named_intake)


def _planned_join(state, brief, plan, plan_sha256, units, expected_tree, context_sha256,
                  factory, local_image_sha256, inspect_local, lesson_review_sha256, admit, named_intake):
    from types import SimpleNamespace
    from hermes_cli import factory_review
    from hermes_cli.factory_comparison import digest, document, require
    from hermes_cli.factory_outcome import (
        _GIT_ID, _SHA256, _arms, _git_blob_oid, _join_lesson, _join_path, _join_tests, _matches, _plan_prompt,
    )

    brief_pin = _validate_planned_build(brief, plan, plan_sha256, factory)
    planned = document(plan)
    # Both modes use only the original pair, without a generation retry.
    # Reject incompatible inputs before offering a one-use reservation.
    require("output_repair" not in planned["budget"])
    arms = _arms(planned)
    assignments = {name: [arm["path"]] for name, arm in arms.items()}
    left, right = arms["left"]["path"], arms["right"]["path"]
    require(all(map(_join_path, (left, right))) and "context.json" not in (left, right))
    require(not left.startswith(right + "/") and not right.startswith(left + "/"))
    first = arms["left"]
    require(_matches(_SHA256, context_sha256))
    generate = local_image_sha256 is not None
    if generate:
        require(units is None and expected_tree is None and _matches(_SHA256, local_image_sha256))
        require(callable(inspect_local))
        # The existing reservation binds the complete plan and brief, including
        # the review digest. Recheck the operator's pin even on a held transfer.
        if lesson_review_sha256 is not None:
            _join_lesson(brief, arms, lesson_review_sha256)
        else:
            require(all("reference" not in arm for arm in arms.values()))
        for arm in arms.values():
            source = arm["source"]
            require(arm["path"].endswith(".py") and arm.get("output_format") == "function-v1"
                    and len(_plan_prompt(arm)) <= 1536
                    and "\r" not in source and (not source or source.endswith("\n")))
    else:
        require(inspect_local is None and lesson_review_sha256 is None)
        require(type(units) is tuple and len(units) == 2 and units[0] != units[1])
        require(all(_matches(_GIT_ID, oid) for oid in (*units, expected_tree)))
        require(first["base"] not in units)
    slot = Path(state) / brief_pin
    root = slot / "generated" if generate else slot
    run = root / "join"
    review = slot / "review"
    context = ("--base", first["base"], "--context-path", "context.json",
               "--context-sha256", context_sha256, "--brief-sha256", brief_pin)
    pinned = (*context, "--preview-sha256", first["preview_sha256"])

    intake_pin = None
    if named_intake is not None:
        require(generate and lesson_review_sha256 is None and type(named_intake) is tuple)
        prepared, intake_pin = named_intake
        require(_matches(_SHA256, intake_pin))

    def check_intake():
        receipt = factory_review._prepare_intake(prepared, existing=True)
        require(factory_review._intake_pin(receipt) == intake_pin and receipt["sha256"] == brief_pin
                and receipt["plan_sha256"] == plan_sha256 and receipt["context_sha256"] == context_sha256)

    def check_inputs():
        if named_intake is not None:
            check_intake()
        raw = factory("check-context", *context, data=brief)
        require(digest(raw) == first["preview_sha256"])
        impact = document(raw)
        require(_matches(_SHA256, impact["context_files_sha256"]))
        _join_tests(impact["review_plan"], {left, right})
        require(factory("check-context", *pinned, "--worker-plan", data=brief) == plan)
        if generate:
            image, entries = inspect_local(first["base"], [left, right])
            require(image == "sha256:" + local_image_sha256)
            for arm in arms.values():
                data = arm["source"].encode()
                require(entries.get(arm["path"]) == ("100644", _git_blob_oid(data), data))
        return impact

    # Refuse drift both before advertising the offer and after the wait.
    check_inputs()
    verdict = None

    def join(received, *, claim=None):
        nonlocal verdict
        require(received == brief)
        impact = check_inputs()
        generation = execution = None
        if generate:
            generation, execution = _generate_for_join(
                factory, root, pinned, brief, plan, plan_sha256, first["task_id"], local_image_sha256,
            )
            inputs = ("--from-brief", "--retained-run", root / "generation",
                      "--generation-batch-sha256", generation["batch_sha256"])
        else:
            inputs = ("--units", *units, "--expect-tree", expected_tree)
        options = (*pinned, *inputs, "--context-files-sha256", impact["context_files_sha256"], "--run", run)
        prepared = document(factory("build-join", *options, "--prepare-only", data=brief))
        checkpoint = prepared["checkpoint_sha256"]
        require(prepared["state"] == "awaiting_join" and prepared["live_dispatch_authorized"] is False
                and _matches(_SHA256, checkpoint))
        result = document(factory("build-join", *options, "--resume-sha256", checkpoint, data=brief))
        raw = factory_review._read(run / "result.json")
        require(factory_review._encode(result) == factory_review._encode(document(raw)))
        require(result["checkpoint_sha256"] == checkpoint
                and result["context_files_sha256"] == impact["context_files_sha256"])
        if generate:
            require(result["units"] is None and result["generation_batch_sha256"] == generation["batch_sha256"])
        else:
            require(result["tree"] == expected_tree and result["units"] == list(units))
        require(all(result[key] == first[key] for key in ("task_id", "base", "brief_sha256", "preview_sha256")))
        require(result["assignments"] == assignments)
        require(factory_review._encode(result["review_plan"]) == factory_review._encode(impact["review_plan"]))
        retained = document(factory_review._read(run / "plan.json"))
        require(retained["run"] == str(run) and retained["context_path"] == "context.json"
                and retained["context_sha256"] == context_sha256)
        result_pin = digest(raw)
        patch = factory("read-join", "--run", run, "--result-sha256", result_pin, data=b"")
        require(digest(patch) == result["patch_sha256"])

        # Use the same receipt lock, full worker/patch verifier and readback
        # as 'hermes factory review'. Never accept stdout as a verdict.
        review.mkdir(mode=0o700)
        args = SimpleNamespace(action="review", run=root if generate else run,
                               state_dir=review, join_sha256=result_pin,
                               generation_plan_sha256=plan_sha256 if generate else None,
                               lesson_review_sha256=lesson_review_sha256,
                               manifest_sha256=None, expect_sha256=None, quota=None, quota_sha256=None,
                               previous_quota=None)
        # Use the publication pin from admission, never a hash derived
        # from the slot after workers have had access to it.
        admission = (slot / claim[0], claim[1], plan) if claim is not None else None
        args.intake_receipt_sha256 = intake_pin
        verdict = factory_review.run(args, now=_budget_now(), expected_generation=generation,
                                     admission=admission)
        if generate:
            verdict["local_execution"] = execution

    # The capacity record already binds the brief and the complete plan.
    # Bind the remaining execution inputs so recovery cannot switch modes,
    # substitute another unit or redirect the build to a different tree.
    binding = factory_review._join_inputs_sha256(
        units, expected_tree, context_sha256, local_image_sha256, intake_pin=intake_pin,
    )
    accepted = admit(join, binding, check_intake if named_intake is not None else None)
    if accepted:
        require(verdict is not None)
        return verdict
    return accepted


def replace_named_worker(args, *, intake_sha256, admit, execute):
    """One trusted operator call on a retained execution error. No user-supplied adapter.

    The operator owns the canonical builds root and verifies the failed job,
    sibling inspections, live account, reserve, owner scope and route in admit.
    Admission returns the exact request digest and a freshness check under
    the existing builds lock. The operator holds its foreground lock throughout. Only a qualified public
    prompt and opaque request pin may reach the one-shot transport. The output
    is an inert review handoff, never a successful execution or join receipt.
    """
    from hermes_cli.factory_comparison import require

    require(callable(admit) and callable(execute))
    return _named_replacement(args, intake_sha256=intake_sha256, dispatch=(admit, execute))


def prepare_named_replacement(args, *, intake_sha256):
    """Derive the exact request pin for independent review, without admission."""
    from hermes_cli.factory_comparison import require
    from hermes_cli.factory_outcome import _matches, _SHA256

    require(_matches(_SHA256, intake_sha256))
    return _named_replacement(args, intake_sha256=intake_sha256)


def verify_named_replacement(args, *, replacement_sha256):
    """Reconstruct the sealed review handoff without a transport or a new reservation."""
    from hermes_cli.factory_comparison import require
    from hermes_cli.factory_outcome import _matches, _SHA256

    require(_matches(_SHA256, replacement_sha256))
    return _named_replacement(args, replacement_sha256=replacement_sha256)


def _named_replacement(args, *, intake_sha256=None, dispatch=None, replacement_sha256=None):
    import fcntl
    from hermes_cli import factory_review as review
    from hermes_cli.factory_comparison import digest, document, require, _worker_edit
    from hermes_cli.factory_outcome import _arms, _plan_prompt
    from hermes_cli.factory_pro100 import _POLICY

    verifying = replacement_sha256 is not None
    require(args.failed_builds is not None and (not verifying or dispatch is None))
    receipt = review._prepare_intake(args)
    match = receipt.pop("recovery")
    intake_pin = review._intake_pin(receipt)
    require((verifying or intake_pin == intake_sha256) and match["failure_kind"] == "execution_error")
    root = args.failed_builds.absolute()
    brief = match["brief_sha256"]
    failed, sibling = match["failed_slot"], match["retained_slot"]
    started = Path("named-replacement.started")
    finished = Path("named-replacement.json")

    with review._directory(root) as parent, review._directory(Path(brief), parent=parent) as slot:
        # Exclusive publication is the durable guard. The nonblocking lock also
        # excludes competing recoveries during the final checks and execution.
        fcntl.flock(parent, (fcntl.LOCK_SH if dispatch is None else fcntl.LOCK_EX) | fcntl.LOCK_NB)

        def read(name):
            return review._read(Path(name), parent=slot, private=True)

        def unchanged():
            current = review._prepare_intake(args)
            require(current == dict(receipt, recovery=match)
                    and os.path.samestat(os.fstat(parent), root.lstat())
                    and os.path.samestat(os.fstat(slot), (root / brief).lstat()))
            return True

        def unspent():
            require(not {started.name, finished.name}.intersection(os.listdir(slot)))

        if not verifying:
            unspent()
        claim = read("resume.json" if "resume.json" in os.listdir(slot) else "capacity.json")
        budget = document(claim)["budget"]
        require(digest(claim) == match["claim_sha256"] and budget.get("policy") == _POLICY)
        plan = read("generated/plan")
        require(digest(plan) == match["plan_sha256"])
        arms = _arms(document(plan))
        output = read(f"generated/generation/{sibling}/generation.stdout")
        retained = read("retained-worker.py.txt")
        require(retained == _worker_edit(arms[sibling], output)
                and digest(retained) == match["retained_file_sha256"])
        prompt = _plan_prompt(arms[failed])
        qualification = args.qualification_root.absolute()
        raw = review._read(qualification / "review.json", 65536, private=True)
        require(digest(raw) == args.qualification_review_sha256)
        binding = document(raw)["binding"]
        identity = binding["identity"]
        previous = review._read(qualification / "response.json", private=True)
        require(digest(previous) == binding["transport_sha256"]["response.json"]
                and digest(prompt) == identity["prompt_sha256"]
                and identity["slot"] == failed and identity["task_id"] == match["task_id"])
        request = dict(match, identity=identity, intake_sha256=intake_pin,
                       prompt_sha256=digest(prompt), account_sha256=budget["account_sha256"],
                       max_attempts=1, paid_fallback=False)
        encoded = review._encode(request)
        pin = digest(encoded)
        unchanged()
        if dispatch is None and not verifying:
            unspent()
            return dict(match, intake_sha256=intake_pin, request_sha256=pin)
        if verifying:
            stored = read(finished)
            require(read(started) == encoded and digest(stored) == replacement_sha256)
            data = document(stored)["response"].encode()
        else:
            admit, execute = dispatch
            approval = admit(document(encoded))
            require(type(approval) is tuple and len(approval) == 2 and approval[0] == pin and callable(approval[1]))
            current = approval[1]

            def eligible():
                return unchanged() and current() is True

            require(current() is True)
            require(review._save(slot, started, None, encoded, can_create=eligible, exact_mode=True))
            # Any interruption or ambiguous transport outcome spends the successor.
            require(read(started) == encoded and eligible())
            data = execute(prompt, pin)
        require(type(data) is bytes and 0 < len(data) <= 65536)
        response = document(data)
        expected = dict(phase="replacement", identity=identity, request_sha256=pin)
        require(review._encode(response["binding"]) == review._encode(expected)
                and response["requested_model"] == identity["alternate"]
                and response["route"] == identity["route"] and response["tools"] == []
                and response["provider_allow_fallbacks"] is False
                and response["response_id"] != document(previous)["response_id"])
        choice, = response["choices"]
        candidate = choice["message"]["content"].encode()
        require(0 < len(candidate) <= 16384)
        review._check_alternate_response(response, identity, candidate)
        edit = _worker_edit(arms[failed], candidate)
        files = {arms[failed]["path"]: edit, arms[sibling]["path"]: retained}
        require(len(files) == 2)
        result = dict(match, intake_sha256=intake_pin, request_sha256=pin,
                      provider=identity["provider"], model=identity["alternate"],
                      upstream=identity["upstream"], route=identity["route"],
                      response_sha256=digest(data), candidate_sha256=digest(candidate),
                      files={path: digest(content) for path, content in files.items()})
        package = review._encode(dict(result=result, sources={p: b.decode() for p, b in files.items()},
                                      response=data.decode()))
        require(read(started) == encoded and read("retained-worker.py.txt") == retained)
        if verifying:
            # Compare the entire canonical package, including both edits, rather
            # than trusting a supplied summary or merely hashing stored bytes.
            require(stored == package and unchanged())
        else:
            require(review._save(slot, finished, None, package, can_create=unchanged, exact_mode=True))
        require(read(finished) == package and read(started) == encoded)
        return dict(result, replacement_sha256=digest(package))
