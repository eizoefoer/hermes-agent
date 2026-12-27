"""Offline coverage of the foreground receiver using synthetic local peers."""

import json
import os
import socket
import stat
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import local
from unittest.mock import Mock

import pytest

from hermes_cli import private_preview
from hermes_cli.private_preview import serve_planned_build
from tests.cli.test_factory_budget import NOW, pinned, receipt
from tests.cli.test_factory_build_capacity import ACCOUNT, RECOVERED_AT, RESET_AT
from tests.gateway.test_factory_owner_build import frozen_build


pytestmark = pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED") or not hasattr(os, "O_TMPFILE"),
    reason="requires Linux local peer credentials and anonymous files",
)


@pytest.fixture
def directory():
    # The AF_UNIX pathname must fit even when the pytest state path is long.
    with tempfile.TemporaryDirectory(prefix="hfb-", dir="/tmp") as directory:
        yield Path(directory).resolve()


@pytest.fixture
def receiver_clock(monkeypatch):
    clock = local()
    wall_time = time.time
    start = NOW.timestamp()

    def initialize():
        clock.now = start

    def now():
        return clock.now if hasattr(clock, "now") else wall_time()

    def expire():
        assert clock.now == start
        clock.now = start + 5

    monkeypatch.setattr(time, "time", now)
    with ThreadPoolExecutor(1, initializer=initialize) as executor:
        yield executor, Mock(side_effect=expire)


def _serve(directory, frozen_build, build, *, gateway_pid=None, timeout=5, **options):
    state, brief, plan, pin = frozen_build
    return serve_planned_build(
        directory, state, gateway_pid=os.getpid() if gateway_pid is None else gateway_pid,
        brief=brief, plan=plan, plan_sha256=pin, build=build, timeout=timeout, **options,
    )


def _wait_for_offer(directory, operation):
    marker = directory / "offer"
    deadline = time.monotonic() + 3
    while not marker.is_file():
        if operation.done():
            operation.result()
        assert time.monotonic() < deadline, "receiver did not offer admission"
        time.sleep(0.01)
    return marker


def _connect(client, directory):
    client.settimeout(5)
    client.connect(str(directory / "request.sock"))


def _request_build(directory, operation, pin, status):
    expected = b"" if status is None else f"{status} {pin}\n".encode("ascii")
    _wait_for_offer(directory, operation)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        _connect(client, directory)
        client.sendall(f"build {pin}\n".encode("ascii"))
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as response:
            assert response.read() == expected


def test_one_offer(directory, frozen_build):
    state, brief, _, pin = frozen_build
    reservation = state / sha256(brief).hexdigest()

    def verify_build(approved):
        assert approved == brief
        assert reservation.is_dir()
        assert list(directory.iterdir()) == []

    build = Mock(side_effect=verify_build)
    for expected, reply in [(True, b"accepted"), (False, b"reserved")]:
        with ThreadPoolExecutor(1) as executor, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            operation = executor.submit(_serve, directory, frozen_build, build)
            marker = _wait_for_offer(directory, operation)
            assert stat.S_IMODE(marker.stat().st_mode) == 0o400
            request = (directory / "request.sock").lstat()
            assert stat.S_ISSOCK(request.st_mode)
            assert stat.S_IMODE(request.st_mode) == 0o600
            data = marker.read_bytes()
            _, operator_pid, gateway_pid, created, expires = data.decode("ascii").split(" ")
            assert operator_pid == gateway_pid == str(os.getpid())
            assert int(created) <= int(time.time()) < int(expires)
            assert int(expires) - int(created) == 5
            assert data == f"{pin} {operator_pid} {gateway_pid} {created} {int(expires)}\n".encode("ascii")
            _connect(client, directory)
            client.sendall(f"build {pin}\n".encode("ascii"))
            client.shutdown(socket.SHUT_WR)
            with client.makefile("rb") as response:
                assert response.read() == reply + b" " + pin.encode("ascii") + b"\n"
            assert operation.result(timeout=5) is expected
        assert list(directory.iterdir()) == []
    build.assert_called_once_with(brief)


def test_wrong_pid(directory, frozen_build):
    state, _, _, _ = frozen_build
    build = Mock()
    with ThreadPoolExecutor(1) as executor, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        operation = executor.submit(_serve, directory, frozen_build, build, gateway_pid=os.getpid() + 1)
        _wait_for_offer(directory, operation)
        _connect(client, directory)
        assert client.recv(1) == b""
        with pytest.raises(PermissionError, match="unexpected private gateway peer"):
            operation.result(timeout=5)
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()


