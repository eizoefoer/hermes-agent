"""Synthetic account metadata only. No active login or remote model required."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
import json
import sys
from threading import Barrier

import pytest

from hermes_cli.factory_pro100 import LocalPro100
from hermes_cli.private_preview import _reserve_planned_build
from tests.cli.test_factory_budget import NOW


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="local offers require Linux reservations")


@pytest.fixture
def builds(tmp_path):
    state = tmp_path / "builds"
    state.mkdir(mode=0o700)
    return state


def _reading():
    primary = dict(windowDurationMins=10080, usedPercent=4, resetsAt=int(NOW.timestamp()) + 3600)
    bucket = dict(limitId="codex", limitName=None, normalModelSlug=None, planType="prolite",
                  primary=primary, secondary=None, individualLimit=None, rateLimitReachedType=None,
                  spendControlReached=False)
    return (dict(account=dict(type="chatgpt", planType="prolite")),
            dict(accountId="fixture", ordinaryUsageAllowed=True,
                 rateLimits=bucket, rateLimitsByLimitId={"codex": bucket}))


def _policy(state, read=_reading):
    return LocalPro100(state, sha256(b"fixture").hexdigest(), "a" * 64, read)


@pytest.mark.parametrize("field,value", [
    ("accountId", None), ("accountId", "different"), ("ordinaryUsageAllowed", False),
    ("ordinaryUsageAllowed", None), ("ordinaryUsageAllowed", 1), ("planType", "plus"),
    ("normalModelSlug", "unknown"), ("rateLimitReachedType", "unknown"),
    ("individualLimit", {}), ("spendControlReached", None), ("spendControlReached", True),
    ("secondary", {}), ("windowDurationMins", 300), ("usedPercent", True),
    ("resetsAt", int(NOW.timestamp())), ("rateLimitsByLimitId", {}),
])
def test_pro100_denials_never_reserve(builds, field, value):
    account, usage = _reading()
    bucket = usage["rateLimits"]
    target = usage if field in usage else bucket if field in bucket else bucket["primary"]
    target[field] = value
    policy = _policy(builds, lambda: (account, usage))
    with pytest.raises(ValueError):
        with policy.reserve(builds, "b" * 64, lambda: NOW):
            pytest.fail("unexpected reservation")
    assert not list(builds.iterdir())


def test_pro100_requires_direct_timely_read_and_fixed_local_route(builds):
    policy = _policy(builds)
    for state, image, units, raw in [
        (builds / "other", policy.image_sha256, None, None),
        (builds, "b" * 64, None, None),
        (builds, policy.image_sha256, ("one", "two"), None),
        (builds, policy.image_sha256, None, b"{}"),
    ]:
        with pytest.raises(ValueError):
            policy.validate_route(state, image, units, raw, None, None)
    times = iter([NOW, NOW + timedelta(seconds=11)])
    with pytest.raises(ValueError):
        policy.observe(lambda: next(times))
    clock = [NOW]
    with policy.reserve(builds, "b" * 64, lambda: clock[0]) as (_, _, valid):
        assert valid()
        clock[0] += timedelta(seconds=11)
        assert not valid()


def test_pro100_one_weekly_claim_for_distinct_concurrent_briefs(builds):
    policy = _policy(builds)
    start = Barrier(2)

    def reserve(key):
        start.wait(timeout=5)
        try:
            with policy.reserve(builds, key, lambda: NOW) as (budget, now, _):
                return _reserve_planned_build(builds, key, plan_pin="c" * 64, budget=budget,
                                              now=now, admission_left=None)[0]
        except (BlockingIOError, ValueError):
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ["a" * 64, "b" * 64])) == [False, True]
    claim, = builds.glob("*/capacity.json")
    assert json.loads(claim.read_bytes())["budget"]["decision"] == "ready"
    fresh = _reading()
    fresh[1]["rateLimits"]["primary"]["resetsAt"] += 1
    with pytest.raises(ValueError):
        with _policy(builds, lambda: fresh).reserve(builds, "d" * 64, lambda: NOW):
            pytest.fail("minor reset drift must not restore spent capacity")
    assert list(builds.glob("*/capacity.json")) == [claim]


def test_pro100_blocks_jitter_even_after_crossing_old_reset(builds):
    policy = _policy(builds)
    prior, _ = policy.observe(lambda: NOW)
    reset = prior["next_reset_at"]
    entered = NOW + timedelta(hours=1, milliseconds=100)
    fresh = _reading()
    fresh[1]["rateLimits"]["primary"]["resetsAt"] = reset + 1
    next_policy = _policy(builds, lambda: fresh)
    _reserve_planned_build(builds, "b" * 64, plan_pin="c" * 64, budget=prior,
                           now=NOW, admission_left=None)
    with pytest.raises(ValueError):
        with next_policy.reserve(builds, "d" * 64, lambda: entered):
            pytest.fail("accepted near-identical rolling reset")


def test_pro100_rechecks_monotonic_deadline_before_publication(builds, monkeypatch):
    from hermes_cli import factory_pro100

    elapsed = [0]
    monkeypatch.setattr(factory_pro100.time, "monotonic", lambda: elapsed[0])
    with _policy(builds).reserve(builds, "a" * 64, lambda: NOW) as (_, _, valid):
        assert valid()
        elapsed[0] = 11
        assert not valid()


def test_pro100_requires_budgeted_root_before_offer(builds):
    unmetered = builds / ("a" * 64) / "generated"
    unmetered.mkdir(mode=0o700, parents=True)
    with pytest.raises(ValueError, match="budgeted builds root"):
        with _policy(builds).reserve(builds, "b" * 64, lambda: NOW):
            pytest.fail("mixed accounting roots")
    assert unmetered.is_dir()


def test_pro100_reviewed_follow_up_claim_is_exact_and_spent(builds, monkeypatch):
    from hermes_cli import factory_pro100, private_preview
    from hermes_cli.factory_review import _encode

    reading = _reading()
    primary = reading[1]["rateLimits"]["primary"]
    policy = _policy(builds, lambda: reading)
    monkeypatch.setattr(private_preview, "_budget_now", lambda: NOW)
    parent, parent_plan, child, child_plan, review, third, third_plan = (
        char * 64 for char in "bcdef01"
    )
    with policy.reserve(builds, parent, private_preview._budget_now) as (budget, now, _):
        accepted, parent_pin = _reserve_planned_build(
            builds, parent, plan_pin=parent_plan, budget=budget, now=now, admission_left=None,
        )
    assert accepted
    parent_record = builds / parent / "capacity.json"
    assert parent_pin == sha256(parent_record.read_bytes()).hexdigest()

    def pin_follow_up(brief, plan):
        root = builds.stat()
        scope = dict(scope="one-local-follow-up-v1", root=str(builds),
                     directory=[root.st_dev, root.st_ino], account_sha256=policy.account_sha256,
                     local_image_sha256=policy.image_sha256, resets_at=budget["next_reset_at"],
                     parent_brief=parent, parent_claim_sha256=parent_pin, brief=brief, plan=plan,
                     review_sha256=review)
        monkeypatch.setattr(factory_pro100, "_APPROVED_FOLLOW_UP", sha256(_encode(scope)).hexdigest())

    def claim(brief=child, plan=child_plan, review_pin=review, admission_left=lambda: True):
        return policy.claim_reviewed_follow_up(
            builds, parent_brief=parent, brief=brief, plan=plan, review_sha256=review_pin,
            admission_left=admission_left,
        )

    assert factory_pro100._APPROVED_FOLLOW_UP is None
    with pytest.raises(ValueError):
        claim()
    pin_follow_up(child, child_plan)
    for mismatch in ({"brief": third}, {"plan": third_plan}, {"review_pin": third}):
        with pytest.raises(ValueError):
            claim(**mismatch)
    for used in (75, 80, 100):
        primary["usedPercent"] = used
        with pytest.raises(ValueError):
            claim()
    primary["usedPercent"] = 4
    primary["resetsAt"] += 1
    with pytest.raises(ValueError):
        claim()
    primary["resetsAt"] -= 1
    with pytest.raises(ValueError):
        claim(admission_left=lambda: False)

    def expired():
        raise TimeoutError("build admission expired")

    with pytest.raises(TimeoutError, match="build admission expired"):
        claim(admission_left=expired)
    assert set(builds.iterdir()) == {parent_record.parent}

    def overlapping_claim():
        with pytest.raises(BlockingIOError):
            claim()
        return True

    child_pin = claim(admission_left=overlapping_claim)
    assert parent_pin == sha256(parent_record.read_bytes()).hexdigest()
    child_record = builds / child / "capacity.json"
    assert child_pin == sha256(child_record.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        claim()
    pin_follow_up(third, third_plan)
    with pytest.raises(ValueError):
        claim(brief=third, plan=third_plan)
    assert set(builds.glob("*/capacity.json")) == {parent_record, child_record}
