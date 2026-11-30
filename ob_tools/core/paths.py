"""Turn whatever a Griptape connection delivers into a file path or `####` sequence pattern.

Inputs can arrive as a plain path, an artifact with a `.value`, a list of frames, a Griptape
`Sequence` (from Start Flow, e.g. when a Nuke gizmo sends an image sequence), its dict form, or
that Sequence already turned into text (`entries=[SequenceEntry(...)] ... pattern='x_####.png'
directory='/path'`) when it was wired into a string input.
"""

from __future__ import annotations

import json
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
        if text[:1] in "{[" and text[-1:] in "}]":
            # A Sequence (or list of frames) serialised as JSON, e.g. from Start Flow or a saved workflow.
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict | list):
                got = coerce_path(parsed)
                if got:
                    return got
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


# --- Writing to an explicit frame pattern -------------------------------------------------------

_FRAME_TOKEN = re.compile(r"(#+|%0(\d+)d|@+)")


def frame_path(pattern: str, number: int) -> str:
    """'/out/sh010.####.exr', 1001 -> '/out/sh010.1001.exr'. Also takes %04d and @@@@."""
    head, name = os.path.split(pattern)
    m = _FRAME_TOKEN.search(name)
    if not m:
        raise ValueError(f"'{pattern}' has no frame number token (####, %04d or @@@@)")
    padding = int(m[2]) if m[2] else len(m[1])
    sign = "-" if number < 0 else ""
    return os.path.join(head, name[: m.start()] + sign + str(abs(number)).zfill(padding) + name[m.end() :])


class _PatternEntry:
    def __init__(self, path: str) -> None:
        self._path = path

    def resolve(self) -> str:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        return self._path


class PatternDestination:
    """Frames written to exactly `pattern` (absolute, with a #### token), overwriting what is there.

    Has the `entry(n).resolve()` shape of Griptape's FileSequenceDestination, so a node can use
    either: this for a path given from outside (a batch job), the project's versioned folder otherwise.
    """

    def __init__(self, pattern: str) -> None:
        pattern = os.path.expanduser(pattern.strip())
        if not os.path.isabs(pattern):
            raise ValueError(f"output_file must be an absolute path, got '{pattern}'")
        frame_path(pattern, 0)  # raises if there is no frame token
        self.pattern = pattern

    def entry(self, number: int) -> _PatternEntry:
        return _PatternEntry(frame_path(self.pattern, number))
