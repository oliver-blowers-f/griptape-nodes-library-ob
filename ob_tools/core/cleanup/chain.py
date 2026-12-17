"""Chained edits: objects whose areas overlap are edited one after another, each on the result of
the one before, as a paint artist would.

When two objects of an Object Replacement overlap (a beetle walking over a handprint), editing
both on the original plate gives two patches that are each wrong where they meet: the handprint
patch still has the beetle in it, the beetle patch still has the old handprint. Merge order can only
choose which mistake shows. So overlapping objects are put in stages:

    stage 1   objects that overlap nothing edited before them (removals first)
    stage 2   objects that overlap a stage 1 object: their look still and video are made again on
              the stage 1 result (same 'name: prompt | change' line), so the overlap is right
    ...

`combine` then writes the task's EXR as usual: PLATE = the original plate, every element as its own
layer, later stages on top (their mattes keep the overlap). A later element depends on the earlier
ones inside the overlap: dropping an earlier one doesn't bring its object back there.

Command line (run by batch/run_batch.py with the library's Python):

    python -m ob_tools.core.cleanup.chain plan <look output>
    python -m ob_tools.core.cleanup.chain stage-look <look output> <names,...> <folder>
    python -m ob_tools.core.cleanup.chain combine <output pattern> <shot> <stage output> [<stage output> ...]
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import numpy as np
import OpenEXR

from ob_tools.core.cleanup import combine as cb
from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup import look as lk
from ob_tools.core import nukescript as nks
from ob_tools.core.cleanup import nuke
from ob_tools.core.cleanup.objects import parse_objects
from ob_tools.core.paths import frame_path
from ob_tools.core.reference import frames_on_disk

CHAIN_ATTR = "prepbuddy/chain"
REACH = 0.01  # objects closer than this (fraction of the frame diagonal) count as overlapping
MIN_OVERLAP = 25  # proxy pixels on at least one frame


def _footprints(job: cj.Job) -> dict[str, np.ndarray]:
    """Each object's SAM mask per frame (n, h, w) bool, at proxy size."""
    out = {}
    for o in job.objects:
        p = job.object_dir(o["name"]) / "masks.npz"
        if p.is_file():
            packed = np.load(p)
            shape = tuple(int(v) for v in packed["shape"])
            out[o["name"]] = np.unpackbits(packed["masks"], axis=-1, count=shape[-1]).astype(bool).reshape(shape)
    return out


def _grow(stack: np.ndarray, r: int) -> np.ndarray:
    """Square dilation of each frame by r pixels (cheap, enough for an overlap test)."""
    out = stack.copy()
    for axis in (1, 2):
        acc = out.copy()
        for s in range(1, r + 1):
            acc |= np.roll(out, s, axis=axis) | np.roll(out, -s, axis=axis)
        out = acc
    return out


def _is_removal(change: str) -> bool:
    return change.strip().lower().startswith(("remove", "delete", "erase", "paint out"))


def plan(look_output: str) -> dict:
    """{'stages': [[names], ...], 'overlaps': [[a, b, frames], ...], 'lines': {name: line}}. One stage
    means nothing overlaps (no chaining needed)."""
    look = lk.read_look(look_output)
    job = cj.load_job(look["job"])
    names = [o["name"] for o in job.objects if o["name"] in (look.get("objects") or {})]
    lines = {o["name"]: o.get("text") or "" for o in job.objects}
    changes = {o["name"]: o.get("change") or "" for o in job.objects}
    order = sorted(names, key=lambda n: (not _is_removal(changes[n]), names.index(n)))
    feet = _footprints(job)
    overlaps, stage = [], {}
    for j, b in enumerate(order):
        deps = []
        for a in order[:j]:
            if a not in feet or b not in feet or feet[a].shape != feet[b].shape:
                continue
            h, w = feet[a].shape[1:]
            r = max(1, int(REACH * float(np.hypot(h, w))))
            both = (_grow(feet[a], r) & feet[b]).reshape(len(feet[a]), -1).sum(axis=1)
            frames = int((both >= MIN_OVERLAP).sum())
            if frames:
                deps.append(a)
                overlaps.append([a, b, frames])
        stage[b] = 1 + max((stage[a] for a in deps), default=0)
    stages = [[n for n in order if stage[n] == k] for k in range(1, max(stage.values(), default=0) + 1)]
    return {"stages": stages, "overlaps": overlaps, "lines": {n: lines[n] for n in order}}