def test_expiry_before_eof(directory, frozen_build):
    state, _, _, pin = frozen_build
    build = Mock()
    with ThreadPoolExecutor(1) as executor, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        operation = executor.submit(_serve, directory, frozen_build, build)
        offer = _wait_for_offer(directory, operation)
        expires = int(offer.read_bytes().split()[-1])
        _connect(client, directory)
        time.sleep(max(0, expires - time.time() - 0.5))
        client.sendall(f"build {pin}\n".encode("ascii"))
        # The exact bytes alone are insufficient without EOF before expiry.
        with pytest.raises(TimeoutError):
            operation.result(timeout=2)
        assert operation.done()
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()


def test_offer_expiring_during_withdrawal_leaves_no_reservation(
    directory, frozen_build, monkeypatch, receiver_clock,
):
    state, _, _, pin = frozen_build
    executor, expire = receiver_clock
    unlink = os.unlink
    offer_directory = directory.stat()

    def expire_after_unlink(name, *, dir_fd=None):
        unlink(name, dir_fd=dir_fd)
        if name == "offer" and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), offer_directory):
            assert list(state.iterdir()) == []
            expire()

    monkeypatch.setattr(os, "unlink", expire_after_unlink)
    build = Mock()
    operation = executor.submit(_serve, directory, frozen_build, build)
    _request_build(directory, operation, pin, None)
    with pytest.raises(TimeoutError, match="build admission expired"):
        operation.result(timeout=5)

    expire.assert_called_once()
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()


@pytest.mark.parametrize("five_hour", [20, 80], ids=["ready", "held"])
def test_offer_expiring_during_receipt_sync_leaves_no_reservation(
    directory, frozen_build, monkeypatch, receiver_clock, five_hour,
):
    state, brief, _, pin = frozen_build
    executor, expire = receiver_clock
    quota, quota_pin = pinned(receipt(account_id=ACCOUNT, five_hour=five_hour))
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    sync = os.fsync

    def expire_after_receipt_sync(fd):
        sync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            receipt_file = Path(os.readlink(f"/proc/self/fd/{fd}"))
            if receipt_file.is_relative_to(state):
                assert not (state / sha256(brief).hexdigest()).exists()
                expire()

    monkeypatch.setattr(os, "fsync", expire_after_receipt_sync)
    build = Mock()
    operation = executor.submit(
        _serve, directory, frozen_build, build, quota=quota, quota_sha256=quota_pin,
    )
    _request_build(directory, operation, pin, None)
    with pytest.raises(TimeoutError, match="build admission expired"):
        operation.result(timeout=5)

    expire.assert_called_once()
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()


def test_offer_expiring_after_publication_preserves_acceptance(
    directory, frozen_build, monkeypatch, receiver_clock,
):
    state, brief, _, pin = frozen_build
    executor, expire = receiver_clock
    capacity = state / sha256(brief).hexdigest() / "capacity.json"
    quota, quota_pin = pinned(receipt(account_id=ACCOUNT))
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    state_directory = state.stat()
    sync = os.fsync

    def expire_after_parent_sync(fd):
        sync(fd)
        if os.path.samestat(os.fstat(fd), state_directory):
            assert capacity.is_file()
            expire()

    monkeypatch.setattr(os, "fsync", expire_after_parent_sync)
    build = Mock()
    operation = executor.submit(
        _serve, directory, frozen_build, build, quota=quota, quota_sha256=quota_pin,
    )
    _request_build(directory, operation, pin, "accepted")
    assert operation.result(timeout=5) is True

    expire.assert_called_once()
    assert json.loads(capacity.read_bytes())["phase"] == "claimed"
    assert list(directory.iterdir()) == []
    build.assert_called_once_with(brief)


def test_replaced_offer(directory, frozen_build):
    state, _, _, pin = frozen_build
    build = Mock()
    with ThreadPoolExecutor(1) as executor, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        operation = executor.submit(_serve, directory, frozen_build, build)
        marker = _wait_for_offer(directory, operation)
        marker.unlink()
        marker.write_bytes(b"replacement")
        _connect(client, directory)
        client.sendall(f"build {pin}\n".encode("ascii"))
        client.shutdown(socket.SHUT_WR)
        with pytest.raises(PermissionError, match="private offer directory or entry changed"):
            operation.result(timeout=5)
    assert list(directory.iterdir()) == [marker]
    assert marker.read_bytes() == b"replacement"
    assert list(state.iterdir()) == []
    build.assert_not_called()


@pytest.mark.parametrize("invalid", ["brief", "pin", "pid", "short", "long", "mode"])
def test_invalid_preflight(directory, frozen_build, invalid):
    state, brief, plan, pin = frozen_build
    gateway_pid = os.getpid()
    timeout = 5
    if invalid == "brief":
        brief += b"\n"
    elif invalid == "pin":
        pin = "a" * 64
    elif invalid == "pid":
        gateway_pid = 0
    elif invalid == "short":
        timeout = 4
    elif invalid == "long":
        timeout = 901
    else:
        directory.chmod(0o755)
    build = Mock()
    with pytest.raises(PermissionError if invalid == "mode" else ValueError):
        serve_planned_build(
            directory, state, gateway_pid=gateway_pid, timeout=timeout,
            brief=brief, plan=plan, plan_sha256=pin, build=build,
        )
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()


