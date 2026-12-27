"""Offline coverage of the foreground receiver using synthetic local peers."""

import os
import socket
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from hermes_cli.private_preview import serve_planned_build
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


def _serve(directory, frozen_build, build, *, gateway_pid=None, timeout=5):
    state, brief, plan, pin = frozen_build
    return serve_planned_build(
        directory, state, gateway_pid=os.getpid() if gateway_pid is None else gateway_pid,
        brief=brief, plan=plan, plan_sha256=pin, build=build, timeout=timeout,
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
