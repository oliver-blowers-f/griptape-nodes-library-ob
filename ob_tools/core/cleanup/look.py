"""Object replacement in two Flow tasks: approve the look, then make the shot.

1. Replacement Look: SAM 3 masks each object, Cleanup Crop cuts a crop for it, Nano Banana edits
   the crop's still. `save_look` makes that still the clip's exact size, and `write_look` comps the
   looks over their plate frames into a small EXR sequence (one frame per still, full frame, linear,
   same layers as cleanup: RGBA comp, PLATE, one layer per object) and writes `look.json` beside
   it. That EXR is the task's output: its Version in Flow is what gets approved.
2. Object Replacement: its input is the approved look EXR. `video_items` reads the `look.json` next
   to it and hands the edit loop each object's crop clip, still and keyframe time for LTX Shot Edit.
   Cleanup Element and Cleanup Merge then work exactly as for cleanup.
"""

from __future__ import annotations

import json
import shutil
from fractions import Fraction
from pathlib import Path

import numpy as np

from ob_tools.core.cleanup import combine, masks
from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup import replace as rp
from ob_tools.core.paths import frame_path

LOOK_FILE = "look.json"
LOOK_STILL = "{name}_look.png"


class LookError(ValueError):
    """Something the artist has to fix: no look, no approved look, a look from another shot."""


def save_look(job: cj.Job, name: str, edited: str) -> tuple[str, str]:
    """Keep Nano Banana's still for an object, made exactly its clip's size. Returns (path, note)."""
    crop, _ = cj._load_crop(job, name)  # noqa: SLF001
    path, note = rp.fit_still(edited, crop.encode_size, job.object_dir(name) / LOOK_STILL.format(name=name))
    return str(path), note


def look_path(job: cj.Job, name: str) -> Path:
    return job.object_dir(name) / LOOK_STILL.format(name=name)


def _look_element(job: cj.Job, name: str, *, grow: int = 16, softness: int = 40) -> tuple[int, np.ndarray, str]:
    """(frame index, full-frame RGBA element, note) of one object's look, as Cleanup Element would
    make it for that frame: the object's mask plus what the edit changed right next to it, grown,
    softened and colour-matched to the plate around it."""
    crop, stack = cj._load_crop(job, name)  # noqa: SLF001
    box = masks.Box(*crop.box)
    still = look_path(job, name)
    if not still.is_file():
        raise LookError(f"'{name}' has no look still yet.")
    from PIL import Image  # noqa: PLC0415

    edit_display = (
        np.asarray(
            Image.open(still).convert("RGB").resize((box.width, box.height), Image.Resampling.LANCZOS), np.float32
        )
        / 255.0
    )
    i = crop.hero
    fwd, inv = cj.view_processors(job)
    w, h = job.data_size
    sx, sy = w / job.proxy_size[0], h / job.proxy_size[1]
    _, plate = cj.read_plate(job.frames[i][1])
    plate_box = masks.crop(plate, box)
    plate_display = cj.djob.apply_rgb(fwd, plate_box.copy())
    core, _, others = cj.changed_parts(stack[i], box, sx, sy, edit_display, plate_display, 0.0)
    ext, _ = cj.change_extension(core, others, edit_display, plate_display, reach=cj.auto_reach(box))
    hard = core | ext
    fade = cj._edge_fade((box.height, box.width), box, (w, h), max(8, softness))  # noqa: SLF001
    matte = cj.soft_matte(hard, grow, softness) * fade
    edit = cj.djob.apply_rgb(inv, edit_display.copy())
    edit = edit * cj._local_gain(plate_box, edit, matte < 0.01, max(48, 3 * (grow + softness)))  # noqa: SLF001
    rgba = np.zeros((h, w, 4), np.float32)
    rgba[box.slices()] = masks.element_rgba(edit, matte)
    added = 100.0 * ext.sum() / max(1, core.sum())
    return i, rgba, f"{name}: frame {job.frames[i][0]}, matte +{added:.0f}% beyond the mask"