def stage_look(look_output: str, names: list[str], folder: str) -> str:
    """A copy of the approved look with only `names` (look.json beside a look-named path in
    `folder`): the Object Replacement workflow then edits just those objects."""
    look = lk.read_look(look_output)
    look["objects"] = {k: v for k, v in (look.get("objects") or {}).items() if k in names}
    look["missing"] = []
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    (out / lk.LOOK_FILE).write_text(json.dumps(look, indent=2))
    return str(out / Path(look.get("look") or look_output).name)


def _read(path: str) -> tuple[dict, dict[str, np.ndarray]]:
    f = OpenEXR.File(str(path), separate_channels=True)
    return f.header(), {k: np.asarray(v.pixels, np.float32) for k, v in f.channels().items()}


def _layer(ch: dict[str, np.ndarray], name: str) -> np.ndarray:
    return np.stack([ch[f"{name}.{c}"] for c in "RGBA"], axis=-1)


def combine(stage_outputs: list[str], output_pattern: str, *, shot: str = "") -> dict:
    """The task's EXR from the stage outputs: the first stage's PLATE and header, every stage's
    elements as layers, later stages on top. Writes the Nuke script too. Returns what the task
    publishes (replace_exr, replace_nuke_script, replace_elements)."""
    numbers = sorted(n for n, _ in frames_on_disk(stage_outputs[0]) if n is not None)
    if not numbers:
        raise ValueError(f"No frames in {stage_outputs[0]}")
    order, objects = [], []
    first_header = None
    for number in numbers:
        header, ch = _read(frame_path(stage_outputs[0], number))
        plate = np.stack([ch[f"{cb.PLATE_LAYER}.{c}"] for c in "RGB"], axis=-1)
        elements: dict[str, np.ndarray] = {}
        described = []
        for k, pattern in enumerate(stage_outputs):
            h, c = (header, ch) if k == 0 else _read(frame_path(pattern, number))
            names = [n for n in str(h.get(cb.ELEMENTS_ATTR, "")).split(",") if n]
            for n in names:
                elements[n] = _layer(c, n)
            described += [x.strip() for x in str(h.get("prepbuddy/cleanupObjects", "")).split(";") if x.strip()]
        hdr = dict(header)
        hdr["prepbuddy/cleanupObjects"] = "; ".join(described)
        hdr[CHAIN_ATTR] = " > ".join(
            ",".join(n for n in str(_header(p).get(cb.ELEMENTS_ATTR, "")).split(",") if n) for p in stage_outputs
        )
        cb.write_frame(Path(frame_path(output_pattern, number)), plate, elements, header=hdr)
        if first_header is None:
            first_header, order, objects = hdr, list(elements), described
    dw = first_header["displayWindow"]
    width, height = int(dw[1][0] - dw[0][0] + 1), int(dw[1][1] - dw[0][1] + 1)
    objs = [o for o in parse_objects("\n".join(objects)) if o.name in order]
    stmap = _redistort_for(first_header)
    stem = Path(output_pattern).name.split(".")[0]
    script = Path(output_pattern).parent / f"{stem}.nk"
    nks.save(
        script,
        nuke.cleanup_script(
            exr=output_pattern, first=numbers[0], last=numbers[-1], width=width, height=height, objects=objs,
            shot=shot, redistort_stmap=stmap, task="Object Replacement",
            notes="Chained: " + first_header[CHAIN_ATTR] + " (each later element was made on the comp of the "
            "earlier ones, so it already has them fixed where they overlap)",
        )
    )  # fmt: skip
    return {"replace_exr": output_pattern, "replace_nuke_script": str(script), "replace_elements": ",".join(order)}


def _header(path_pattern: str) -> dict:
    n = next(n for n, _ in frames_on_disk(path_pattern) if n is not None)
    return OpenEXR.File(frame_path(path_pattern, n), header_only=True).header()


def _redistort_for(header: dict) -> str:
    from ob_tools.core import recomp  # noqa: PLC0415

    src = str(header.get("prepbuddy/source", ""))
    return recomp._stmap_for(src) if src else ""  # noqa: SLF001


def main(argv: list[str]) -> int:
    cmd, *args = argv
    if cmd == "plan":
        result = plan(args[0])
    elif cmd == "stage-look":
        result = {"look": stage_look(args[0], args[1].split(","), args[2])}
    elif cmd == "combine":
        result = combine(args[2:], args[0], shot=args[1])
    elif cmd == "clean":
        shutil.rmtree(args[0], ignore_errors=True)
        result = {}
    else:
        raise SystemExit(f"unknown command {cmd}")
    print("CHAIN_RESULT " + json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
