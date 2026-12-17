"""Write a task's results on this machine first, then copy them to the studio share and check every file.

A network share can refuse a write for a moment ("Resource busy"), which lost two paid videos on 2026-12-15. So on a
worker whose outputs are on a share, the workflow runs from a local folder, the engine's own downloads land there too,
and only finished files are copied: with retries, and compared afterwards. The local copies stay until that is done.

Where: $CSSTUDIO_STAGE, else ~/CSStudio/stage on a worker with FARM_PATH_MAP (the Mac). Anywhere else: no staging.
Only the standard library is needed.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

TRIES = 6
TEXT = (".nk", ".json", ".txt", ".csv")
_EDGE = 1 << 16
EXR_MAGIC = b"\x76\x2f\x31\x01"
_FRAME = re.compile(r"%0\d+d|#+|@+")


class StageError(OSError):
    """A file that couldn't be copied, or isn't what it should be."""


def shares() -> list[str]:
    pairs = [p.partition("=")[2] for p in os.environ.get("FARM_PATH_MAP", "").split(";")]
    # only the studio share itself: the map also holds programs
    return [os.path.expanduser(b.strip()).rstrip("/") for b in pairs[:1] if b.strip()]


def folder(output: str, name: str) -> Path | None:
    """The local folder for a run that writes `output`, or None when it isn't on a share."""
    root = os.environ.get("CSSTUDIO_STAGE", "")
    on_share = any(output.startswith(s + "/") for s in shares())
    if not output or not (root or on_share):
        return None
    base = Path(os.path.expanduser(root or "~/CSStudio/stage")) / name
    path, n = base, 1
    while path.exists():
        n += 1
        path = base.with_name(f"{base.name}_{n}")
    return path


def swap(value: Any, old: str, new: str) -> Any:
    """`old` -> `new` wherever it starts a path in a (nested) value."""
    if isinstance(value, str):
        return re.sub(re.escape(old) + r"(?=/|$|[\s;,\"'])", lambda _: new, value)
    if isinstance(value, dict):
        return {k: swap(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [swap(v, old, new) for v in value]
    return value


def files_of(pattern: str) -> list[Path]:
    """The files of a #### / %04d pattern in order, or the one file."""
    path = Path(os.path.expanduser(pattern))
    m = _FRAME.search(path.name)
    if not m:
        return [path] if path.is_file() else []
    name = re.compile(re.escape(path.name[: m.start()]) + r"(\d+)" + re.escape(path.name[m.end():]) + r"$")
    found = [(int(g[1]), p) for p in path.parent.glob("*") if (g := name.match(p.name))]
    return [p for _, p in sorted(found)]


def bad_files(files: list[Path]) -> list[str]:
    """Files that are empty or aren't an EXR although they say so."""
    out = []
    for p in files:
        with p.open("rb") as f:
            head = f.read(4)
        if not head:
            out.append(f"{p.name} is empty")
        elif p.suffix.lower() == ".exr" and head != EXR_MAGIC:
            out.append(f"{p.name} is not a valid EXR")
    return out


def _same(a: Path, b: Path) -> bool:
    size = a.stat().st_size
    if b.stat().st_size != size:
        return False
    with a.open("rb") as x, b.open("rb") as y:
        for at in (0, max(0, size // 2 - _EDGE // 2), max(0, size - _EDGE)):
            x.seek(at)
            y.seek(at)
            if x.read(_EDGE) != y.read(_EDGE):
                return False
    return True


def copy_file(src: Path, dst: Path, wait: float = 2.0) -> None:
    """Copy and compare, again after a pause when the share refuses. `dst` only appears once it is complete."""
    part, why = dst.with_name(f".{dst.name}.part"), ""
    for n in range(TRIES):
        if n:
            time.sleep(min(30.0, wait * 2 ** (n - 1)))
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, part)
            if not _same(src, part):
                why = "the copy differs from the original"
                continue
            os.replace(part, dst)
            if dst.stat().st_size == src.stat().st_size:
                return
            why = "the copy has another size"
        except OSError as e:
            why = str(e)
    raise StageError(f"{dst} couldn't be written after {TRIES} tries ({why}). The finished files are in {src.parent}")


def _moved_script(text: str, p: Path, local: Path, final: Path) -> str:
    sys.path[:0] = [r for r in [str(Path(__file__).resolve().parents[1])] if r not in sys.path]
    from ob_tools.core import nukescript  # noqa: PLC0415  (pure Python)

    # the same version folder here and there: its neighbours (the next version) move along
    old, new = (local.parent, final.parent) if local.name == final.name else (local, final)
    at = new / p.relative_to(old)
    return nukescript.portable(text.replace(str(old), str(new)), at, was=at)[0]


def deliver(local: Path, final: Path, wait: float = 2.0) -> int:
    """Copy everything under `local` to `final`, checked. Text files that name the local folder name the final one
    instead, and a Nuke script names its files relative to where it ends up. Returns the number of files."""
    files = sorted(p for p in local.rglob("*") if p.is_file() and not p.name.startswith("."))
    for p in files:
        if p.suffix.lower() in TEXT:
            text = p.read_text(errors="surrogateescape")
            if p.suffix.lower() == ".nk":
                p.write_text(_moved_script(text, p, local, final), errors="surrogateescape")
            elif str(local) in text:
                p.write_text(text.replace(str(local), str(final)), errors="surrogateescape")
        copy_file(p, final / p.relative_to(local), wait)
    return len(files)
