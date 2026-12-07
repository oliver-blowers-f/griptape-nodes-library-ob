"""Cleanup job end to end on a synthetic plate: prepare -> crop -> element -> merge.

SAM 3 and the video edit model are faked: masks are drawn where the objects are, and the "edited"
clip is the crop clip with the object painted out in background grey.
"""

from __future__ import annotations

import shutil
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup import media
from ob_tools.core.cleanup.combine import ELEMENTS_ATTR

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
pytestmark = pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="needs ffmpeg")

W, H, N = 320, 192, 8
BG = 0.18
OBJECTS = {"boom": (40, 30, 30), "marker": (220, 120, 16)}  # name -> x, y, size (moves +2 px a frame)


def _rect(name: str, i: int) -> tuple[slice, slice]:
    x, y, s = OBJECTS[name]
    return slice(y, y + s), slice(x + 2 * i, x + 2 * i + s)


@pytest.fixture()
def plate(tmp_path: Path) -> str:
    d = tmp_path / "plates" / "sh010"
    d.mkdir(parents=True)
    for i in range(N):
        rgb = np.full((H, W, 3), BG, np.float32)
        rgb[:, :, 0] += np.linspace(0, 0.05, W)[None, :]  # a gentle gradient so it isn't flat
        rgb[_rect("boom", i)] = (1.5, 0.1, 0.1)
        rgb[_rect("marker", i)] = (0.05, 0.05, 1.2)
        header = {"colorspace": "ACEScg", "framesPerSecond": Fraction(24), "compression": OpenEXR.ZIP_COMPRESSION}
        OpenEXR.File(header, {"RGB": rgb.astype(np.float16)}).write(str(d / f"sh010_plate.{1001 + i}.exr"))
    return str(d / "sh010_plate.####.exr")


def _fake_sam(job: cj.Job, name: str, out: Path) -> str:
    pw, ph = job.proxy_size
    sx, sy = pw / W, ph / H
    frames = []
    for i in range(N):
        m = np.zeros((H, W), np.uint8)
        m[_rect(name, i)] = 255
        small = m[(np.arange(ph) / sy).astype(int)][:, (np.arange(pw) / sx).astype(int)]
        frames.append(np.repeat(small[..., None], 3, axis=-1))
    return str(media.write_mp4(FFMPEG, out, frames, pw, ph, 24))


def _fake_edit(job: cj.Job, crop: cj.Crop, out: Path) -> str:
    """The crop clip with the object area filled from a clean frame of the plate (display-referred)."""
    fwd, _ = cj.view_processors(job)
    x0, y0, x1, y1 = crop.box
    clean = np.full((H, W, 3), BG, np.float32)
    clean[:, :, 0] += np.linspace(0, 0.05, W)[None, :]
    disp = media.to_uint8(cj.djob.apply_rgb(fwd, clean[y0:y1, x0:x1].copy()))
    ew, eh = crop.encode_size
    return str(media.write_mp4(FFMPEG, out, [disp] * N, x1 - x0, y1 - y0, 24, out_size=(ew, eh)))


