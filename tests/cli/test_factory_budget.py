import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest

from hermes_cli.factory_budget import assess_budget


NOW = datetime(2027, 1, 15, 12, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())
FIVE_HOUR_RESET = EPOCH + 3 * 60 * 60
WEEKLY_RESET = EPOCH + 3 * 24 * 60 * 60


def receipt(
    *,
    sample=NOW,
    five_hour=20,
    weekly=20,
    five_hour_reset=FIVE_HOUR_RESET,
    weekly_reset=WEEKLY_RESET,
    explicit=None,
    account_id=None,
):
    return {
        "type": "event_msg",
        "timestamp": sample.isoformat(),
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": "codex",
                "plan_type": "plus",
                "rate_limit_reached_type": explicit,
                "account_id": account_id,
                "primary": {
                    "used_percent": five_hour, "window_minutes": 300, "resets_at": five_hour_reset,
                },
                "secondary": {
                    "used_percent": weekly, "window_minutes": 10080, "resets_at": weekly_reset,
                },
            },
        },
    }


def pinned(row):
    raw = row if isinstance(row, bytes) else json.dumps(row).encode()
    return raw, sha256(raw).hexdigest()


def assess(row, *, previous=None, now=NOW):
    raw, digest = pinned(row)
    if previous is None:
        return assess_budget(raw, expected_sha256=digest, now=now)
    prior, prior_digest = pinned(previous)
    return assess_budget(
        raw, expected_sha256=digest, now=now, previous=prior, previous_sha256=prior_digest,
    )


def assert_status(result, decision, reason, reset=None):
    assert result["decision"] == decision
    assert result["reason"] == reason
    assert result["next_reset_at"] == reset
    assert result["live_dispatch_authorized"] is False


def test_normalizes_healthy_receipt_by_duration_and_projects_only_quota_values():
    local_time = NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    row = receipt(sample=local_time, five_hour=79.5, weekly=74.5, account_id="test-account")
    limits = row["payload"]["rate_limits"]
    limits["primary"], limits["secondary"] = limits["secondary"], limits["primary"]
    result = assess(row)
    assert_status(result, "ready", "capacity_available", FIVE_HOUR_RESET)
    assert result["sample_at"] == NOW.isoformat()
    assert result["windows"] == {
        "five_hour": {"used_percent": 79.5, "window_minutes": 300, "resets_at": FIVE_HOUR_RESET},
        "weekly": {"used_percent": 74.5, "window_minutes": 10080, "resets_at": WEEKLY_RESET},
    }
    assert "test-account" not in json.dumps(result)


@pytest.mark.parametrize(
    ("five_hour", "weekly", "reason", "reset"),
    [
        (80, 0, "quota_reserve", FIVE_HOUR_RESET),
        (0, 75, "quota_reserve", WEEKLY_RESET),
        (100, 0, "quota_exhausted", FIVE_HOUR_RESET),
        (0, 100, "quota_exhausted", WEEKLY_RESET),
        (100, 75, "quota_exhausted", WEEKLY_RESET),
    ],
)
def test_either_window_blocks_ordinary_capacity(five_hour, weekly, reason, reset):
    assert_status(assess(receipt(five_hour=five_hour, weekly=weekly)), "hold", reason, reset)


def test_explicit_limit_overrides_healthy_percentages_without_inferring_reset():
    assert_status(assess(receipt(explicit="codex")), "hold", "explicit_limit")


def test_requires_recent_results_and_unexpired_windows():
    assert_status(
        assess(receipt(sample=NOW - timedelta(seconds=900))),
        "ready", "capacity_available", FIVE_HOUR_RESET,
    )
    assert_status(assess(receipt(sample=NOW - timedelta(seconds=901))), "hold", "stale_sample")
    assert_status(assess(receipt(sample=NOW + timedelta(milliseconds=1))), "hold", "future_sample")
    assert_status(
        assess(receipt(sample=NOW - timedelta(seconds=1), five_hour_reset=EPOCH)),
        "hold", "window_expired",
    )
    assert_status(assess(receipt(), now=NOW.replace(tzinfo=None)), "hold", "invalid_evaluation_time")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("plan_type", "pro"),
        ("limit_id", "another-rate-limit"),
        ("secondary", None),
        ("rate_limit_reached_type", False),
        ("rate_limit_reached_type", " "),
    ],
)
def test_rejects_non_plus_identity_missing_pair_and_malformed_limit(field, value):
    row = receipt()
    row["payload"]["rate_limits"][field] = value
    assert_status(assess(row), "hold", "receipt_invalid")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("window_minutes", 10080),
        ("window_minutes", 300.0),
        ("used_percent", True),
        ("used_percent", "20"),
        ("used_percent", 101),
        ("resets_at", True),
        ("resets_at", EPOCH),
        ("resets_at", EPOCH + 5 * 3600 + 1),
    ],
)
def test_requires_exact_window_lengths_numeric_usage_and_plausible_resets(field, value):
    row = receipt()
    row["payload"]["rate_limits"]["primary"][field] = value
    assert_status(assess(row), "hold", "receipt_invalid")