def write_look(job: cj.Job, output_pattern: str, names: list[str]) -> tuple[str, list[str], list[str]]:
    """Comp each object's look over its still's plate frame and write the look EXR(s) and look.json.
    Returns (output pattern, notes, objects with no look)."""
    looks: dict[int, dict[str, np.ndarray]] = {}
    notes, missing, entries = [], [], {}
    for name in names:
        try:
            i, rgba, note = _look_element(job, name)
        except (LookError, cj.CleanupError) as e:
            missing.append(name)
            notes.append(str(e))
            continue
        looks.setdefault(i, {})[name] = rgba
        crop, _ = cj._load_crop(job, name)  # noqa: SLF001
        entries[name] = {
            "still": str(look_path(job, name)),
            "frame": job.frames[i][0],
            "keyframe_time": round(crop.hero / float(Fraction(crop.fps)), 4),
        }
        notes.append(note)
    if not looks:
        raise LookError("No object has a look, so there is nothing to approve. " + "; ".join(notes))
    objs = {o.name: o for o in job.cleanup_objects()}
    for i, elements in sorted(looks.items()):
        number, path = job.frames[i]
        header, plate = cj.read_plate(path)
        hdr = dict(header)
        hdr["prepbuddy/lookObjects"] = "; ".join(objs[n].describe() for n in elements)
        hdr["prepbuddy/source"] = str(path)
        combine.write_frame(
            Path(frame_path(output_pattern, number)),
            plate,
            elements,
            header=hdr,
            pixel_type=job.pixel_type,
            compression=job.compression,
        )
    record = {
        "job": job.job_path,
        "plate": job.plate,
        "shot": job.shot,
        "look": output_pattern,
        "objects": entries,
        "missing": missing,
    }
    (Path(output_pattern).parent / LOOK_FILE).write_text(json.dumps(record, indent=2))
    return output_pattern, notes, missing


def read_look(look_output: str) -> dict:
    """The look.json written beside an approved look EXR (the Object Replacement task's input)."""
    p = Path(look_output)
    candidates = [p] if p.name == LOOK_FILE else [p.parent / LOOK_FILE, p / LOOK_FILE]
    for c in candidates:
        if c.is_file():
            return json.loads(c.read_text())
    raise LookError(
        f"No {LOOK_FILE} next to {look_output}. The input must be a Replacement Look output (run that task first)."
    )


_KEEP = {".json", ".npz", ".png"}
_FRESH = {"element.json", cj.TILE_EDITS}


def _move_job(job: cj.Job, work: Path) -> None:
    """Give the video pass its own work folder beside its output, so it never writes into the
    approved look's folder. Each object's crop record, masks and stills are copied; the crop clips
    stay where they are (crop.json points at them)."""
    old = Path(job.work_dir)
    if old.resolve() == work.resolve():
        return
    for o in job.objects:
        src, dst = old / o["name"], work / o["name"]
        if not src.is_dir():
            continue
        dst.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            if f.is_file() and f.suffix in _KEEP and f.name not in _FRESH:
                shutil.copyfile(f, dst / f.name)
        for f in _FRESH:  # not an older run's element
            (dst / f).unlink(missing_ok=True)
    job.work_dir = str(work)
    job.job_path = str(work / cj.JOB_FILE)


def video_items(
    look_output: str, output_pattern: str, shot: str = ""
) -> tuple[cj.Job, list[dict], list[tuple[str, str]]]:
    """The approved look's job, set to write the Object Replacement output, and one edit-loop item per
    object with a look (crop clip, still, keyframe time, change). Returns (job, items, (name, why) missing)."""
    look = read_look(look_output)
    job = cj.load_job(look["job"])
    if not output_pattern:
        stem = shot or job.shot or "shot"
        output_pattern = str(Path(job.plate).parent.parent / "replace" / f"{stem}_replace.####.exr")
    pattern, work = cj.output_and_work_dir(job.plate, output_pattern, shot or job.shot)
    _move_job(job, work)
    job.output_pattern = pattern
    job.nuke_script = str(work.parent / f"{work.name.removeprefix('_work_')}.nk")
    job.save()
    items, failed = cj.edit_items(job, job.items())
    ready = []
    looks = look.get("objects") or {}
    for item in items:
        entry = looks.get(item["name"])
        if not entry or not Path(entry["still"]).is_file():
            failed.append((item["name"], "no approved look still"))
            continue
        crop = json.loads((job.object_dir(item["name"]) / "crop.json").read_text())
        seconds = round(int(crop["frames"]) / float(Fraction(crop["fps"])), 3)
        ready.append(
            item
            | {"look_still": entry["still"], "keyframe_time": float(entry["keyframe_time"]), "clip_seconds": seconds}
        )
    for name in look.get("missing") or []:
        if all(n != name for n, _ in failed):
            failed.append((name, "no look in the approved Replacement Look"))
    return job, ready, failed