def test_cleanup_end_to_end(tmp_path: Path, plate: str):
    job = cj.prepare(
        plate=plate,
        description="boom: remove the boom mic; marker: tracking marker",
        ffmpeg=FFMPEG,
        output_pattern=str(tmp_path / "prep" / "cleanup" / "v001" / "sh010_cleanup.####.exr"),
        proxy_width=160,
        shot="sh010",
    )
    assert Path(job.proxy_video).is_file()
    assert media.probe_size(FFPROBE, job.proxy_video) == (160, 96, N)
    assert [i["name"] for i in job.items()] == ["boom", "marker"]
    assert "boom mic" in job.items()[0]["edit_prompt"]
    assert cj.load_job(job.job_path).objects == job.objects

    for name in ("boom", "marker"):
        mask = _fake_sam(job, name, tmp_path / f"sam_{name}.mp4")
        crop = cj.crop_object(job, name, [mask], FFMPEG, max_edit_size=256)
        assert Path(crop.video).is_file()
        x0, y0, x1, y1 = crop.box
        assert (x1 - x0) % 32 == 0 and 0 <= x0 and x1 <= W and 0 <= y0 and y1 <= H
        edited = _fake_edit(job, crop, tmp_path / f"edit_{name}.mp4")
        pattern, _ = cj.make_element(job, name, edited, FFMPEG, FFPROBE, grow=3, softness=4)
        assert Path(pattern.replace("####", "1001")).is_file()

    result = cj.merge(job)
    assert result.used == ["boom", "marker"] and not result.missing
    out = OpenEXR.File(result.output_pattern.replace("####", "1004"), separate_channels=True)
    ch = {k: np.asarray(v.pixels, np.float32) for k, v in out.channels().items()}
    assert out.header()[ELEMENTS_ATTR] == "boom,marker"
    # Objects are gone from the comp...
    by, bx = _rect("boom", 3)
    assert abs(float(ch["R"][by, bx].mean()) - BG) < 0.05
    my, mx = _rect("marker", 3)
    assert abs(float(ch["B"][my, mx].mean()) - BG) < 0.05
    # ...the plate is untouched away from them, and kept as PLATE
    assert np.allclose(ch["R"][150:, :20], ch["PLATE.R"][150:, :20])
    assert float(ch["PLATE.R"][by, bx].mean()) > 1.0
    assert float(ch["boom.A"][by, bx].min()) > 0.99
    assert not any(c.startswith("MATTES.") for c in ch)
    script = Path(result.nuke_script).read_text()
    assert "Over_boom" in script and "Over_marker" in script

    # Drop one and rebuild: marker comes back in the comp
    again = cj.merge(job, drop=["marker"])
    assert again.used == ["boom"]
    out2 = OpenEXR.File(again.output_pattern.replace("####", "1004"), separate_channels=True).channels()
    assert float(np.asarray(out2["B"].pixels, np.float32)[my, mx].mean()) > 1.0


def test_missing_element_is_left_out(tmp_path: Path, plate: str):
    job = cj.prepare(plate=plate, description="boom; marker", ffmpeg=FFMPEG,
                     output_pattern=str(tmp_path / "out" / "c.####.exr"), proxy_width=160)  # fmt: skip
    with pytest.raises(cj.CleanupError, match="No cleanup elements"):
        cj.merge(job)
    mask = _fake_sam(job, "boom", tmp_path / "m.mp4")
    crop = cj.crop_object(job, "boom", [mask], FFMPEG)
    cj.make_element(job, "boom", _fake_edit(job, crop, tmp_path / "e.mp4"), FFMPEG, FFPROBE)
    result = cj.merge(job)
    assert result.used == ["boom"] and result.missing == ["marker"]
    assert "Not in the comp: marker" in Path(result.nuke_script).read_text()


def test_bad_inputs(tmp_path: Path, plate: str):
    with pytest.raises(cj.CleanupError, match="frame token"):
        cj.prepare(plate=plate, description="x", ffmpeg=FFMPEG, output_pattern=str(tmp_path / "a.exr"))
    job = cj.prepare(plate=plate, description="boom", ffmpeg=FFMPEG, output_pattern=str(tmp_path / "o" / "c.####.exr"))
    with pytest.raises(cj.CleanupError, match="found nothing"):
        cj.crop_object(job, "boom", [], FFMPEG)
    with pytest.raises(cj.CleanupError, match="No object named"):
        cj.crop_object(job, "nope", ["x"], FFMPEG)
    assert cj.item_name({"name": "boom"}) == "boom" and cj.item_name('{"name": "a"}') == "a"


def test_default_output_next_to_plate(plate: str):
    out = cj.default_output(plate, "sh010")
    assert out.endswith("plates/cleanup/sh010_cleanup.####.exr")


