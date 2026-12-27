"""Exercise the local build handoff with synthetic plans and quota receipts."""

import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from shutil import copy2
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from hermes_cli import factory_review, private_preview
from tests.cli.test_factory_budget import NOW, pinned, receipt
from tests.gateway.test_factory_owner_build import frozen_build


pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="quota-bound reservations require Linux renameat2",
)


ACCOUNT = "synthetic-plus-account"
RESET_AT = NOW + timedelta(minutes=1)
RECOVERED_AT = NOW + timedelta(minutes=2)
REJECTED_RESUME = (ValueError, FileExistsError, BlockingIOError)


def _deliver(state, *, plan_sha256, **kwargs):
    client, peer = socket.socketpair()
    with client, peer:
        client.settimeout(5)
        client.sendall(f"build {plan_sha256}\n".encode("ascii"))
        client.shutdown(socket.SHUT_WR)
        result = private_preview.deliver_planned_build(
            peer, state, plan_sha256=plan_sha256, **kwargs,
        )
        with client.makefile("rb") as incoming:
            return result, incoming.read()


@pytest.fixture
def build_inputs(frozen_build, monkeypatch):
    state, brief, plan, plan_sha256 = frozen_build
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    return state, dict(brief=brief, plan=plan, plan_sha256=plan_sha256, build=Mock())


@pytest.fixture
def held_build(build_inputs, monkeypatch):
    state, inputs = build_inputs
    previous = receipt(
        account_id=ACCOUNT, five_hour=80, five_hour_reset=int(RESET_AT.timestamp()),
    )
    previous["model"] = "synthetic-untrusted-model"
    previous["live_dispatch_authorized"] = True
    previous_quota, previous_pin = pinned(previous)
    result, reply = _deliver(state, **inputs, quota=previous_quota, quota_sha256=previous_pin)
    assert (result, reply) == (None, f"held {inputs['plan_sha256']}\n".encode("ascii"))
    inputs["build"].assert_not_called()

    capacity = state / sha256(inputs["brief"]).hexdigest() / "capacity.json"
    record = capacity.read_bytes()
    assert json.loads(record)["live_dispatch_authorized"] is False
    assert b"synthetic-untrusted-model" not in record
    assert ACCOUNT.encode("ascii") not in record
    assert previous_quota not in record
    quota, quota_sha256 = pinned(receipt(sample=RECOVERED_AT, account_id=ACCOUNT))
    monkeypatch.setattr(private_preview, "_budget_now", lambda: RECOVERED_AT)
    return state, capacity, dict(
        **inputs, expect_sha256=sha256(record).hexdigest(), previous_quota=previous_quota,
        quota=quota, quota_sha256=quota_sha256,
    )


def test_hold_consumes_the_normal_admission_even_without_quota_on_retry(held_build):
    state, capacity, inputs = held_build
    record = capacity.read_bytes()
    retry = {name: inputs[name] for name in ("brief", "plan", "plan_sha256", "build")}
    assert _deliver(state, **retry) == (False, f"reserved {inputs['plan_sha256']}\n".encode("ascii"))
    assert list(state.iterdir()) == [capacity.parent]
    assert not capacity.with_name("resume.json").exists()
    assert capacity.read_bytes() == record
    inputs["build"].assert_not_called()


def test_ready_capacity_allows_one_normal_build(build_inputs):
    state, inputs = build_inputs
    quota, quota_sha256 = pinned(receipt(account_id=ACCOUNT))
    assert _deliver(state, **inputs, quota=quota, quota_sha256=quota_sha256) == (
        True, f"accepted {inputs['plan_sha256']}\n".encode("ascii"),
    )
    assert _deliver(state, **inputs) == (False, f"reserved {inputs['plan_sha256']}\n".encode("ascii"))
    inputs["build"].assert_called_once_with(inputs["brief"])


