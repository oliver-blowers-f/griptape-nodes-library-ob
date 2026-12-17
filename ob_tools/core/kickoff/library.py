"""Workflows a person promoted: built by the Artist agent for one shot, approved, and now used for similar shots.

    <studio>/_library/<name>/workflow-v001.py    the workflow (never changed; a newer one is v002)
    <studio>/_library/<name>/entry.json          name, kind, what it does, newest workflow, where it came from

The planner is told about these (kickoff.py), and the artist then only writes the shot's own prompts. Standard library only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def folder(root: Path | str | None = None) -> Path:
    return Path(root or os.environ.get("CSSTUDIO_ROOT") or "/mnt/studio") / "_library"


def promoted(root: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """name -> entry, for workflows that are on disk."""
    out = {}
    for p in sorted(folder(root).glob("*/entry.json")):
        try:
            e = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if (p.parent / str(e.get("workflow") or "-")).is_file():
            out[e["name"]] = {**e, "workflow": str(p.parent / e["workflow"])}
    return out
