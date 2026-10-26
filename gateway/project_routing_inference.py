"""Bounded, fail-open semantic inference for optional Telegram project routing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any


log = logging.getLogger(__name__)

GENERAL = "__general__"
CHOICE = "__choice__"
_GENERAL_CUE = re.compile(
    r"^\s*(?:this is |it(?:'s| is) )?(?:a )?(?:general|non[- ]project) (?:question|message|chat)\b",
    re.IGNORECASE,
)
_SAFE_SUFFIXES = {".md", ".txt", ".rst"}
_POINTERS = ("README.md", "PRD.md", "AI_STATE.md", "HANDOFF.md", "AGENTS.md")


def _text(response: Any) -> str:
    try:
        value = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError):
        return ""
    if isinstance(value, str):
        return value.strip()
    return ""


def _read_pointer(root: Path, relative: str, remaining: int) -> str:
    path = root / relative
    try:
        if path.suffix.lower() not in _SAFE_SUFFIXES or not path.is_file() or path.stat().st_size > 512_000:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")[:remaining]
    except OSError:
        return ""


def _project_card(project: Any, config: dict) -> dict:
    """Small repository/RAG card: stable pointers plus names, never a recursive content dump."""
    roots = []
    if project.primary_path:
        roots.append(Path(project.primary_path))
    configured = config.get("context_roots", {}).get(project.slug, [])
    if isinstance(configured, str):
        configured = [configured]
    roots.extend(Path(value).expanduser() for value in configured if isinstance(value, str))
    excerpts, names, remaining = [], [], 6_000
    for root in roots[:4]:
        if not root.is_dir():
            continue
        for relative in _POINTERS:
            if remaining <= 0:
                break
            content = _read_pointer(root, relative, min(remaining, 2_000))
            if content:
                excerpts.append(f"{relative}:\n{content}")
                remaining -= len(content)
        try:
            names.extend(
                str(path.relative_to(root)) for path in sorted(root.rglob("*"))
                if path.is_file() and path.suffix.lower() in _SAFE_SUFFIXES
            )
        except OSError:
            pass
    return {
        "slug": project.slug,
        "name": project.name,
        "aliases": config.get("aliases", {}).get(project.slug, []),
        "document_names": names[:80],
        "excerpts": excerpts,
    }


async def infer_project(event, projects, config) -> str:
    """Return a project slug, ``CHOICE``, or ``GENERAL``. Provider failure is always general."""
    authored = event.text.strip()
    if not authored or _GENERAL_CUE.match(authored) or config.get("model_inference") is not True:
        return GENERAL
    cards = [_project_card(project, config) for project in projects]
    allowed = [project.slug for project in projects]
    prompt = {
        "input": authored[:12_000],
        "projects": cards,
        "allowed_outputs": [*allowed, GENERAL, CHOICE],
    }
    system = (
        "Classify one message for an execution workspace. Use repository names and excerpts as retrieval "
        "evidence. Return exactly one allowed output and nothing else. Select a project only at high "
        "confidence. Return __choice__ only when the message clearly requests work spanning multiple "
        "projects. Return __general__ for ordinary conversation, vague/insufficient evidence, or a request "
        "about Hermes itself. Never invent a slug."
    )
    try:
        from agent.auxiliary_client import async_call_llm
        response = await async_call_llm(
            task="project_routing",
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)}],
            temperature=0,
            max_tokens=32,
            timeout=float(config.get("inference_timeout", 8)),
        )
        result = _text(response).strip("` \n\t\"'")
    except Exception:
        log.warning("Project inference unavailable; continuing in the normal Hermes session", exc_info=True)
        return GENERAL
    return result if result in {*allowed, GENERAL, CHOICE} else GENERAL
