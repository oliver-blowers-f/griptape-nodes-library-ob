"""Object replacement: model limits, the 'name: prompt | change' brief, and the two tasks end to end
(look, then shot) on the synthetic plate from test_cleanup_job, with Nano Banana and LTX faked."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import pytest
from PIL import Image

from ob_tools.core.cleanup import brief, look, media
from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup import replace as rp
from ob_tools.core.cleanup.objects import parse_objects
from tests.test_cleanup_job import BG, FFMPEG, FFPROBE, H, N, W, _fake_sam, _rect, plate  # noqa: F401, F811 - fixture

pytestmark = pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="needs ffmpeg")

# ------------------------------------------------------------------ limits


def test_check_shot_refuses_long_shots():
    rp.check_shot(241, 24)
    with pytest.raises(rp.ReplaceError, match="at most 241"):
        rp.check_shot(242, 24)
    with pytest.raises(rp.ReplaceError):
        rp.check_shot(10, 0)


def test_clip_fps_is_held_in_ltx_range():
    assert rp.clip_fps(24) == 24
    assert rp.clip_fps(Fraction(24000, 1001)) == Fraction(24000, 1001)
    assert rp.clip_fps(50) == 30
    assert rp.clip_fps(12) == 20


@pytest.mark.parametrize(
    ("box", "frame"),
    [((100, 100, 300, 180), (2560, 1440)), ((10, 10, 60, 300), (2560, 1440)), ((0, 0, 2500, 1400), (2560, 1440))],
)
def test_snap_box_hits_a_nano_banana_aspect_and_stays_in_frame(box, frame):
    (x0, y0, x1, y1), name = rp.snap_box(*box, *frame)
    a, b = rp.ASPECTS[name]
    assert abs((x1 - x0) / (y1 - y0) / (a / b) - 1) < 0.01
    assert 0 <= x0 < x1 <= frame[0] and 0 <= y0 < y1 <= frame[1]
    if box[2] - box[0] < frame[0] // 2:  # grown around the original box, never cut into it
        assert x0 <= box[0] and y0 <= box[1] and x1 >= box[2] and y1 >= box[3]


@pytest.mark.parametrize(("w", "h"), [(400, 300), (1600, 900), (300, 400), (2400, 1350), (2100, 900), (200, 200)])
def test_ltx_size_fits_ltx(w, h):
    cw, ch = rp.ltx_size(w, h)
    assert cw % 32 == 0 and ch % 32 == 0
    assert max(cw, ch) <= rp.MAX_LONG and min(cw, ch) <= rp.MAX_SHORT
    assert abs((cw / ch) / (w / h) - 1) < 0.01  # LTX wants keyframes within 1% of the clip's aspect
    assert min(cw, ch) >= min(rp.MIN_SHORT, 2 * min(w, h)) - 32  # small crops are scaled up


def test_fit_still_crops_a_different_aspect_and_sizes_exactly(tmp_path: Path):
    src = tmp_path / "in.png"
    Image.new("RGB", (1600, 900), (10, 200, 30)).save(src)
    path, note = rp.fit_still(src, (640, 480), tmp_path / "out.png")
    assert Image.open(path).size == (640, 480) and "centre-cropped" in note
    path, note = rp.fit_still(src, (1024, 576), tmp_path / "out2.png")
    assert Image.open(path).size == (1024, 576) and note == ""


# ------------------------------------------------------------------ brief


def test_change_lines_parse_and_are_required_in_replace_mode():
    objs = parse_objects("boot: brown leather boot + boot sole | change the boot to black leather")
    assert objs[0].name == "boot" and objs[0].change == "change the boot to black leather"
    assert "|" not in objs[0].prompt and "black leather" in objs[0].describe()
    brief.check_changes("boot: brown boot | make it black")
    with pytest.raises(brief.BriefError, match="No change given for mug"):
        brief.check_changes("boot: brown boot | make it black\nmug: red mug")


def test_replace_instructions_and_reply_keep_the_change():
    text = brief.instructions("Make the boot black", "sh0050", [1, 50, 100], mode="replace")
    assert "name: prompt | change" in text and "Make the boot black" in text
    lines, _ = brief.read_reply("boot: brown leather boot | change the boot to black leather")
    assert lines == "boot: brown leather boot | change the boot to black leather"


# ------------------------------------------------------------------ both tasks end to end

GREEN = (0.1, 1.0, 0.1)


def _fake_nano_banana(still: str, out: Path) -> str:
    """Nano Banana's 'change the box to green': the still with the red box painted green, returned at
    another size (as the real model does), so save_look has to fit it."""
    img = np.asarray(Image.open(still).convert("RGB")).copy()
    red = (img[..., 0] > 150) & (img[..., 1] < 100)
    img[red] = (40, 230, 40)
    Image.fromarray(img).resize((img.shape[1] * 2, img.shape[0] * 2)).save(out)
    return str(out)


def _fake_ltx(job: cj.Job, crop: cj.Crop, look_still: str, out: Path) -> str:
    """LTX carrying the look through the shot: each crop frame with the object painted green."""
    fwd, _ = cj.view_processors(job)
    x0, y0, x1, y1 = crop.box
    frames = []
    for i in range(N):
        rgb = np.full((H, W, 3), BG, np.float32)
        rgb[:, :, 0] += np.linspace(0, 0.05, W)[None, :]
        rgb[_rect("boom", i)] = GREEN
        frames.append(media.to_uint8(cj.djob.apply_rgb(fwd, rgb[y0:y1, x0:x1].copy())))
    assert Path(look_still).is_file()
    return str(media.write_mp4(FFMPEG, out, frames, x1 - x0, y1 - y0, 24, out_size=tuple(crop.encode_size)))


def test_replacement_look_then_shot(tmp_path: Path, plate: str):  # noqa: F811
    with pytest.raises(cj.CleanupError, match="change"):
        cj.prepare(plate=plate, description="boom: red box", ffmpeg=FFMPEG, proxy_width=160, mode="replace",
                   output_pattern=str(tmp_path / "x" / "x.####.exr"))  # fmt: skip

    # --- task 1: Replacement Look
    look_out = str(tmp_path / "prep" / "replace_look" / "v001" / "sh010_replace_look.####.exr")
    job = cj.prepare(
        plate=plate,
        description="boom: red box | change the box to green",
        ffmpeg=FFMPEG,
        output_pattern=look_out,
        proxy_width=160,
        shot="sh010",
        mode="replace",
    )
    assert job.mode == "replace"
    prompt = job.items()[0]["edit_prompt"]
    assert prompt.startswith("change the box to green. Photorealistic")  # the change, then the fixed quality wording
    assert "plastic" in prompt and "film grain" in prompt
    mask = _fake_sam(job, "boom", tmp_path / "sam_boom.mp4")
    crop = cj.crop_object(job, "boom", [mask], FFMPEG)
    x0, y0, x1, y1 = crop.box
    a, b = rp.ASPECTS[crop.aspect]
    assert abs((x1 - x0) / (y1 - y0) / (a / b) - 1) < 0.01
    ew, eh = crop.encode_size
    assert ew % 32 == 0 and eh % 32 == 0 and Image.open(crop.still).size == (ew, eh)
    ready, failed = cj.edit_items(job, job.items())
    assert not failed and ready[0]["still"] == crop.still and ready[0]["aspect"] == crop.aspect
    assert ready[0]["keyframe_time"] == pytest.approx(crop.hero / 24, abs=1e-3)

    edited = _fake_nano_banana(crop.still, tmp_path / "nano.png")
    path, _ = look.save_look(job, "boom", edited)
    assert Image.open(path).size == (ew, eh)
    pattern, notes, missing = look.write_look(job, job.output_pattern, ["boom"])
    assert not missing and "boom" in notes[0]
    number = job.frames[crop.hero][0]
    exr = OpenEXR.File(pattern.replace("####", str(number)), separate_channels=True)
    ch = {k: np.asarray(v.pixels, np.float32) for k, v in exr.channels().items()}
    ry, rx = _rect("boom", crop.hero)
    assert float(ch["G"][ry, rx].mean()) > 0.5 > float(ch["R"][ry, rx].mean())  # the look is green
    assert float(ch["PLATE.R"][ry, rx].mean()) > 1.0 and "boom.A" in ch
    assert len(list(Path(pattern).parent.glob("*.exr"))) == 1  # one frame per still
    record = json.loads((Path(pattern).parent / look.LOOK_FILE).read_text())
    assert record["objects"]["boom"]["frame"] == number

    # --- task 2: Object Replacement, its input the approved look output
    out = str(tmp_path / "prep" / "replace" / "v001" / "sh010_replace.####.exr")
    job2, items, failed = look.video_items(pattern, out, "sh010")
    assert not failed and [i["name"] for i in items] == ["boom"]
    assert items[0]["look_still"] == path and items[0]["keyframe_time"] == record["objects"]["boom"]["keyframe_time"]
    assert job2.output_pattern == out
    assert items[0]["clip_seconds"] == pytest.approx(N / 24, abs=1e-3)
    video = _fake_ltx(job2, crop, items[0]["look_still"], tmp_path / "ltx.mp4")
    cj.make_element(job2, "boom", video, FFMPEG, FFPROBE, grow=3, softness=4)
    result = cj.merge(job2)
    assert result.used == ["boom"] and Path(result.nuke_script).is_file()
    assert Path(job2.work_dir) != Path(job.work_dir)  # the approved look's folder is left alone
    assert not list(job.object_dir("boom").glob("boom.*.exr"))
    ch = OpenEXR.File(result.output_pattern.replace("####", "1004"), separate_channels=True).channels()
    ry, rx = _rect("boom", 3)
    assert float(np.asarray(ch["G"].pixels, np.float32)[ry, rx].mean()) > 0.5


def test_video_items_needs_a_look(tmp_path: Path):
    with pytest.raises(look.LookError, match="look.json"):
        look.video_items(str(tmp_path / "nothing.####.exr"), "", "sh010")