@pytest.mark.parametrize("replacement", [b"20, \"used_percent\": 100", b"NaN", b"1e999"])
def test_rejects_ambiguous_json_even_with_a_valid_digest(replacement):
    raw, _ = pinned(receipt())
    raw = raw.replace(b'\"used_percent\": 20', b'\"used_percent\": ' + replacement, 1)
    assert_status(assess(raw), "hold", "receipt_invalid")


def test_missing_current_receipt_and_mismatched_pins_are_holds():
    raw, digest = pinned(receipt())
    assert_status(assess_budget(b"", expected_sha256=digest, now=NOW), "hold", "receipt_missing")
    assert_status(
        assess_budget(raw + b"\n", expected_sha256=digest, now=NOW),
        "hold", "receipt_pin_mismatch",
    )
    assert_status(
        assess_budget(raw, expected_sha256=digest, now=NOW, previous_sha256=digest),
        "hold", "previous_pin_mismatch",
    )


def test_recovery_requires_an_earlier_blocking_receipt_and_a_confirmed_rollover():
    previous_at = NOW - timedelta(minutes=10)
    current = receipt(account_id="first")
    prior = receipt(sample=previous_at, five_hour=100, five_hour_reset=EPOCH - 60, account_id="first")
    assert_status(assess(current, previous=prior), "recovered", "quota_recovered", FIVE_HOUR_RESET)
    weekly_prior = receipt(sample=previous_at, weekly=75, weekly_reset=EPOCH - 60, account_id="first")
    assert_status(
        assess(current, previous=weekly_prior), "recovered", "quota_recovered", FIVE_HOUR_RESET,
    )
    assert_status(
        assess(current, previous=receipt(sample=previous_at, account_id="first")),
        "hold", "previous_not_blocked",
    )
    assert_status(assess(current, previous=receipt(five_hour=100)), "hold", "previous_not_earlier")
    early_reset = receipt(
        sample=previous_at, five_hour=100, five_hour_reset=EPOCH + 60, account_id="first",
    )
    assert_status(assess(current, previous=early_reset), "hold", "rollover_unconfirmed")
    assert_status(
        assess(receipt(weekly_reset=WEEKLY_RESET - 60, account_id="first"), previous=prior),
        "hold", "rollover_unconfirmed",
    )


def test_recovery_clears_every_blocker_and_explicit_limit_with_unknown_window():
    previous_at = NOW - timedelta(minutes=10)
    current = receipt(account_id="first")
    prior = receipt(
        sample=previous_at, five_hour=100, five_hour_reset=EPOCH - 60, weekly=75, account_id="first",
    )
    assert_status(assess(current, previous=prior), "hold", "rollover_unconfirmed")
    explicit = receipt(
        sample=previous_at, explicit="codex", five_hour_reset=EPOCH - 60, account_id="first",
    )
    assert_status(assess(current, previous=explicit), "hold", "rollover_unconfirmed")
    explicit["payload"]["rate_limits"]["secondary"]["resets_at"] = EPOCH - 30
    assert_status(
        assess(current, previous=explicit), "recovered", "quota_recovered", FIVE_HOUR_RESET,
    )


def test_missing_account_identity_allows_a_single_sample_but_fails_closed_for_recovery():
    current = receipt()
    prior = receipt(
        sample=NOW - timedelta(minutes=10), five_hour=100, five_hour_reset=EPOCH - 60,
    )
    for row in (current, prior):
        del row["payload"]["rate_limits"]["account_id"]
    assert_status(assess(current), "ready", "capacity_available", FIVE_HOUR_RESET)
    assert_status(assess(current, previous=prior), "hold", "account_identity_missing")


def test_recovery_requires_comparable_supplied_account_identity():
    prior = receipt(
        sample=NOW - timedelta(minutes=10), five_hour=100,
        five_hour_reset=EPOCH - 60, account_id="first",
    )
    for account_id in ("second", None):
        assert_status(
            assess(receipt(account_id=account_id), previous=prior),
            "hold", "previous_identity_mismatch",
        )
    assert_status(
        assess(receipt(account_id="first"), previous=prior),
        "recovered", "quota_recovered", FIVE_HOUR_RESET,
    )
    prior["account_id"] = "conflicting"
    assert_status(
        assess(receipt(account_id="first"), previous=prior), "hold", "previous_receipt_invalid",
    )