def test_interruption_after_publish_preserves_held_receipt(build_inputs, monkeypatch):
    import ctypes

    state, inputs = build_inputs
    slot = state / sha256(inputs["brief"]).hexdigest()
    quota, pin = pinned(receipt(account_id=ACCOUNT, five_hour=80))
    rename = ctypes.CDLL(None, use_errno=True).renameat2

    def interrupted(*args):
        assert rename(*args) == 0
        raise InterruptedError("after publication")

    library = Mock()
    library.renameat2.side_effect = interrupted
    with monkeypatch.context() as patch:
        patch.setattr(ctypes, "CDLL", Mock(return_value=library))
        with pytest.raises(InterruptedError, match="after publication"):
            _deliver(state, **inputs, quota=quota, quota_sha256=pin)
    saved = json.loads((slot / "capacity.json").read_bytes())
    assert saved["phase"] == "waiting_for_capacity"
    assert saved["budget"]["receipt_sha256"] == pin
    assert _deliver(state, **inputs)[0] is False
    inputs["build"].assert_not_called()


def test_initial_hold_save_failure_leaves_the_reservation_available(build_inputs, monkeypatch):
    state, inputs = build_inputs
    plan_pin = inputs["plan_sha256"].encode("ascii")
    quota, quota_sha256 = pinned(receipt(account_id=ACCOUNT, five_hour=80))
    budget = dict(quota=quota, quota_sha256=quota_sha256)
    save_failure = Mock(side_effect=OSError("synthetic hold save failure"))

    with monkeypatch.context() as patch:
        patch.setattr(factory_review, "_save", save_failure)
        with pytest.raises(OSError, match="synthetic hold save failure"):
            _deliver(state, **inputs, **budget)
    save_failure.assert_called_once()
    assert list(state.iterdir()) == []
    inputs["build"].assert_not_called()

    assert _deliver(state, **inputs, **budget) == (None, b"held " + plan_pin + b"\n")
    assert _deliver(state, **inputs) == (False, b"reserved " + plan_pin + b"\n")
    inputs["build"].assert_not_called()


def test_quota_bound_admission_cannot_replace_an_empty_slot_won_by_another_request(
    build_inputs, monkeypatch,
):
    state, inputs = build_inputs
    plan_pin = inputs["plan_sha256"].encode("ascii")
    slot = state / sha256(inputs["brief"]).hexdigest()
    quota, quota_sha256 = pinned(receipt(account_id=ACCOUNT, five_hour=80))
    saving, release = Event(), Event()
    save = factory_review._save

    def pause_save(*args):
        saving.set()
        assert release.wait(5), "The concurrent unbudgeted admission did not finish."
        return save(*args)

    monkeypatch.setattr(factory_review, "_save", pause_save)
    with ThreadPoolExecutor(max_workers=1) as executor:
        hold = executor.submit(_deliver, state, **inputs, quota=quota, quota_sha256=quota_sha256)
        try:
            assert saving.wait(5), "The quota-bound request did not start saving its hold."
            assert _deliver(state, **inputs) == (True, b"accepted " + plan_pin + b"\n")
            original = slot.stat()
            assert list(slot.iterdir()) == []
        finally:
            release.set()
        assert hold.result(timeout=5) == (False, b"reserved " + plan_pin + b"\n")

    assert slot.stat().st_ino == original.st_ino
    assert list(slot.iterdir()) == []
    inputs["build"].assert_called_once_with(inputs["brief"])


@pytest.mark.parametrize("case", ["receipt-only", "pin-only", "wrong-pin", "invalid", "no-account", "stale"])
def test_invalid_quota_fails_before_reservation(build_inputs, case):
    state, inputs = build_inputs
    sample = NOW - timedelta(minutes=16) if case == "stale" else NOW
    account = None if case == "no-account" else ACCOUNT
    quota, pin = pinned(b"invalid" if case == "invalid" else receipt(sample=sample, account_id=account))
    budget = {"quota": quota, "quota_sha256": pin}
    if case == "receipt-only":
        del budget["quota_sha256"]
    elif case == "pin-only":
        del budget["quota"]
    elif case == "wrong-pin":
        budget["quota_sha256"] = "0" * 64

    with pytest.raises(ValueError):
        _deliver(state, **inputs, **budget)
    assert list(state.iterdir()) == []
    inputs["build"].assert_not_called()


