"""Shared feedback grammar and review order for the gateway and isolated Factory review."""


def is_preview_feedback(text) -> bool:
    """A short change request for human review only, never a build command."""
    import re

    return isinstance(text, str) and (
        text == "/factory_preview feedback" or (
            re.fullmatch(r"/factory_preview feedback [A-Za-z][A-Za-z0-9 ,.'!?()-]{0,239}", text) is not None
            and not text.endswith(" ")
        )
    )


def review_order_transition(shadow, current, action, approval=None):
    """Shared by the operator and the private menu. The caller authenticates the owner
    and independently reconstructs or pins the shadow. No worker permission is issued.
    """
    from hashlib import sha256
    import json

    def encode(row):
        return (json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()

    if not (shadow["phase"] == "shadow" and shadow["scope"] == "static_review_order"
            and shadow["state"] == "review_required" and type(shadow["eligible"]) is bool
            and shadow["live_dispatch_authorized"] is shadow["worker_guidance"] is False):
        raise ValueError("Invalid review scope")
    pin = sha256(encode(shadow)).hexdigest()
    active = dict(shadow, phase="active", approved_review_order_sha256=pin)
    withdrawn = dict(active, phase="rolled_back", restored_from=sha256(encode(active)).hexdigest())
    phase = current["phase"]
    expected = {"shadow": shadow, "active": active, "rolled_back": withdrawn}.get(phase)
    if encode(current) != encode(expected) or (phase != "shadow" and not shadow["eligible"]):
        raise ValueError("Invalid review history")
    if action == "status" and approval is None:
        return current
    if action == "promote" and phase == "shadow" and shadow["eligible"] and approval == pin:
        return active
    if action == "rollback" and phase == "active" and approval is None:
        return withdrawn
    raise ValueError("Review decision refused")
