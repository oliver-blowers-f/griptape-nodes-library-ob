"""Mask coverage check: flags a run whose masks cover much less of the frame than the run it should
match, so a regression in the brief's wording (PINE_0040: 'railway track + steel rail' covered 3.9%,
'steel rail + wooden sleeper' 1.4% and missed the sleepers) shows in the Flow note before anyone
opens the frames.

Each masked task (Cleanup, Replacement Look, Object Replacement) keeps a history beside its version
folders, `<task folder>/coverage.json`: per version, each object's prompt and mask coverage (mean
fraction of the proxy frame, from its masks.npz) and the whole mask's. The baseline is the latest
earlier version marked approved (the bridge marks one when its Flow task is approved); before any
is approved, the earlier version whose masks covered the most. A run is flagged when its whole mask, or an object with the same name, covers
less than DROP of the baseline's.

    python -m ob_tools.core.cleanup.coverage record <output pattern>
    python -m ob_tools.core.cleanup.coverage approve <output pattern>
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

HISTORY = "coverage.json"
DROP = 0.6  # flagged below 60% of the baseline's coverage
_VERSION = re.compile(r"^v(\d+)$")


def _jobs(output_pattern: str) -> list[Path]:
    """The job.json files behind an output: its work folder, or each chained stage's."""
    out = Path(output_pattern).parent
    return sorted(out.glob("_work_*/job.json")) + sorted(out.glob("_chain/stage*/_work_*/job.json"))


def _masks(job_file: Path) -> dict[str, tuple[str, np.ndarray]]:
    job = json.loads(job_file.read_text())
    out = {}
    for o in job.get("objects") or []:
        p = job_file.parent / o["name"] / "masks.npz"
        if p.is_file():
            packed = np.load(p)
            shape = tuple(int(v) for v in packed["shape"])
            m = np.unpackbits(packed["masks"], axis=-1, count=shape[-1]).astype(bool).reshape(shape)
            out[o["name"]] = (o.get("prompt") or "", m)
    return out


def _elements(output_pattern: str) -> set[str]:
    """The element layers the output's EXR holds (from its first frame's header), or empty."""
    import OpenEXR  # noqa: PLC0415

    from ob_tools.core.cleanup.combine import ELEMENTS_ATTR  # noqa: PLC0415

    folder = Path(output_pattern).parent
    first = next(iter(sorted(folder.glob("*.exr"))), None)
    if first is None:
        return set()
    try:
        header = OpenEXR.File(str(first), header_only=True).header()
    except Exception:  # noqa: BLE001
        return set()
    return {n for n in str(header.get(ELEMENTS_ATTR, "") or "").split(",") if n}


def measure(output_pattern: str) -> dict:
    """{'objects': {name: {'prompt', 'coverage'}}, 'total': coverage of all masks together}; empty
    objects when the output has no masks (a task that doesn't segment)."""
    found: dict[str, tuple[str, np.ndarray]] = {}
    for job_file in _jobs(output_pattern):
        found.update(_masks(job_file))
    made = _elements(output_pattern)
    if made:  # a chained stage's job also lists the objects other stages made
        found = {n: v for n, v in found.items() if n in made}
    objects = {n: {"prompt": p, "coverage": round(float(m.mean()), 5)} for n, (p, m) in found.items()}
    shapes = {m.shape for _, m in found.values()}
    if len(shapes) == 1:
        total = float(np.logical_or.reduce([m for _, m in found.values()]).mean())
    else:
        total = sum(o["coverage"] for o in objects.values())
    return {"objects": objects, "total": round(total, 5)}


def _version(output_pattern: str) -> tuple[Path, str]:
    folder = Path(output_pattern).parent
    return folder.parent / HISTORY, folder.name


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _vnum(name: str) -> int:
    m = _VERSION.match(name)
    return int(m[1]) if m else -1


def _backfill(history: dict, task_folder: Path, before: str) -> None:
    """Earlier versions run before the check existed: measured once from their masks."""
    for folder in sorted(task_folder.iterdir()):
        if folder.is_dir() and _vnum(folder.name) >= 0 and _vnum(folder.name) < _vnum(before):
            if folder.name not in history:
                got = measure(str(folder / "x.####.exr"))
                if got["objects"]:
                    history[folder.name] = got | {"approved": False}


def baseline(history: dict, version: str) -> tuple[str, dict] | None:
    """The latest earlier approved version; with none approved yet, the earlier version whose masks
    covered the most (so a run of bad versions in a row still compares with the good one)."""
    earlier = sorted((v for v in history if 0 <= _vnum(v) < _vnum(version)), key=_vnum)
    approved = [v for v in earlier if history[v].get("approved")]
    if approved:
        pick = approved[-1]
    elif earlier:
        pick = max(reversed(earlier), key=lambda v: history[v].get("total") or 0)
    else:
        return None
    return pick, history[pick]


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def compare(now: dict, base_version: str, base: dict) -> list[str]:
    """Warnings for a drop against the baseline."""
    warnings = []
    which = f"{base_version}{' (approved)' if base.get('approved') else ''}"
    if base.get("total") and now["total"] < DROP * base["total"]:
        warnings.append(f"the masks cover {_pct(now['total'])} of the frame, against {_pct(base['total'])} in {which}")
    for name, o in now["objects"].items():
        b = (base.get("objects") or {}).get(name)
        if b and b["coverage"] and o["coverage"] < DROP * b["coverage"]:
            warnings.append(
                f"'{name}' ({o['prompt']}) covers {_pct(o['coverage'])}, against {_pct(b['coverage'])} "
                f"({b['prompt']}) in {which}"
            )
    return warnings


def record(output_pattern: str) -> dict:
    """Measure this run, add it to the history, and compare it with the baseline. Returns
    {'version', 'total', 'objects', 'baseline', 'warnings', 'summary'}."""
    path, version = _version(output_pattern)
    now = measure(output_pattern)
    if not now["objects"]:
        return {"version": version, "warnings": [], "summary": ""}
    history = _load(path)
    _backfill(history, path.parent, version)
    base = baseline(history, version)
    warnings = compare(now, *base) if base else []
    history[version] = now | {"approved": bool(history.get(version, {}).get("approved")),
                              "time": datetime.now().isoformat(timespec="seconds")}  # fmt: skip
    path.write_text(json.dumps(history, indent=2))
    parts = ", ".join(f"{n} {_pct(o['coverage'])}" for n, o in now["objects"].items())
    summary = f"Mask coverage: {_pct(now['total'])} of the frame ({parts})"
    if base:
        summary += f"; {base[0]}: {_pct(base[1]['total'])}"
    if warnings:
        summary += (
            "\nCHECK THE MASKS: " + "; ".join(warnings) + ". The object prompts may have lost part of the object."
        )
    return {"version": version, "total": now["total"], "objects": now["objects"],
            "baseline": base[0] if base else "", "warnings": warnings, "summary": summary}  # fmt: skip


def approve(output_pattern: str) -> dict:
    """Mark the version of this output approved (it becomes the baseline for later runs)."""
    path, version = _version(output_pattern)
    history = _load(path)
    if version not in history:
        now = measure(output_pattern)
        if not now["objects"]:
            return {"version": version, "approved": False}
        history[version] = now
    history[version]["approved"] = True
    path.write_text(json.dumps(history, indent=2))
    return {"version": version, "approved": True}


def main(argv: list[str]) -> int:
    cmd, pattern = argv[0], argv[1]
    result = record(pattern) if cmd == "record" else approve(pattern) if cmd == "approve" else None
    if result is None:
        raise SystemExit(f"unknown command {cmd}")
    print("COVERAGE_RESULT " + json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
