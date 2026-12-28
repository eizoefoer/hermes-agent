"""Synthetic account metadata only. No active login or remote model required."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
import json
from threading import Barrier

import pytest

from hermes_cli.factory_pro100 import LocalPro100
from hermes_cli.private_preview import _reserve_planned_build
from tests.cli.test_factory_budget import NOW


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
def test_pro100_denials_never_reserve(tmp_path, field, value):
    account, usage = _reading()
    bucket = usage["rateLimits"]
    target = usage if field in usage else bucket if field in bucket else bucket["primary"]
    target[field] = value
    policy = _policy(tmp_path, lambda: (account, usage))
    with pytest.raises(ValueError):
        with policy.reserve(tmp_path, "b" * 64, lambda: NOW):
            pytest.fail("unexpected reservation")
    assert not list(tmp_path.iterdir())


def test_pro100_requires_direct_timely_read_and_fixed_local_route(tmp_path):
    policy = _policy(tmp_path)
    for state, image, units, raw in [
        (tmp_path / "other", policy.image_sha256, None, None),
        (tmp_path, "b" * 64, None, None),
        (tmp_path, policy.image_sha256, ("one", "two"), None),
        (tmp_path, policy.image_sha256, None, b"{}"),
    ]:
        with pytest.raises(ValueError):
            policy.validate_route(state, image, units, raw, None, None)
    times = iter([NOW, NOW + timedelta(seconds=11)])
    with pytest.raises(ValueError):
        policy.observe(lambda: next(times))
    clock = [NOW]
    with policy.reserve(tmp_path, "b" * 64, lambda: clock[0]) as (_, _, valid):
        assert valid()
        clock[0] += timedelta(seconds=11)
        assert not valid()


def test_pro100_one_weekly_claim_for_distinct_concurrent_briefs(tmp_path):
    policy = _policy(tmp_path)
    start = Barrier(2)

    def reserve(key):
        start.wait(timeout=5)
        try:
            with policy.reserve(tmp_path, key, lambda: NOW) as (budget, now, _):
                return _reserve_planned_build(tmp_path, key, plan_pin="c" * 64, budget=budget,
                                              now=now, admission_left=None)[0]
        except (BlockingIOError, ValueError):
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ["a" * 64, "b" * 64])) == [False, True]
    claim, = tmp_path.glob("*/capacity.json")
    assert json.loads(claim.read_bytes())["budget"]["decision"] == "ready"
    fresh = _reading()
    fresh[1]["rateLimits"]["primary"]["resetsAt"] += 1
    with pytest.raises(ValueError):
        with _policy(tmp_path, lambda: fresh).reserve(tmp_path, "d" * 64, lambda: NOW):
            pytest.fail("minor reset drift must not restore spent capacity")
    assert list(tmp_path.glob("*/capacity.json")) == [claim]
