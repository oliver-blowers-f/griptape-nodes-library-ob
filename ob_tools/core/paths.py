"""Turn whatever a Griptape connection delivers into a file path or `####` sequence pattern.

Inputs can arrive as a plain path, an artifact with a `.value`, a list of frames, a Griptape
`Sequence` (from Start Flow, e.g. when a Nuke gizmo sends an image sequence), its dict form, or
that Sequence already turned into text (`entries=[SequenceEntry(...)] ... pattern='x_####.png'
directory='/path'`) when it was wired into a string input.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

_REPR_DIR = re.compile(r"\bdirectory=(['\"])(.*?)\1")
_REPR_PATTERN = re.compile(r"\bpattern=(['\"])(.*?)\1")
_REPR_PATH = re.compile(r"\bpath=(['\"])(.*?)\1")
_DIGITS = re.compile(r"(\d+)(\.[A-Za-z0-9]+)$")


def _join(directory: str, pattern: str) -> str:
    return os.path.join(directory, pattern) if directory else pattern


def _pattern_from_frame(path: str) -> str:
    """'/x/plate.1001.exr' -> '/x/plate.####.exr' (keeping the padding)."""
    head, name = os.path.split(path)
    m = _DIGITS.search(name)
    if not m:
        return path
    return os.path.join(head, name[: m.start(1)] + "#" * len(m[1]) + m[2])


def coerce_path(value: Any) -> str:
    """Best-effort path or `####` pattern for `value`, or '' when there is nothing usable."""
    if value is None:
        return ""
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if isinstance(value, str):
        text = value.strip()
        if "entries=[" in text or ("directory=" in text and "pattern=" in text):
            d, p = _REPR_DIR.search(text), _REPR_PATTERN.search(text)
            if p:
                return _join(d[2] if d else "", p[2])
            first = _REPR_PATH.search(text)
            if first:
                return _pattern_from_frame(first[2])
        return text
    if isinstance(value, Mapping):
        if value.get("pattern"):
            return _join(str(value.get("directory") or ""), str(value["pattern"]))
        for key in ("path", "file_path", "value", "url", "location"):
            if value.get(key):
                return coerce_path(value[key])
        if value.get("entries"):
            return coerce_path(list(value["entries"]))
        return ""
    pattern = getattr(value, "pattern", None)
    if isinstance(pattern, str) and pattern:
        return _join(str(getattr(value, "directory", "") or ""), pattern)
    if isinstance(value, list | tuple):
        paths = [coerce_path(v) for v in value]
        paths = [p for p in paths if p]
        if not paths:
            return ""
        return paths[0] if len(paths) == 1 else _pattern_from_frame(paths[0])
    for attr in ("path", "value", "file_path", "location"):
        inner = getattr(value, attr, None)
        if inner is not None and inner is not value:
            got = coerce_path(inner)
            if got:
                return got
    return ""
