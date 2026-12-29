"""Pro 100 admission for the trusted, network-disabled local join only.

An app-server status read is neither a model entitlement nor an included-only
hosted inference switch. Never accept a serialized permission from a caller.
The private operator owns the live reader, account pin, image and builds root.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import time
from typing import Callable

from hermes_cli.factory_budget import _WINDOW_POLICY
from hermes_cli.factory_comparison import digest, document, require


_POLICY = "pro100-local-v1"
# Disabled in this proposal. Only an independently reviewed release may
# pin one complete follow-up binding. No CLI, environment or config setter.
_APPROVED_FOLLOW_UP: str | None = None
_MAX_READ_SECONDS = 10
_MINUTES, _RESERVE = _WINDOW_POLICY["weekly"]


def _pin(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _decision(account, image, window, now, *, resumed=False):
    from hermes_cli.factory_review import _encode

    require(_pin(account) and _pin(image) and now.utcoffset() is not None)
    require(isinstance(window, dict) and window.keys() == {"window_minutes", "used_percent", "resets_at"})
    used, reset = window["used_percent"], window["resets_at"]
    require(type(window["window_minutes"]) is int and window["window_minutes"] == _MINUTES)
    require(type(used) in (int, float) and 0 <= used <= 100)
    require(type(reset) is int and now.timestamp() < reset <= now.timestamp() + _MINUTES * 60)
    hold = used >= _RESERVE
    require(not (hold and resumed))
    reason = "quota_recovered" if resumed else "capacity_available"
    if hold:
        reason = "quota_exhausted" if used == 100 else "quota_reserve"
    row = dict(policy=_POLICY, account_sha256=account, local_image_sha256=image,
               decision="hold" if hold else ("recovered" if resumed else "ready"),
               reason=reason, sample_at=now.isoformat(), windows={"weekly": window},
               next_reset_at=reset, live_dispatch_authorized=False)
    # Pin the private projection. No raw account data, tokens or credit balances.
    return dict(row, receipt_sha256=digest(_encode(row)))


def _next_week(prior, current, now):
    # Reset timestamps are integer seconds. Do not let near-boundary jitter
    # look like a new week, even after crossing the original timestamp.
    old = prior["next_reset_at"]
    require(now.timestamp() >= old and current["next_reset_at"] - old >= _MINUTES * 60 - 1)


def check_record(row, held=None):
    """Reconstruct the local reservation, including the original hold on transfer."""
    from hermes_cli.factory_review import _encode

    budget = row["budget"]
    if "policy" not in budget:
        require("account_sha256" not in budget and "local_image_sha256" not in budget)
        require(held is None or "policy" not in held["budget"])
        return
    now = datetime.fromisoformat(row["assessed_at"])
    expected = _decision(budget["account_sha256"], budget["local_image_sha256"],
                         budget["windows"]["weekly"], now, resumed=held is not None)
    if held is not None:
        check_record(held)
        old = held["budget"]
        require(old["decision"] == "hold" and old["account_sha256"] == expected["account_sha256"]
                and old["local_image_sha256"] == expected["local_image_sha256"]
                and old["join_inputs_sha256"] == budget["join_inputs_sha256"])
        _next_week(old, expected, now)
    if held is not None or expected["decision"] == "hold":
        require(_pin(budget["join_inputs_sha256"]))
        expected["join_inputs_sha256"] = budget["join_inputs_sha256"]
    require(_encode(budget) == _encode(expected))


@dataclass(frozen=True)
class LocalPro100:
    """Use the operator's one fixed, budgeted builds root for all local pairs.

    Preserve legacy work separately. Never select an alternative root to
    clear a reservation. Unmetered histories cannot prove capacity and
    therefore fail preflight before publishing an offer.
    """

    root: Path
    account_sha256: str
    image_sha256: str
    read_usage: Callable

    def validate_route(self, state, image, units, quota, pin, recovery):
        require(self.root == Path(state) and self.root.is_absolute() and self.root.resolve(strict=True) == self.root)
        require(_pin(self.image_sha256) and image == self.image_sha256 and units is None)
        require(quota is pin is recovery is None and _pin(self.account_sha256))

    def observe(self, clock):
        """Call the trusted reader now. Neither clock time nor a reset implies permission."""
        from hermes_cli.factory_review import _encode

        start, wall = time.monotonic(), clock()
        account, usage = self.read_usage()
        now = clock()
        require(0 <= time.monotonic() - start <= _MAX_READ_SECONDS
                and 0 <= (now - wall).total_seconds() <= _MAX_READ_SECONDS)
        active = account["account"]
        require(active["type"] == "chatgpt" and active["planType"] == "prolite")
        identity = usage["accountId"]
        require(isinstance(identity, str) and identity and identity.strip() == identity
                and identity.isprintable() and digest(identity.encode()) == self.account_sha256)
        require(usage["ordinaryUsageAllowed"] is True)
        bucket = usage["rateLimits"]
        require(_encode(usage["rateLimitsByLimitId"]) == _encode({"codex": bucket}))
        require(bucket["limitId"] == "codex" and bucket["planType"] == "prolite"
                and bucket["secondary"] is bucket["rateLimitReachedType"] is None
                and bucket["normalModelSlug"] is bucket["individualLimit"] is bucket["limitName"] is None
                and bucket["spendControlReached"] is False)
        primary = bucket["primary"]
        require(primary.keys() == {"windowDurationMins", "usedPercent", "resetsAt"})
        window = dict(window_minutes=primary["windowDurationMins"], used_percent=primary["usedPercent"],
                      resets_at=primary["resetsAt"])
        return _decision(self.account_sha256, self.image_sha256, window, now), now

    @contextmanager
    def _locked_root(self, state):
        import fcntl
        from hermes_cli.factory_review import _directory

        require(self.root == Path(state) and self.root.is_absolute())
        with _directory(self.root) as parent:
            info = os.fstat(parent)
            uid = getattr(os, "geteuid", None)
            require(uid is not None and info.st_uid == uid() and not info.st_mode & 0o077)
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield parent, info

    @contextmanager
    def reserve(self, state, brief, clock, *, held=None):
        """Serialize the weekly check and the existing exclusive claim publication.

        The pilot reserves one pair per account per week. A failed callback
        spends its claim. A reset timestamp drifting by seconds is not a new
        week. Keep all existing reservations in the same private root.
        """
        from hermes_cli.factory_review import _directory, _read

        with self._locked_root(state) as (parent, info):
            start = time.monotonic()
            decision, now = self.observe(clock)
            if held is not None:
                decision = _decision(self.account_sha256, self.image_sha256,
                                     decision["windows"]["weekly"], now, resumed=True)
                decision["join_inputs_sha256"] = held["budget"]["join_inputs_sha256"]
                check_record(dict(assessed_at=now.isoformat(), budget=decision), held)
            for name in os.listdir(parent):
                if not _pin(name) or name == brief:
                    continue
                with _directory(Path(name), parent=parent) as slot:
                    names = os.listdir(slot)
                    if "capacity.json" not in names:
                        raise ValueError("expected the dedicated budgeted builds root")
                    raw = _read(Path("capacity.json"), 65536, parent=slot, private=True)
                    initial = document(raw)
                    if "resume.json" in names:
                        row = document(_read(Path("resume.json"), 65536, parent=slot, private=True))
                        require(row["resumed_from"] == digest(raw))
                        check_record(row, initial)
                    else:
                        row = initial
                        check_record(row)
                    prior = row["budget"]
                    if prior.get("policy") == _POLICY and prior["account_sha256"] == self.account_sha256:
                        if prior["decision"] != "hold":
                            _next_week(prior, decision, now)

            def current():
                age = clock().timestamp() - now.timestamp()
                return (0 <= time.monotonic() - start <= _MAX_READ_SECONDS
                        and 0 <= age <= _MAX_READ_SECONDS and now.timestamp() + age < decision["next_reset_at"]
                        and os.path.samestat(info, self.root.lstat()))

            require(current())
            yield decision, now, current

    def claim_reviewed_follow_up(self, state, *, parent_brief, brief, plan, review_sha256, admission_left):
        """Spend one exact, release-pinned extension using the ordinary durable claim.

        Requires the original claimed slot in this same account and week.
        No hold, resume, alternate root or caller-selected capacity is valid.
        As with the first claim, later execution failure never frees a slot.
        """
        from hermes_cli.factory_review import _directory, _encode, _read
        from hermes_cli.private_preview import _budget_now, _publish_budget_slot

        require(_pin(_APPROVED_FOLLOW_UP) and callable(admission_left))
        require(all(_pin(k) for k in (parent_brief, brief, plan, review_sha256)) and brief != parent_brief)
        self.validate_route(state, self.image_sha256, None, None, None, None)

        with self._locked_root(state) as (parent, info):
            start = time.monotonic()
            budget, now = self.observe(_budget_now)
            require(budget["decision"] == "ready" and budget["windows"]["weekly"]["used_percent"] < 80)

            def verify_parent():
                entries = os.listdir(parent)
                require({name for name in entries if _pin(name)} == {parent_brief})
                require(not any(name.startswith(brief + ".") for name in entries))
                with _directory(Path(parent_brief), parent=parent) as slot:
                    require("resume.json" not in os.listdir(slot))
                    raw = _read(Path("capacity.json"), 65536, parent=slot, private=True)
                    row = document(raw)
                    location = os.fstat(slot)
                    require(row["reservation"] == [location.st_dev, location.st_ino])
                check_record(row)
                old = row["budget"]
                require(row["brief_sha256"] == parent_brief and row["phase"] == "claimed"
                        and row["state"] == "review_required" and row["live_dispatch_authorized"] is False
                        and row["plan_sha256"] != plan and old["decision"] == "ready"
                        and old["policy"] == _POLICY and old["account_sha256"] == self.account_sha256
                        and old["local_image_sha256"] == self.image_sha256
                        and old["next_reset_at"] == budget["next_reset_at"]
                        and datetime.fromisoformat(row["assessed_at"]) <= now)
                binding = dict(scope="one-local-follow-up-v1", root=str(self.root),
                               directory=[info.st_dev, info.st_ino], account_sha256=self.account_sha256,
                               local_image_sha256=self.image_sha256, resets_at=old["next_reset_at"],
                               parent_brief=parent_brief, parent_claim_sha256=digest(raw),
                               brief=brief, plan=plan, review_sha256=review_sha256)
                require(digest(_encode(binding)) == _APPROVED_FOLLOW_UP)

            def current():
                require(admission_left() is True)
                verify_parent()
                wall = _budget_now()
                age = (wall - now).total_seconds()
                require(os.path.samestat(info, self.root.lstat()) and self.root.resolve(strict=True) == self.root
                        and 0 <= time.monotonic() - start <= _MAX_READ_SECONDS
                        and 0 <= age <= _MAX_READ_SECONDS and wall.timestamp() < budget["next_reset_at"])

            verify_parent()
            # Publish through the exact directory descriptor whose inode was
            # approved and locked. Never reopen a possibly replaced path here.
            accepted, pin = _publish_budget_slot(parent, brief, plan, budget, now, admission_left=current)
            os.fsync(parent)
            require(accepted is True and _pin(pin))
            return pin