@pytest.mark.parametrize("name", ["offer", "request.sock"])
def test_existing_entry(directory, frozen_build, name):
    state, _, _, _ = frozen_build
    existing = directory / name
    existing.symlink_to("untouched")
    build = Mock()
    with pytest.raises(OSError):
        _serve(directory, frozen_build, build)
    assert list(directory.iterdir()) == [existing]
    assert os.readlink(existing) == "untouched"
    assert list(state.iterdir()) == []
    build.assert_not_called()


@pytest.mark.parametrize("outcome", ["recovered", "wrong-pin", "cancelled", "timeout", "expired-during-write"])
def test_held_offer_waits_for_operator_evidence(directory, frozen_build, monkeypatch, outcome):
    state, brief, _, pin = frozen_build
    capacity = state / sha256(brief).hexdigest() / "capacity.json"
    resumed = capacity.with_name("resume.json")
    quota, quota_pin = pinned(receipt(
        account_id=ACCOUNT, five_hour=80, five_hour_reset=int(RESET_AT.timestamp()),
    ))
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    recovery = Future()
    wait_for_result = recovery.result

    def wait(timeout):
        assert 0 < timeout < 5
        assert list(directory.iterdir()) == []
        assert capacity.is_file()
        return wait_for_result(timeout=0 if outcome == "timeout" else timeout)

    wait_once = Mock(side_effect=wait)
    monkeypatch.setattr(recovery, "result", wait_once)

    def verify_build(approved):
        assert json.loads(resumed.read_bytes())["resumed_from"] == sha256(original).hexdigest()
        assert list(directory.iterdir()) == []

    build = Mock(side_effect=verify_build)
    with ThreadPoolExecutor(1) as executor:
        operation = executor.submit(
            _serve, directory, frozen_build, build,
            quota=quota, quota_sha256=quota_pin, recovery=recovery,
        )
        _request_build(directory, operation, pin, "held")
        assert list(directory.iterdir()) == []
        original = capacity.read_bytes()
        assert json.loads(original)["phase"] == "waiting_for_capacity"
        assert not resumed.exists()
        build.assert_not_called()
        if outcome != "timeout":
            assert not operation.done()

        if outcome == "cancelled":
            assert recovery.cancel()
        elif outcome != "timeout":
            monkeypatch.setattr(private_preview, "_budget_now", lambda: RECOVERED_AT)
            fresh, fresh_pin = pinned(receipt(sample=RECOVERED_AT, account_id=ACCOUNT))
            if outcome == "expired-during-write":
                sync = os.fsync
                wall = time.time

                def delayed_sync(fd):
                    sync(fd)
                    # Expire only the fixture clock after staging the new
                    # receipt, before the exclusive publication of resume.json.
                    monkeypatch.setattr(time, "time", lambda: wall() + 6)

                monkeypatch.setattr(os, "fsync", delayed_sync)
            recovery.set_result((fresh, "0" * 64 if outcome == "wrong-pin" else fresh_pin))

        if outcome == "wrong-pin":
            with pytest.raises(ValueError):
                operation.result(timeout=5)
        else:
            assert operation.result(timeout=5) is (True if outcome == "recovered" else None)

    wait_once.assert_called_once()
    assert capacity.read_bytes() == original
    assert not list(capacity.parent.glob(".review-*"))
    if outcome == "recovered":
        build.assert_called_once_with(brief)
    else:
        assert not resumed.exists()
        build.assert_not_called()


def test_ready_and_duplicate_do_not_wait_for_recovery(directory, frozen_build, monkeypatch):
    state, brief, _, pin = frozen_build
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    recovery = Future()
    wait = Mock(wraps=recovery.result)
    monkeypatch.setattr(recovery, "result", wait)
    build = Mock()

    for status, expected, five_hour in [("accepted", True, 20), ("reserved", False, 80)]:
        quota, quota_pin = pinned(receipt(account_id=ACCOUNT, five_hour=five_hour))
        with ThreadPoolExecutor(1) as executor:
            operation = executor.submit(
                _serve, directory, frozen_build, build,
                quota=quota, quota_sha256=quota_pin, recovery=recovery,
            )
            _request_build(directory, operation, pin, status)
            assert operation.result(timeout=5) is expected

    wait.assert_not_called()
    assert not recovery.done()
    assert list(directory.iterdir()) == []
    assert not (state / sha256(brief).hexdigest() / "resume.json").exists()
    build.assert_called_once_with(brief)


def test_recovery_without_quota_fails_before_offer(directory, frozen_build):
    state, _, _, _ = frozen_build
    build = Mock()
    with pytest.raises(ValueError):
        _serve(directory, frozen_build, build, recovery=Future())
    assert list(directory.iterdir()) == list(state.iterdir()) == []
    build.assert_not_called()
