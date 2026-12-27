"""Assess supplied Codex Plus quota evidence for local Factory planning."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
import re


# Durations in minutes and inclusive reserve thresholds for ordinary work.
_WINDOW_POLICY = {"five_hour": (300, 80), "weekly": (10080, 75)}
_WINDOW_NAMES = {minutes: name for name, (minutes, _) in _WINDOW_POLICY.items()}
_MAX_AGE_SECONDS = 15 * 60
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-5][0-9])"
)


@dataclass(frozen=True)
class _Receipt:
    sample_at: datetime
    windows: dict
    explicit_limit: bool
    account_id: str | None

    def blocking_windows(self) -> list[str]:
        if self.explicit_limit:
            # The explicit marker does not reliably identify a quota window.
            return list(_WINDOW_POLICY)
        return [
            name for name, (_, reserve) in _WINDOW_POLICY.items()
            if self.windows[name]["used_percent"] >= reserve
        ]


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


def _parse_receipt(raw: bytes) -> _Receipt:
    row = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_float=_finite_number,
        parse_constant=_finite_number,
    )
    if not isinstance(row, dict) or row.get("type") != "event_msg":
        raise ValueError("expected a Codex event")
    payload = row.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        raise ValueError("expected a Codex token-count event")
    limits = payload.get("rate_limits")
    if (
        not isinstance(limits, dict)
        or limits.get("limit_id") != "codex"
        or limits.get("plan_type") != "plus"
    ):
        raise ValueError("expected Codex Plus quota limits")

    timestamp = row.get("timestamp")
    if not isinstance(timestamp, str) or not _TIMESTAMP.fullmatch(timestamp):
        raise ValueError("expected a timezone-aware receipt timestamp")
    sample_at = datetime.fromisoformat(timestamp).astimezone(timezone.utc)
    sample_epoch = sample_at.timestamp()
    explicit_limit = limits.get("rate_limit_reached_type")
    if explicit_limit is not None and (
        not isinstance(explicit_limit, str)
        or not explicit_limit
        or explicit_limit != explicit_limit.strip()
    ):
        raise ValueError("invalid explicit limit marker")

    account_ids = set()
    for scope in (row, payload, limits):
        account_id = scope.get("account_id")
        if account_id is None:
            continue
        if not isinstance(account_id, str) or not account_id or account_id != account_id.strip():
            raise ValueError("invalid account identity")
        account_ids.add(account_id)
    if len(account_ids) > 1:
        raise ValueError("conflicting account identities")

    windows = {}
    for field in ("primary", "secondary"):
        window = limits.get(field)
        if not isinstance(window, dict):
            raise ValueError("missing quota window")
        minutes = window.get("window_minutes")
        used = window.get("used_percent")
        reset = window.get("resets_at")
        name = _WINDOW_NAMES.get(minutes) if type(minutes) is int else None
        if name is None or name in windows:
            raise ValueError("expected one five-hour and one weekly window")
        if (
            type(used) not in (int, float)
            or not 0 <= used <= 100
            or type(reset) is not int
            or reset <= 0
            or not sample_epoch < reset <= sample_epoch + minutes * 60
        ):
            raise ValueError("invalid quota window values")
        windows[name] = {
            "window_minutes": minutes,
            "used_percent": used,
            "resets_at": reset,
        }
    return _Receipt(sample_at, windows, explicit_limit is not None, next(iter(account_ids), None))


def _matches_pin(raw: bytes | None, digest: str | None) -> bool:
    return isinstance(raw, bytes) and isinstance(digest, str) and sha256(raw).hexdigest() == digest


def _result(
    decision: str, reason: str, receipt: _Receipt | None = None,
    next_reset_at: int | None = None,
) -> dict:
    return {
        "decision": decision,
        "reason": reason,
        "sample_at": receipt.sample_at.isoformat() if receipt else None,
        "windows": receipt.windows if receipt else {},
        "next_reset_at": next_reset_at,
        "live_dispatch_authorized": False,
    }


def assess_budget(
    raw: bytes, *, expected_sha256: str, now: datetime,
    previous: bytes | None = None, previous_sha256: str | None = None,
    require_account: bool = False,
) -> dict:
    """Project pinned observations onto a local hold, ready, or recovered decision.

    The caller supplies the trust in the receipt's first-party custody. A
    matching digest establishes byte identity. Recovery requires matching
    supplied account IDs and describes recovery of the observed Plus windows.
    """
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return _result("hold", "invalid_evaluation_time")
    if raw is None or raw == b"":
        return _result("hold", "receipt_missing")
    if not _matches_pin(raw, expected_sha256):
        return _result("hold", "receipt_pin_mismatch")
    try:
        current = _parse_receipt(raw)
    except (ValueError, OverflowError, RecursionError):
        return _result("hold", "receipt_invalid")

    if require_account and current.account_id is None:
        return _result("hold", "account_identity_missing", current)
    prior = None
    if previous is not None or previous_sha256 is not None:
        if not _matches_pin(previous, previous_sha256):
            return _result("hold", "previous_pin_mismatch", current)
        try:
            prior = _parse_receipt(previous)
        except (ValueError, OverflowError, RecursionError):
            return _result("hold", "previous_receipt_invalid", current)

    age = (now - current.sample_at).total_seconds()
    if age < 0:
        return _result("hold", "future_sample", current)
    if age > _MAX_AGE_SECONDS:
        return _result("hold", "stale_sample", current)
    current_resets = {name: window["resets_at"] for name, window in current.windows.items()}
    if min(current_resets.values()) <= now.timestamp():
        return _result("hold", "window_expired", current)
    if current.explicit_limit:
        return _result("hold", "explicit_limit", current)
    blockers = current.blocking_windows()
    if blockers:
        exhausted = any(current.windows[name]["used_percent"] == 100 for name in blockers)
        return _result(
            "hold", "quota_exhausted" if exhausted else "quota_reserve",
            current, max(current_resets[name] for name in blockers),
        )

    if prior is None:
        return _result("ready", "capacity_available", current, min(current_resets.values()))
    if prior.sample_at >= current.sample_at:
        return _result("hold", "previous_not_earlier", current)
    if prior.account_id != current.account_id:
        return _result("hold", "previous_identity_mismatch", current)
    if current.account_id is None:
        return _result("hold", "account_identity_missing", current)
    previous_blockers = prior.blocking_windows()
    if not previous_blockers:
        return _result("hold", "previous_not_blocked", current)

    # Each blocking window must cross its old deadline and show a new reset.
    # A reset moving backward or advancing early anywhere makes the pair
    # unsuitable for establishing recovery.
    current_epoch = current.sample_at.timestamp()
    for name, new_reset in current_resets.items():
        old_reset = prior.windows[name]["resets_at"]
        if (
            new_reset < old_reset
            or (new_reset > old_reset and current_epoch < old_reset)
            or (name in previous_blockers and new_reset == old_reset)
        ):
            return _result("hold", "rollover_unconfirmed", current)
    return _result("recovered", "quota_recovered", current, min(current_resets.values()))
