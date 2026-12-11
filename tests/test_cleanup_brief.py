"""Client notes -> agent prompt and reference image -> agent reply -> object list."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import pytest
from PIL import Image

from ob_tools.core.cleanup import brief
from ob_tools.core.cleanup.objects import parse_objects


def test_instructions_carry_the_notes_shot_and_frames():
    text = brief.instructions("Please remove the buoys", "pine_001_0020", [1001, 1023, 1045])
    assert "Please remove the buoys" in text and "pine_001_0020" in text and "1001, 1023, 1045" in text
    with pytest.raises(brief.BriefError):
        brief.instructions("  ", "x", [])


def test_read_reply_keeps_object_lines_and_skips():
    reply = """Here is the list:
```
buoy_left: left orange buoy.
- Buoy Right: "right orange buoy"
rope_left: rope tied to the left orange buoy
# skipped: "make the sky bluer" is a grade, not a removal
```
Let me know if you need anything else."""
    description, skipped = brief.read_reply(reply)
    assert description.splitlines() == [
        "buoy_left: left orange buoy",
        "buoy_right: right orange buoy",
        "rope_left: rope tied to the left orange buoy",
    ]
    assert skipped == ['"make the sky bluer" is a grade, not a removal']
    assert [o.name for o in parse_objects(description)] == ["buoy_left", "buoy_right", "rope_left"]


def test_read_reply_with_nothing_to_remove_fails_with_the_reason():
    with pytest.raises(brief.BriefError, match="grade"):
        brief.read_reply("# skipped: warmer grade requested, nothing to remove")


def test_pick_frames():
    frames = [(1001 + i, Path(f"{i}.exr")) for i in range(45)]
    assert [f for f, _ in brief.pick_frames(frames)] == [1001, 1023, 1045]
    assert len(brief.pick_frames(frames[:2])) == 2


def test_reference_sheet(tmp_path: Path):
    for i in range(5):
        rgb = np.full((60, 100, 3), 0.18 * (i + 1), np.float32)
        header = {"colorspace": "ACEScg", "framesPerSecond": Fraction(24), "compression": OpenEXR.ZIP_COMPRESSION}
        OpenEXR.File(header, {"RGB": rgb.astype(np.float16)}).write(str(tmp_path / f"p.{1001 + i}.exr"))
    out, frames = brief.reference_sheet(str(tmp_path / "p.####.exr"), tmp_path / "w" / "brief.jpg", width=200)
    assert frames == [1001, 1003, 1005]
    img = Image.open(out)
    assert img.width == 200 and img.height == 3 * 120 + 12


def test_read_reply_drops_the_same_object_given_twice():
    # a removal folded into Object Replacement plus the agent's own line for it: one bug, not bug + bug_2
    description, _ = brief.read_reply(
        "bug: small black beetle | remove the small black beetle and fill in the bark where it was\n"
        "handprint: dark red handprint | faint pale red handprint\n"
        "bug: small black beetle | remove the small black beetle and fill in the background where it was"
    )
    assert [line.split(":")[0] for line in description.splitlines()] == ["bug", "handprint"]
    assert "bark" in description
    # two different things under one name are still both kept
    description, _ = brief.read_reply("rail: steel rail on the left\nrail: steel rail on the right")
    assert [line.split(":")[0] for line in description.splitlines()] == ["rail", "rail_2"]
