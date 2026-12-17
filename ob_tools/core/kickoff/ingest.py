"""Ingest: copy each shot's plate and elements into the working directory's read-only publish area.

The plate becomes publish/<shot>/plate/v001/<shot>_plate.####.exr (padding and extension kept),
elements go to publish/<shot>/elements/v001/ under their own names. `test_frames` keeps only that
many frames of every sequence from the shot's first frame (Oliver: 10 frames per shot while
testing); 0 or None copies the whole range.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ob_tools.core.kickoff.shots import ShotRow
from ob_tools.core.kickoff.workdir import Workdir, frame_range, publish_copy

DEFAULT_TEST_FRAMES = 10
# Test runs use 10 frames (Oliver, 14 Dec). Cleanup runs Cleanup Look -> Cleanup Paint (Nano Banana + LTX,
# no frame minimum); only the legacy FLUX Cleanup (shots over 241 frames) needs 17+, and those are full ingests.
MIN_TEST_FRAMES = 10


@dataclass
class IngestedShot:
    shot: str
    plate: str
    first_frame: int | None
    last_frame: int | None
    frames: int
    elements: list[str] = field(default_factory=list)
    source_plate: str = ""
    source_elements_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def ingest_shot(wd: Workdir, row: ShotRow, test_frames: int | None = DEFAULT_TEST_FRAMES,
                progress: Callable[[str], None] | None = None) -> IngestedShot:
    say = progress or (lambda _m: None)
    limit = max(test_frames, MIN_TEST_FRAMES) if test_frames else None
    say(f"{row.shot}: copying plate{f' ({limit} frames)' if limit else ''}")
    version = 1
    if row.shot_source == "new_plate":  # a new plate for a shot already in the show: the next plate version
        version = wd.next_version(wd.root / "publish" / row.shot / "plate")
        say(f"{row.shot}: new plate, published as plate v{version:03d}")
    plate = publish_copy([row.plate_path], wd.publish_dir(row.shot, "plate", version), rename=f"{row.shot}_plate",
                         first=row.first_frame, last=row.last_frame, max_frames=limit)[0]
    first, last, count = frame_range(plate)
    elements: list[str] = []
    if row.elements:
        say(f"{row.shot}: copying {len(row.elements)} element(s)")
        elements = publish_copy(row.elements, wd.publish_dir(row.shot, "elements", version), max_frames=limit)
    return IngestedShot(shot=row.shot, plate=plate, first_frame=first, last_frame=last, frames=count,
                        elements=elements, source_plate=row.plate_path, source_elements_dir=row.elements_dir)


def ingest(wd: Workdir, rows: list[ShotRow], test_frames: int | None = DEFAULT_TEST_FRAMES,
           progress: Callable[[str], None] | None = None) -> list[IngestedShot]:
    """Copy every shot in, then record them in project.json."""
    wd.create()
    done = [ingest_shot(wd, r, test_frames, progress) for r in rows]
    project = wd.read_project()
    shots = {s["shot"]: s for s in project.get("shots", [])}
    for row, ing in zip(rows, done):
        old = shots.get(ing.shot, {})
        rec = {**old, **row.to_dict(), **ing.to_dict()}
        if old.get("plate") and old["plate"] != ing.plate:  # keep the history; Flow and the tasks move on
            rec["plate_history"] = [*old.get("plate_history", []), old["plate"]]
            rec["plate_since"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        shots[ing.shot] = rec
    wd.update_project(shots=list(shots.values()), test_frames=test_frames or 0)
    return done


def archive_plan(wd: Workdir, shot: str) -> str:
    """Move plans/<shot>.plan.json aside as <shot>.plan.v00N.json (never deleted). Returns the new name, or ''."""
    plan = wd.plan_file(shot)
    if not plan.is_file():
        return ""
    n = 1
    while plan.with_name(f"{plan.stem}.v{n:03d}.json").exists():
        n += 1
    dest = plan.with_name(f"{plan.stem}.v{n:03d}.json")
    plan.rename(dest)
    return dest.name


def update_caps(wd: Workdir, rows: list[ShotRow]) -> list[str]:
    """Shots already in the show whose spend cap changed in the CSV. A blank keeps the stored cap, so a list
    without caps never drops a limit; 0 removes it. Returns notes, one per shot changed."""
    shots = wd.read_project().get("shots", [])
    recs = {s.get("shot"): s for s in shots}
    notes: list[str] = []
    for r in rows:
        rec = recs.get(r.shot)
        if r.shot_source != "existing" or rec is None or r.spend_cap_shot is None \
                or float(rec.get("spend_cap_shot") or 0) == r.spend_cap_shot:
            continue
        rec["spend_cap_shot"] = r.spend_cap_shot
        notes.append(f"{r.shot}: spend cap now " + (f"${r.spend_cap_shot:.2f}." if r.spend_cap_shot else "no limit."))
    if notes:
        wd.update_project(shots=shots)
    return notes


def update_briefs(wd: Workdir, rows: list[ShotRow]) -> list[str]:
    """Shots already in the show whose CSV brief is new: record the brief and re-plan them.

    Nothing is copied again and no work is touched: only the brief in project.json changes, and the old
    plan is kept as <shot>.plan.v00N.json so the planner writes a fresh one (it needs approving again).
    A blank CSV brief never wipes a stored one. Returns notes, one per shot changed.
    """
    project = wd.read_project()
    shots = {s.get("shot"): s for s in project.get("shots", [])}
    notes: list[str] = []
    for r in rows:
        rec = shots.get(r.shot)
        if r.shot_source != "existing" or rec is None or not r.brief.strip() or rec.get("brief", "") == r.brief:
            continue
        if rec.get("brief"):
            rec["brief_history"] = [*rec.get("brief_history", []), rec["brief"]]
        rec["brief"] = r.brief
        rec["warnings"] = [w for w in rec.get("warnings", []) if not w.startswith("no brief")]
        old = archive_plan(wd, r.shot)
        notes.append(f"{r.shot}: new brief, re-planned" + (f" (old plan kept as {old})." if old else "."))
    if notes:
        wd.update_project(shots=list(shots.values()))
    return notes
