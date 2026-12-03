"""Bounded, read-only background job observations for PC CLI sessions."""

from __future__ import annotations

import re
from typing import Any

JOB_STATES = {"waiting", "running", "blocked", "completed", "completed_with_issues", "failed", "cancelled"}
TERMINAL_JOB_STATES = {"completed", "completed_with_issues", "failed", "cancelled"}
_KEY = re.compile(r"^[a-zA-Z0-9_.:-]{1,100}$")
_SECRET = re.compile(
    r"[a-z][a-z0-9+.-]*://\S+"
    r"|bearer\s+\S+"
    r"|(?:authorization|cookie|set-cookie|token|password|passwd|secret|api[_ -]?key|access[_ -]?key)\s*[:=]\s*\S+"
    r"|\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b",
    re.I,
)


def observation_key(value: Any) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def _description(value: Any, length: int) -> str:
    if not isinstance(value, str) or len(value) > length:
        raise ValueError("invalid observation text")
    return _SECRET.sub("[已隐藏]", value)


def observation_snapshot(value: Any) -> dict:
    if not isinstance(value, dict) or value.get("status") not in JOB_STATES:
        raise ValueError("invalid job status")
    counts = value.get("counts", {})
    notes = value.get("notes", [])
    if not isinstance(counts, dict) or len(counts) > 20 or not isinstance(notes, list) or len(notes) > 12:
        raise ValueError("invalid observation counters or notes")
    counters = {}
    for key, count in counts.items():
        if type(count) is not int or not 0 <= count <= 10**12:
            raise ValueError("invalid observation count")
        counters[observation_key(key)] = count
    children = value.get("children", [])
    if not isinstance(children, list) or len(children) > 20:
        raise ValueError("invalid child observations")
    tasks = []
    seen = set()
    for child in children:
        if not isinstance(child, dict) or child.get("status") not in JOB_STATES:
            raise ValueError("invalid child status")
        child_id = observation_key(child.get("id"))
        if child_id in seen:
            raise ValueError("duplicate child identifier")
        seen.add(child_id)
        tasks.append({"id": child_id, "title": _description(child.get("title", ""), 100),
                      "status": child["status"], "message": _description(child.get("message", ""), 250)})
    return {
        "children": tasks,
        "title": _description(value.get("title", ""), 130),
        "phase": _description(value.get("phase", ""), 60),
        "status": value["status"],
        "message": _description(value.get("message", ""), 500),
        "counts": counters,
        "notes": [_description(note, 300) for note in notes],
        "report": _description(value.get("report", ""), 260),
    }