def test_rerun_keeps_finished_objects(tmp_path: Path, plate: str):
    out = str(tmp_path / "out" / "c.####.exr")
    job = cj.prepare(plate=plate, description="boom; marker", ffmpeg=FFMPEG, output_pattern=out, proxy_width=160)
    crop = cj.crop_object(job, "boom", [_fake_sam(job, "boom", tmp_path / "m.mp4")], FFMPEG)
    cj.make_element(job, "boom", _fake_edit(job, crop, tmp_path / "e.mp4"), FFMPEG, FFPROBE)

    again = cj.prepare(plate=plate, description="boom; marker", ffmpeg=FFMPEG, output_pattern=out, proxy_width=160)
    assert [i["name"] for i in again.items(pending_only=True)] == ["marker"]
    assert any("kept finished" in n for n in again.notes)

    changed = cj.prepare(plate=plate, description="boom: boom pole; marker", ffmpeg=FFMPEG, output_pattern=out)
    assert [i["name"] for i in changed.items(pending_only=True)] == ["boom", "marker"]


def _fake_edit_only(job: cj.Job, crop: cj.Crop, name: str, out: Path) -> str:
    """The crop clip with only `name` painted out (the other object left as it is), display-referred."""
    fwd, _ = cj.view_processors(job)
    x0, y0, x1, y1 = crop.box
    frames = []
    for i, (_, path) in enumerate(job.frames):
        _, rgb = cj.read_plate(path)
        clean = np.full((H, W, 3), BG, np.float32)
        clean[:, :, 0] += np.linspace(0, 0.05, W)[None, :]
        rgb[_rect(name, i)] = clean[_rect(name, i)]
        frames.append(media.to_uint8(cj.djob.apply_rgb(fwd, rgb[y0:y1, x0:x1].copy())))
    ew, eh = crop.encode_size
    return str(media.write_mp4(FFMPEG, out, frames, x1 - x0, y1 - y0, 24, out_size=(ew, eh)))


def _fake_sam_both(job: cj.Job, out: Path) -> str:
    """A detector that finds both objects whatever it is asked for."""
    pw, ph = job.proxy_size
    sx, sy = pw / W, ph / H
    frames = []
    for i in range(N):
        m = np.zeros((H, W), np.uint8)
        m[_rect("boom", i)] = 255
        m[_rect("marker", i)] = 255
        small = m[(np.arange(ph) / sy).astype(int)][:, (np.arange(pw) / sx).astype(int)]
        frames.append(np.repeat(small[..., None], 3, axis=-1))
    return str(media.write_mp4(FFMPEG, out, frames, pw, ph, 24))


def test_mask_with_both_objects_keeps_only_the_removed_one(tmp_path: Path, plate: str):
    job = cj.prepare(plate=plate, description="boom; marker", ffmpeg=FFMPEG,
                     output_pattern=str(tmp_path / "out" / "c.####.exr"), proxy_width=160)  # fmt: skip
    both = _fake_sam_both(job, tmp_path / "sam_both.mp4")
    for name in ("boom", "marker"):
        crop = cj.crop_object(job, name, [both], FFMPEG, max_edit_size=320)
        edited = _fake_edit_only(job, crop, name, tmp_path / f"edit_{name}.mp4")
        _, note = cj.make_element(job, name, edited, FFMPEG, FFPROBE, grow=3, softness=4)
        assert "left out" in note
    result = cj.merge(job)
    ch = OpenEXR.File(result.output_pattern.replace("####", "1004"), separate_channels=True).channels()
    by, bx = _rect("boom", 3)
    my, mx = _rect("marker", 3)
    # each element covers only its own object...
    assert float(np.asarray(ch["boom.A"].pixels, np.float32)[my, mx].max()) < 0.01
    assert float(np.asarray(ch["marker.A"].pixels, np.float32)[by, bx].max()) < 0.01
    # ...so the later element no longer pastes the boom back over its cleanup
    assert abs(float(np.asarray(ch["R"].pixels, np.float32)[by, bx].mean()) - BG) < 0.05
    assert abs(float(np.asarray(ch["B"].pixels, np.float32)[my, mx].mean()) - BG) < 0.05


# --- mask / matte guards -------------------------------------------------------------------------


def test_outlier_frames_finds_jumps_but_not_wobble():
    total = 1000.0
    # a small mask that wobbles 2x is fine; one that jumps to 40% of the frame is not
    areas = [5, 6, 10, 5, 400, 410, 6, 5]
    assert cj.outlier_frames(areas, total) == [4, 5]
    assert cj.outlier_frames([5, 6, 12, 5, 6], total) == []
    assert cj.outlier_frames([0, 0, 400], total) == []  # too few frames to judge


