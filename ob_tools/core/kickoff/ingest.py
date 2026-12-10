"""Ingest: copy each shot's plate and elements into the working directory's read-only publish area.

The plate becomes publish/<shot>/plate/v001/<shot>_plate.####.exr (padding and extension kept),
elements go to publish/<shot>/elements/v001/ under their own names. `test_frames` keeps only that
many frames of every sequence from the shot's first frame (Oliver: 10 frames per shot while
testing); 0 or None copies the whole range.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ob_tools.core.kickoff.shots import ShotRow
from ob_tools.core.kickoff.workdir import Workdir, frame_range, publish_copy

DEFAULT_TEST_FRAMES = 24
# FLUX Video Edit refuses clips under 17 frames (about 0.7 s), so a test ingest never goes below this.
MIN_TEST_FRAMES = 24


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
    plate = publish_copy([row.plate_path], wd.publish_dir(row.shot, "plate"), rename=f"{row.shot}_plate",
                         first=row.first_frame, last=row.last_frame, max_frames=limit)[0]
    first, last, count = frame_range(plate)
    elements: list[str] = []
    if row.elements:
        say(f"{row.shot}: copying {len(row.elements)} element(s)")
        elements = publish_copy(row.elements, wd.publish_dir(row.shot, "elements"), max_frames=limit)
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
        shots[ing.shot] = {**shots.get(ing.shot, {}), **row.to_dict(), **ing.to_dict()}
    wd.update_project(shots=list(shots.values()), test_frames=test_frames or 0)
    return done
