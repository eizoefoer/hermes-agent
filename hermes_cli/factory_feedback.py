"""Shared feedback grammar for the gateway and isolated Factory review."""


def is_preview_feedback(text) -> bool:
    """A short change request for human review only, never a build command."""
    import re

    return isinstance(text, str) and (
        text == "/factory_preview feedback" or (
            re.fullmatch(r"/factory_preview feedback [A-Za-z][A-Za-z0-9 ,.'!?()-]{0,239}", text) is not None
            and not text.endswith(" ")
        )
    )
