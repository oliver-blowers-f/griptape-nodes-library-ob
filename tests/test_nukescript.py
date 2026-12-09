"""Nuke scripts: wiring by name (A/B never swapped), versioned Writes, colourspace from the EXR
header, and DasGrain set up with Griptape's sample box and grain analysis."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import nukescript as nks
from ob_tools.core import regrain as rg
from ob_tools.core.cleanup import nuke
from ob_tools.core.cleanup.objects import parse_objects

# Part of a recomp Nuke saved (the artist's template): the elements (Dot7) merged over the denoised
# plate (Dot1) as A over B, then the regrain mask.
NUKE_SAVED = """Dot {
 name Dot7
}
Read {
 inputs 0
 name Read3
}
Dot {
 name Dot1
}
set N1f686300 [stack 0]
Merge2 {
 inputs 2
 name Merge4
}
set N1f685e00 [stack 0]
push $N1f686300
Dot {
 name Dot10
}
Difference {
 inputs 2
 name Difference1
}
"""


def test_wiring_reads_the_stack_as_nuke_does():
    w = nks.wiring(NUKE_SAVED)
    assert w["Merge4"] == ["Dot1", "Dot7"]  # input 0 = B = denoised plate, input 1 = A = elements
    assert w["Difference1"] == ["Dot10", "Merge4"] and w["Dot10"] == ["Dot1"]


def test_script_writes_inputs_in_order(tmp_path: Path):
    s = nks.Script(1001, 1010, 64, 32)
    b = s.node("Constant", "Bg", x=0, y=0)
    a = s.node("Constant", "Fg", x=100, y=0)
    m = nks.merge_over(s, "Over", b, a, x=0, y=100)
    nks.write(s, "Write1", m, str(tmp_path / "v001" / "x.####.exr"), x=0, y=200)
    text = s.text("test")
    w = nks.wiring(text)
    assert w["Over"] == ["Bg", "Fg"] and w["Write1"] == ["Over"]
    assert text.count("{") == text.count("}")
    with pytest.raises(ValueError, match="isn't in the script"):
        s.node("Blur", "B2", ["Nope"], x=0, y=0)


def test_next_version(tmp_path: Path):
    (tmp_path / "cleanup" / "v003").mkdir(parents=True)
    (tmp_path / "cleanup" / "v005").mkdir()
    assert nks.next_version(str(tmp_path / "cleanup" / "v003" / "sh_cleanup.####.exr")) == str(
        tmp_path / "cleanup" / "v006" / "sh_cleanup.####.exr"
    )
    assert nks.next_version("/x/comp/v009/sh_comp_v009.####.exr") == "/x/comp/v010/sh_comp_v010.####.exr"
    assert nks.next_version("/x/out/sh.####.exr") == "/x/out/sh_nuke.####.exr"


def _exr(path: Path, chroma=None) -> None:  # noqa: ANN001
    hdr = {"type": OpenEXR.scanlineimage, "compression": OpenEXR.ZIP_COMPRESSION}
    if chroma:
        hdr["chromaticities"] = chroma
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(hdr, {"R": np.zeros((4, 6), np.float32)}).write(str(path))


def test_colourspace_from_the_exr_header(tmp_path: Path):
    _exr(tmp_path / "a" / "sh.1001.exr", (0.713, 0.293, 0.165, 0.83, 0.128, 0.044, 0.32168, 0.33767))
    _exr(tmp_path / "b" / "sh.1001.exr", (0.7347, 0.2653, 0.0, 1.0, 0.0001, -0.077, 0.32168, 0.33767))
    _exr(tmp_path / "c" / "sh.1001.exr")
    assert nks.exr_colorspace(str(tmp_path / "a" / "sh.####.exr")) == "ACEScg"
    assert nks.exr_colorspace(str(tmp_path / "b" / "sh.%04d.exr")) == "ACES2065-1"
    assert nks.exr_colorspace(str(tmp_path / "c" / "sh.####.exr")) == ""
    assert nks.exr_attributes(str(tmp_path / "c" / "sh.1001.exr"), ("displayWindow",))["displayWindow"] == (0, 0, 5, 3)


def test_cleanup_script_merges_elements_over_the_plate(tmp_path: Path):
    objs = parse_objects("boom_mic: boom microphone; markers: tracking markers [x]")
    exr = str(tmp_path / "cleanup" / "v001" / "sh010_cleanup.####.exr")
    text = nuke.cleanup_script(
        exr=exr, first=1001, last=1050, width=1920, height=1080, objects=objs, shot="sh010",
        redistort_stmap="/shots/sh010/prep/lens/redistort.exr",
    )  # fmt: skip
    w = nks.wiring(text)
    assert w["Over_boom_mic"] == ["Plate", "Dot_boom_mic"]  # B = the plate, A = the element
    assert w["Over_markers"] == ["Over_boom_mic", "Dot_markers"]
    assert w["Dot_boom_mic"] == ["Premult_boom_mic"] and w["Premult_boom_mic"] == ["Fix_boom_mic"]
    assert w["Store_boom_mic"] == ["Over_markers", "Dot_boom_mic_store"]  # fixed element back in its layer
    assert w["Write_cleanup"] == ["CLEANUP_OUT"] and w["CLEANUP_OUT"] == ["Store_markers"]
    assert w["Redistort_preview"] == ["Dot_preview", "RedistortSTMap"]
    assert f'file "{(tmp_path / "cleanup" / "v002" / "sh010_cleanup.####.exr").as_posix()}"' in text
    assert " channels all" in text and "to3 boom_mic.alpha" in text and "[x]" not in text
    assert text.count("{") == text.count("}")


def test_object_replacement_script_is_named_for_its_task(tmp_path):
    objs = parse_objects("track: railway track | remove the track")
    exr = str(tmp_path / "replace" / "v002" / "sh040_replace.####.exr")
    text = nuke.cleanup_script(
        exr=exr, first=1001, last=1101, width=2560, height=1440, objects=objs, shot="sh040", task="Object Replacement"
    )
    w = nks.wiring(text)
    assert w["Write_replace"] == ["REPLACE_OUT"] and w["Plate"] == ["Dot_exr"] and w["Dot_exr"] == ["ReplaceEXR"]
    assert w["Over_track"] == ["Plate", "Dot_track"]
    assert "cleanup" not in text.lower().replace("/", " ").split("written by")[0]
    assert "Cleanup" not in text and "CLEANUP" not in text
    assert "CS Studio object replacement sh040" in text


def test_dasgrain_is_set_up_without_analyze():
    toolset = Path(__file__).with_name("test_recomp.py").read_text().split('DASGRAIN = """')[1].split('"""')[0]
    curves = [[(0.01, 0.001), (0.5, 0.02)]] * 3
    text, notes = nks.dasgrain_group(toolset, name="DasGrain", x=10, y=20, box=(1, 2, 300, 400), sample_frame=1010,
                                     cell_size=40, curves=curves)  # fmt: skip
    assert not notes
    assert text.startswith("Group {\n inputs 4\n name DasGrain\n xpos 10\n ypos 20")
    assert " box {1 2 300 400}" in text and " sample_frame 1010" in text and " scatter true" in text
    assert text.count("red {curve x0.01 0.001 x0.5 0.02}") == 3 and "{curve}" not in text
    assert "selected" not in text and text.rstrip().endswith("end_group")
    _, notes = nks.dasgrain_group(toolset.replace("red {curve}", "red {curve x0 0}"), name="D", x=0, y=0, curves=curves)
    assert any("Analyze" in n for n in notes)


def test_dasgrain_curves_measure_the_grain():
    rng = np.random.default_rng(1)
    ramp = np.linspace(0.01, 1.0, 200, dtype=np.float32)
    degr = np.broadcast_to(ramp[None, :, None], (100, 200, 3)).copy()
    plates = [degr + rng.normal(0, 0.02, degr.shape).astype(np.float32) for _ in range(3)]
    curves = rg.dasgrain_curves(plates, [degr] * 3)
    assert len(curves) == 3 and len(curves[0]) >= 15
    xs, ys = zip(*curves[0], strict=True)
    assert list(xs) == sorted(xs) and xs[0] < 0.05 and xs[-1] > 0.9
    assert np.allclose(ys, 0.02 * np.sqrt(2 / np.pi), rtol=0.15)  # mean |N(0, 0.02)|
