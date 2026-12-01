"""Cleanup core: object list parsing, mask helpers, multilayer EXR combine/rebuild, Nuke script."""

from __future__ import annotations

import numpy as np
import OpenEXR
import pytest

from ob_tools.core.cleanup import combine, masks, nuke
from ob_tools.core.cleanup.objects import ObjectListError, parse_objects

# --- objects -----------------------------------------------------------------------------------


def test_parse_named_and_unnamed_objects():
    objs = parse_objects("boom_mic: remove the boom microphone top left; tracking markers on the wall\nRemove C-stand")
    assert [o.name for o in objs] == ["boom_mic", "tracking_markers_wall", "c_stand"]
    assert objs[0].prompt == "the boom microphone top left"
    assert objs[2].prompt == "C-stand"


def test_parse_dedupes_auto_names_and_avoids_reserved():
    objs = parse_objects("marker; marker; plate: the plate light")
    assert [o.name for o in objs] == ["marker", "marker_2", "plate_obj"]


def test_parse_duplicate_explicit_names_fail():
    with pytest.raises(ObjectListError, match="Two objects"):
        parse_objects("a: one thing; a: another")


def test_parse_empty_fails():
    with pytest.raises(ObjectListError):
        parse_objects(" ;\n ")


def test_colon_inside_long_text_is_not_a_name():
    objs = parse_objects("remove the sign that reads: EXIT and its bracket on the far left of the frame please")
    assert len(objs) == 1 and objs[0].name.startswith("sign")


# --- masks -------------------------------------------------------------------------------------


def _dot(h=64, w=96, x=40, y=20, r=3):
    m = np.zeros((h, w), np.float32)
    m[y - r : y + r, x - r : x + r] = 1
    return m


def test_components_splits_separate_blobs():
    m = np.zeros((20, 30), np.float32)
    m[2:6, 2:6] = 1
    m[10:18, 20:28] = 1
    m[6, 6] = 1  # touches the first blob diagonally
    parts = masks.components(m)
    assert len(parts) == 2
    assert parts[0].sum() == 64 and parts[1].sum() == 17
    assert masks.components(np.zeros((4, 4))) == []


def test_dilate_and_feather():
    m = _dot()
    d = masks.dilate(m, 2)
    assert d.sum() == (6 + 4) ** 2
    f = masks.feather(d, 6)
    assert 0 < f.max() <= 1 and f[20, 40] > 0.9 and f[0, 0] == 0


def test_bbox_crop_and_hero():
    seq = np.stack([_dot(x=30), _dot(x=50, r=5), np.zeros((64, 96), np.float32)])
    box = masks.bounding_box(seq)
    assert (box.x0, box.x1) == (27, 55)
    crop = masks.crop_box(box, 96, 64, multiple=32, minimum=32)
    assert crop.width % 32 == 0 and crop.height % 32 == 0
    assert 0 <= crop.x0 and crop.x1 <= 96 and 0 <= crop.y0 and crop.y1 <= 64
    assert crop.x0 <= box.x0 and crop.x1 >= box.x1
    assert masks.hero_frame(seq) == 1
    with pytest.raises(ValueError):
        masks.crop_box(masks.bounding_box(np.zeros((2, 8, 8))), 8, 8)


def test_crop_paste_roundtrip():
    img = np.random.default_rng(0).random((64, 96, 3)).astype(np.float32)
    box = masks.Box(10, 5, 42, 37)
    patch = masks.crop(img, box) * 0
    out = masks.paste(img, patch, box)
    assert out[5:37, 10:42].sum() == 0 and np.array_equal(out[:5], img[:5])


# --- combine -----------------------------------------------------------------------------------


def _plate(h=16, w=24):
    return np.full((h, w, 3), 0.18, np.float32)


def _element(value, region, h=16, w=24):
    matte = np.zeros((h, w), np.float32)
    matte[region] = 1
    return masks.element_rgba(np.full((h, w, 3), value, np.float32), matte), matte


def test_write_and_rebuild(tmp_path):
    a, ma = _element(1.0, (slice(0, 8), slice(0, 8)))
    b, mb = _element(0.5, (slice(8, 16), slice(8, 16)))
    header = {"dataWindow": ((-4, -2), (19, 13)), "displayWindow": ((0, 0), (15, 11)), "prepbuddy/source": "x"}
    path = combine.write_frame(
        tmp_path / "c.1001.exr", _plate(), {"boom": a, "marker": b}, {"boom": ma, "marker": mb}, header=header
    )
    exr = OpenEXR.File(str(path), separate_channels=True)
    ch = exr.channels()
    assert {"R", "G", "B", "A", "PLATE.R", "MATTES.boom", "boom.A", "marker.R"} <= set(ch)
    assert exr.header()["dataWindow"][0][0] == -4
    assert exr.header()[combine.ELEMENTS_ATTR] == "boom,marker"
    assert float(ch["R"].pixels[0, 0]) == 1.0 and float(ch["R"].pixels[12, 12]) == 0.5
    assert float(ch["R"].pixels[0, 20]) == pytest.approx(0.18, abs=1e-3)

    used = combine.rebuild_frame(path, tmp_path / "r.1001.exr", drop=["boom"])
    assert used == ["marker"]
    re = OpenEXR.File(str(tmp_path / "r.1001.exr"), separate_channels=True)
    assert float(re.channels()["R"].pixels[0, 0]) == pytest.approx(0.18, abs=1e-3)
    assert "boom.R" in re.channels()  # kept so it can be put back
    assert re.header()[combine.ELEMENTS_ATTR] == "marker"

    with pytest.raises(combine.CombineError, match="No element named"):
        combine.rebuild_frame(path, tmp_path / "x.exr", drop=["nope"])


def test_combine_rejects_bad_shapes_and_names():
    a, _ = _element(1.0, (slice(0, 2), slice(0, 2)))
    with pytest.raises(combine.CombineError):
        combine.build_channels(_plate(8, 8), {"boom": a})
    with pytest.raises(combine.CombineError):
        combine.build_channels(_plate(), {"rgba": a})


# --- nuke --------------------------------------------------------------------------------------


def test_nuke_script_has_a_merge_per_object():
    objs = parse_objects("boom_mic: boom microphone; markers: tracking markers [x]")
    script = nuke.cleanup_script(
        exr="/shots/sh010/prep/cleanup/v001/sh010_cleanup.####.exr",
        first=1001,
        last=1050,
        width=1920,
        height=1080,
        objects=objs,
        shot="sh010",
        redistort_stmap="/shots/sh010/prep/lens/redistort.exr",
    )
    assert script.count("Merge2 {") == 2
    assert "in boom_mic" in script and "name Over_markers" in script
    assert "STMap {" in script and "[x]" not in script
    assert script.count("{") == script.count("}")


def test_detector_prompt():
    from ob_tools.core.cleanup.objects import detector_prompt

    assert detector_prompt("Buoy") == "buoy."
    assert detector_prompt("  orange  Buoy . ") == "orange buoy."
    assert detector_prompt("") == ""