@pytest.mark.parametrize("case", ["plan", "previous", "hold-pin", "quota-pin", "other-account", "early-reset"])
def test_resume_requires_exact_held_inputs_and_same_account_rollover(held_build, monkeypatch, case):
    state, capacity, inputs = held_build
    original = capacity.read_bytes()
    if case == "plan":
        inputs["plan"], inputs["plan_sha256"] = pinned(inputs["plan"] + b"\n")
    elif case == "previous":
        inputs["previous_quota"] += b"\n"
    elif case == "hold-pin":
        inputs["expect_sha256"] = "0" * 64
    elif case == "quota-pin":
        inputs["quota_sha256"] = "0" * 64
    elif case == "other-account":
        inputs["quota"], inputs["quota_sha256"] = pinned(
            receipt(sample=RECOVERED_AT, account_id="different-synthetic-account"),
        )
    else:
        early = NOW + timedelta(seconds=30)
        monkeypatch.setattr(private_preview, "_budget_now", lambda: early)
        inputs["quota"], inputs["quota_sha256"] = pinned(receipt(sample=early, account_id=ACCOUNT))

    with pytest.raises(ValueError):
        private_preview.resume_planned_build(state, **inputs)
    assert capacity.read_bytes() == original
    assert not capacity.with_name("resume.json").exists()
    inputs["build"].assert_not_called()


def test_resume_rejects_a_copied_capacity_record_in_another_slot(held_build):
    state, capacity, inputs = held_build
    other_state = state.with_name("other-state")
    other_state.mkdir(mode=0o700)
    other_slot = other_state / capacity.parent.name
    other_slot.mkdir(mode=0o700)
    copied = other_slot / capacity.name
    copy2(capacity, copied)
    assert sha256(copied.read_bytes()).hexdigest() == inputs["expect_sha256"]

    with pytest.raises(REJECTED_RESUME):
        private_preview.resume_planned_build(other_state, **inputs)
    assert not copied.with_name("resume.json").exists()
    assert not capacity.with_name("resume.json").exists()
    inputs["build"].assert_not_called()


def test_resume_commits_before_the_callback_even_when_it_fails(held_build):
    state, capacity, inputs = held_build
    original = capacity.read_bytes()

    def fail_build(approved):
        assert approved == inputs["brief"]
        assert capacity.read_bytes() == original
        record = capacity.with_name("resume.json").read_bytes()
        assert json.loads(record)["live_dispatch_authorized"] is False
        assert ACCOUNT.encode("ascii") not in record
        assert inputs["quota"] not in record
        raise RuntimeError("synthetic callback failure")

    inputs["build"].side_effect = fail_build
    with pytest.raises(RuntimeError, match="synthetic callback failure"):
        private_preview.resume_planned_build(state, **inputs)
    with pytest.raises(REJECTED_RESUME):
        private_preview.resume_planned_build(state, **inputs)
    inputs["build"].assert_called_once_with(inputs["brief"])


def test_racing_resumes_call_the_trusted_callback_once(held_build):
    state, _, inputs = held_build
    starting = Barrier(2, timeout=5)

    def resume():
        starting.wait()
        try:
            return private_preview.resume_planned_build(state, **inputs)
        except REJECTED_RESUME:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(resume)
        second = executor.submit(resume)
        results = (first.result(timeout=5), second.result(timeout=5))
    assert sum(result is True for result in results) == 1
    assert sum(result is None for result in results) == 1
    inputs["build"].assert_called_once_with(inputs["brief"])