def test_nearest_good_prefers_earlier_on_a_tie():
    assert cj.nearest_good(6, [2, 3]) == {2: 1, 3: 4}
    assert cj.nearest_good(3, [0]) == {0: 1}
    assert cj.nearest_good(2, [0, 1]) == {}


def test_frame_list():
    assert cj._frame_list([0, 1, 2, 6], 1001) == "1001-1003, 1007"


def _fake_sam_jumps(job: cj.Job, name: str, out: Path, jump: set[int]) -> str:
    """The object's mask, but on the `jump` frames most of the frame (the background) as well."""
    pw, ph = job.proxy_size
    sx, sy = pw / W, ph / H
    frames = []
    for i in range(N):
        m = np.zeros((H, W), np.uint8)
        m[_rect(name, i)] = 255
        if i in jump:
            m[H // 3 :, :] = 255
        small = m[(np.arange(ph) / sy).astype(int)][:, (np.arange(pw) / sx).astype(int)]
        frames.append(np.repeat(small[..., None], 3, axis=-1))
    return str(media.write_mp4(FFMPEG, out, frames, pw, ph, 24))


def test_crop_ignores_frames_where_the_mask_grabs_the_background(tmp_path: Path, plate: str):
    job = cj.prepare(plate=plate, description="boom", ffmpeg=FFMPEG,
                     output_pattern=str(tmp_path / "out" / "c.####.exr"), proxy_width=160)  # fmt: skip
    clean = cj.crop_object(job, "boom", [_fake_sam(job, "boom", tmp_path / "c.mp4")], FFMPEG)
    crop = cj.crop_object(job, "boom", [_fake_sam_jumps(job, "boom", tmp_path / "m.mp4", {5})], FFMPEG)
    assert crop.box == clean.box  # the box is around the boom, not the frame
    assert "1006" in crop.note


def test_crop_refuses_a_mask_that_is_mostly_background(tmp_path: Path, plate: str):
    job = cj.prepare(plate=plate, description="boom", ffmpeg=FFMPEG,
                     output_pattern=str(tmp_path / "out" / "c.####.exr"), proxy_width=160)  # fmt: skip
    sam = _fake_sam_jumps(job, "boom", tmp_path / "m.mp4", set(range(N)))
    with pytest.raises(cj.CleanupError, match="background"):
        cj.crop_object(job, "boom", [sam], FFMPEG)
    crop = cj.crop_object(job, "boom", [sam], FFMPEG, max_mask_fraction=0)  # 0 = no limit
    assert crop.box[2] - crop.box[0] > W * 0.9


def _fake_edit_everything(job: cj.Job, crop: cj.Crop, out: Path, changed: set[int]) -> str:
    """Removes the marker; on the `changed` frames it also regenerates the whole crop (with the boom)."""
    fwd, _ = cj.view_processors(job)
    x0, y0, x1, y1 = crop.box
    frames = []
    for i in range(N):
        img = np.full((H, W, 3), BG, np.float32)
        img[:, :, 0] += np.linspace(0, 0.05, W)[None, :]
        img[_rect("boom", i)] = (1.5, 0.1, 0.1)
        if i in changed:
            img = img * 1.6 + 0.05  # every pixel different
            img[_rect("boom", i)] = (1.5, 0.1, 0.1)
        frames.append(media.to_uint8(cj.djob.apply_rgb(fwd, img[y0:y1, x0:x1].copy())))
    ew, eh = crop.encode_size
    return str(media.write_mp4(FFMPEG, out, frames, x1 - x0, y1 - y0, 24, out_size=(ew, eh)))


def test_later_element_keeps_off_earlier_objects_and_matte_jumps(tmp_path: Path, plate: str):
    job = cj.prepare(plate=plate, description="boom; marker", ffmpeg=FFMPEG,
                     output_pattern=str(tmp_path / "out" / "c.####.exr"), proxy_width=160)  # fmt: skip
    crop = cj.crop_object(job, "boom", [_fake_sam(job, "boom", tmp_path / "b.mp4")], FFMPEG)
    cj.make_element(job, "boom", _fake_edit(job, crop, tmp_path / "eb.mp4"), FFMPEG, FFPROBE, grow=3, softness=4)
    # The marker's mask is mostly background on frame 1005, and its edit regenerated the whole frame
    # (boom included) on that frame.
    sam = _fake_sam_jumps(job, "marker", tmp_path / "m.mp4", {4})
    crop = cj.crop_object(job, "marker", [sam], FFMPEG, padding=3.0)
    edited = _fake_edit_everything(job, crop, tmp_path / "em.mp4", {4})
    _, note = cj.make_element(job, "marker", edited, FFMPEG, FFPROBE, grow=3, softness=4, extend_to_changes=False)
    result = cj.merge(job)
    for frame in (1004, 1005):
        ch = OpenEXR.File(result.output_pattern.replace("####", str(frame)), separate_channels=True).channels()
        by, bx = _rect("boom", frame - 1001)
        a = np.asarray(ch["marker.A"].pixels, np.float32)
        assert float(a[by, bx].max()) < 0.01  # never over the boom
        assert float((a > 0.5).mean()) < 0.1  # and not most of the frame on 1005
        assert abs(float(np.asarray(ch["R"].pixels, np.float32)[by, bx].mean()) - BG) < 0.05  # boom stays gone


def test_edit_items_split_ready_from_failed(tmp_path: Path, plate: str):
    """v003's Cleanup Ready: only objects with a crop and no failure reach the paid edit loop."""
    job = cj.prepare(
        plate=plate,
        description="boom: remove the boom mic; marker: tracking marker",
        ffmpeg=FFMPEG,
        output_pattern=str(tmp_path / "out" / "sh010_cleanup.####.exr"),
        proxy_width=160,
    )
    items = job.items()
    crop = cj.crop_object(job, "boom", [_fake_sam(job, "boom", tmp_path / "sam_boom.mp4")], FFMPEG, max_edit_size=256)
    assert Path(crop.mask_video).is_file()
    cj.mark_failed(job, "marker", "SAM 3 found nothing for 'tracking marker'", overwrite=True)
    cj.mark_failed(job, "marker", "crop failed later")  # keeps the first (the mask node's) reason
    ready, failed = cj.edit_items(job, items)
    assert [r["name"] for r in ready] == ["boom"]
    assert ready[0]["crop_video"] == crop.video and ready[0]["crop_mask_video"] == crop.mask_video
    assert ready[0]["job"] == job.job_path and ready[0]["edit_prompt"]
    assert failed == [("marker", "SAM 3 found nothing for 'tracking marker'")]

    cj.reset_object(job, "marker")
    cj.reset_object(job, "boom")
    ready, failed = cj.edit_items(job, items)
    assert not ready
    assert failed == [("boom", "no mask or crop (see the log)"), ("marker", "no mask or crop (see the log)")]


def test_edit_size_stays_within_what_flux_returns_unchanged():
    assert cj.edit_size(608, 608) == (608, 608)  # small crops go as they are
    for w, h in [(2560, 1024), (2560, 1440), (1920, 602), (3000, 400)]:
        ew, eh = cj.edit_size(w, h)
        assert ew % 32 == 0 and eh % 32 == 0
        assert ew * eh <= cj.EDIT_MAX_PIXELS
        assert abs((ew / eh) / (w / h) - 1) < 0.06
    assert cj.edit_size(4000, 300, max_side=1920)[0] <= 1920


def test_model_crop_puts_a_centre_cropped_result_back_unstretched():
    # FLUX returned 1472x576 for a 1920x768 clip of a 2560x1024 crop: full width, middle rows only
    x, y, cw, ch = cj.model_crop(1472, 576, 1920, 768, 2560, 1024)
    assert (x, cw) == (0, 2560)
    assert 1000 < ch < 1024 and y == (1024 - ch) // 2
    assert cj.model_crop(1280, 512, 1920, 768, 2560, 1024) is None  # same aspect: plain scaling
    assert cj.model_crop(608, 608, 608, 608, 608, 608) is None


def test_tile_spans_split_a_wide_crop_to_full_resolution():
    # PINE_0040's track: 1920x768 would go at 1408x544; two tiles of 1024x768 go at full size.
    tiles = cj.tile_spans(1920, 768, max_tiles=3)
    assert tiles == [(0, 0, 1024, 768), (896, 0, 1920, 768)]
    for x0, y0, x1, y1 in tiles:
        assert cj.edit_size(x1 - x0, y1 - y0) == (x1 - x0, y1 - y0)
    assert tiles[0][2] - tiles[1][0] >= cj.TILE_OVERLAP
    assert cj.tile_spans(1920, 768, max_tiles=1) == []  # off
    assert cj.tile_spans(1024, 640, max_tiles=3) == []  # already full size
    tall = cj.tile_spans(768, 1920, max_tiles=3)
    assert all(t[0] == 0 and t[2] == 768 for t in tall) and tall[-1][3] == 1920


def test_tile_weights_add_up_to_one():
    spans = [(0, 1056), (864, 1920)]
    w = cj.tile_weights(spans, 1920)
    assert np.allclose(w[0] + w[1], 1.0)
    assert w[0][0] == 1.0 and w[1][-1] == 1.0 and w[0][1500] == 0.0
    assert 0.4 < w[0][960] < 0.6  # middle of the overlap


def test_tiled_crop_is_edited_per_tile_and_joined(tmp_path: Path, plate: str):
    job = cj.prepare(
        plate=plate,
        description="boom: remove the boom mic",
        ffmpeg=FFMPEG,
        output_pattern=str(tmp_path / "out" / "sh010_cleanup.####.exr"),
        proxy_width=160,
    )
    mask = _fake_sam(job, "boom", tmp_path / "sam_boom.mp4")
    crop = cj.crop_object(job, "boom", [mask], FFMPEG, max_edit_size=128, max_tiles=2)
    assert len(crop.tiles) == 2 and "tiles" in crop.note
    ready, _ = cj.edit_items(job, job.items())
    used = [t for t in crop.tiles if not t["empty"]]
    assert [r.get("tile") for r in ready] == [t["index"] for t in used]
    assert all(Path(r["crop_video"]).is_file() and Path(r["crop_mask_video"]).is_file() for r in ready)

    fwd, _ = cj.view_processors(job)
    clean = np.full((H, W, 3), BG, np.float32)
    clean[:, :, 0] += np.linspace(0, 0.05, W)[None, :]
    disp = media.to_uint8(cj.djob.apply_rgb(fwd, clean))
    bx0, by0 = crop.box[:2]
    for k, t in enumerate(used):
        x0, y0, x1, y1 = t["box"]
        patch = disp[by0 + y0 : by0 + y1, bx0 + x0 : bx0 + x1].copy()
        out = tmp_path / f"edit_tile{k}.mp4"
        media.write_mp4(FFMPEG, out, [patch] * N, x1 - x0, y1 - y0, 24, out_size=tuple(t["encode_size"]))
        done, missing = cj.add_tile_edit(job, "boom", t["index"], str(out))
        assert done == (k == len(used) - 1)
    stitched, note = cj.stitch_tiles(job, "boom", FFMPEG, FFPROBE)
    x0, y0, x1, y1 = crop.box
    assert media.probe_size(FFPROBE, stitched)[:2] == (x1 - x0, y1 - y0)
    assert "tile" in note
    pattern, enote = cj.make_element(job, "boom", stitched, FFMPEG, FFPROBE, grow=3, softness=4)
    assert "centre-cropped" not in enote
    result = cj.merge(job)
    ch = OpenEXR.File(result.output_pattern.replace("####", "1004"), separate_channels=True).channels()
    ry, rx = _rect("boom", 3)
    assert abs(float(np.asarray(ch["R"].pixels, np.float32)[ry, rx].mean()) - BG) < 0.05

    cj.reset_object(job, "boom")
    assert not (job.object_dir("boom") / cj.TILE_EDITS).exists()
