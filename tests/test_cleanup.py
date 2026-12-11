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
    assert masks.hero_frame(seq) == 0  # first frame with the object fully in view, not the biggest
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
    assert script.count("Merge2 {") == 2 and script.count("Premult {") == 2 and script.count("Copy {") == 2
    assert "in1 boom_mic" in script and "name Over_markers" in script
    assert "Shuffle {" not in script and script.count("Shuffle2 {") == 3
    assert "add_layer {boom_mic boom_mic.red boom_mic.green boom_mic.blue boom_mic.alpha}" in script
    assert "white -1 -1 rgba.alpha 0 3" in script
    assert "STMap {" in script and "Write {" in script and "[x]" not in script
    assert script.count("{") == script.count("}")


def test_detector_prompt():
    from ob_tools.core.cleanup.objects import detector_prompt

    assert detector_prompt("Buoy") == "buoy."
    assert detector_prompt("  orange  Buoy . ") == "orange buoy."
    assert detector_prompt("") == ""


def test_soft_matte_fades_outward_without_a_step():
    from ob_tools.core.cleanup.job import soft_matte

    m = np.zeros((200, 400), np.float32)
    m[50:150, 100:200] = 1
    row = soft_matte(m, 16, 40)[100]
    assert row[100:216].min() == 1.0  # object + grow is solid
    assert np.abs(np.diff(row)).max() < 0.05  # no hard step anywhere
    assert row[216 + 90 :].max() == 0.0


def test_elements_are_unpremultiplied_and_old_premultiplied_files_still_rebuild(tmp_path):
    matte = np.zeros((16, 24), np.float32)
    matte[0:8, 0:8] = 0.5
    el = masks.element_rgba(np.full((16, 24, 3), 1.0, np.float32), matte)
    assert float(el[12, 20, 0]) == 1.0  # the patch is kept outside the matte
    path = combine.write_frame(tmp_path / "c.1001.exr", _plate(), {"boom": el})
    ch = OpenEXR.File(str(path), separate_channels=True).channels()
    assert float(ch["R"].pixels[0, 0]) == pytest.approx(0.5 + 0.18 * 0.5, abs=1e-3)
    assert float(ch["R"].pixels[12, 20]) == pytest.approx(0.18, abs=1e-3)

    # An older file with premultiplied elements and no flag rebuilds the same comp.
    old = masks.element_rgba(np.full((16, 24, 3), 1.0, np.float32), matte, premultiply=True)
    exr = OpenEXR.File(str(path), separate_channels=True)
    hdr = {k: v for k, v in exr.header().items() if k != combine.PREMULT_ATTR}
    pixels = {k: v.pixels for k, v in exr.channels().items()}
    for i, c in enumerate("RGBA"):
        pixels[f"boom.{c}"] = old[..., i].astype(np.float16)
    hdr = {k: v for k, v in hdr.items() if k not in ("channels", "chunkCount")}
    OpenEXR.File(hdr, pixels).write(str(tmp_path / "old.1001.exr"))
    combine.rebuild_frame(tmp_path / "old.1001.exr", tmp_path / "r.1001.exr")
    r = OpenEXR.File(str(tmp_path / "r.1001.exr"), separate_channels=True).channels()
    assert float(r["R"].pixels[0, 0]) == pytest.approx(0.5 + 0.18 * 0.5, abs=1e-3)


# --- matte extension to nearby changes ----------------------------------------------------------


def _scene():
    """Display-referred plate: grey water with an orange buoy, its red reflection below it, a blue
    clip on its side, and a far-off red thing the edit also changes but that isn't the buoy's."""
    rng = np.random.default_rng(1)
    plate = np.full((240, 400, 3), 0.4, np.float32) + rng.normal(0, 0.01, (240, 400, 1)).astype(np.float32)
    yy, xx = np.mgrid[:240, :400]
    buoy = (yy - 100) ** 2 + (xx - 120) ** 2 < 30**2
    reflection = (np.abs(xx - 120) < 26) & (yy >= 130) & (yy < 165)
    clip = (np.abs(yy - 100) < 5) & (xx >= 150) & (xx < 162)
    far = (yy - 120) ** 2 + (xx - 340) ** 2 < 15**2
    plate[buoy] = (0.9, 0.4, 0.1)
    plate[reflection] = (0.55, 0.33, 0.28)
    plate[clip] = (0.15, 0.2, 0.7)
    plate[far] = (0.8, 0.2, 0.2)
    return plate, buoy, reflection, clip, far


def test_change_extension_takes_attached_changes_only():
    from ob_tools.core.cleanup.job import change_extension

    plate, buoy, reflection, clip, far = _scene()
    edit = np.full_like(plate, 0.4)
    # The model also regenerates the water: brightness changes all over, little colour change.
    edit += np.random.default_rng(2).uniform(-0.12, 0.12, (240, 400, 1)).astype(np.float32)
    sam = buoy.copy()  # SAM got the buoy only
    ext, zone = change_extension(sam, np.zeros_like(sam), edit, plate, reach=80)
    assert ext[reflection].mean() > 0.9  # the reflection below it is taken...
    assert ext[clip].mean() > 0.9  # ...and the clip on its side...
    assert not ext[far].any()  # ...but not the red thing far away, nor regenerated water
    assert ext[(~zone) | far].sum() == 0
    water = ~(buoy | reflection | clip | far) & ~masks.dilate_round(buoy | reflection | clip, 12)
    assert ext[water].mean() < 0.02


def test_change_extension_leaves_other_objects_alone():
    from ob_tools.core.cleanup.job import change_extension

    plate, buoy, reflection, clip, _ = _scene()
    yy, xx = np.mgrid[:240, :400]
    other = (yy - 100) ** 2 + (xx - 230) ** 2 < 30**2  # a second buoy, which this edit kept...
    other_reflection = (np.abs(xx - 230) < 26) & (yy >= 130) & (yy < 165)
    plate[other] = (0.9, 0.4, 0.1)
    plate[other_reflection] = (0.55, 0.33, 0.28)
    edit = np.full_like(plate, 0.4)
    edit[other] = (0.85, 0.42, 0.12)  # ...but re-rendered a little differently
    edit[other_reflection] = (0.45, 0.36, 0.36)
    ext, _ = change_extension(buoy, other, edit, plate, reach=150)
    assert ext[reflection].mean() > 0.9
    assert not ext[other | other_reflection].any()


def test_change_extension_off_or_unchanged():
    from ob_tools.core.cleanup.job import change_extension

    plate, buoy, *_ = _scene()
    ext, _ = change_extension(buoy, np.zeros_like(buoy), plate.copy(), plate, reach=80)
    assert not ext.any()  # nothing changed outside the mask
    ext, _ = change_extension(buoy, np.zeros_like(buoy), np.full_like(plate, 0.4), plate, reach=0)
    assert not ext.any()


def test_dilate_round_is_round_and_soft_matte_is_not_a_box():
    from ob_tools.core.cleanup.job import soft_matte

    m = np.zeros((201, 201), bool)
    m[100, 100] = True
    d = masks.dilate_round(m, 40)
    assert d[100, 60] and d[100, 140] and d[60, 100]  # 40 px along the axes
    assert not d[60, 60] and not d[65, 65]  # the corners of the square are not reached
    sq = masks.dilate(m, 40) > 0.5
    assert d.sum() < 0.9 * sq.sum()
    matte = soft_matte(m, 10, 20)
    assert matte[100, 100 + 10] == 1.0 and matte[100 - 25, 100 - 25] < 0.5


def test_reconstruct_and_nearer_zone():
    region = np.zeros((20, 40), bool)
    region[5:8, 2:30] = True
    region[15:18, 2:10] = True
    seed = np.zeros_like(region)
    seed[6, 3] = True
    kept = masks.reconstruct(region, seed)
    assert kept[5:8, 2:30].all() and not kept[15:18].any()
    a = np.zeros((10, 41), bool)
    a[5, 0] = True
    b = np.zeros_like(a)
    b[5, 40] = True
    zone = masks.nearer_zone(a, b, 100)
    assert zone[5, 19] and not zone[5, 21]


def test_local_gain_follows_a_shift_that_varies_across_the_crop():
    from ob_tools.core.cleanup.job import _local_gain

    plate = np.full((100, 300, 3), 0.2, np.float32)
    edit = plate.copy()
    edit[:, :150] *= 1.5  # the model brightened the left half only
    trust = np.ones((100, 300), bool)
    trust[30:70, 60:90] = False  # the matte, on the left
    g = _local_gain(plate, edit, trust, 48)
    assert np.allclose(g[50, 75], 1 / 1.5, atol=0.05)
    assert np.allclose(g[50, 280], 1.0, atol=0.02)


def test_edge_fade_spares_frame_edges():
    from ob_tools.core.cleanup.job import _edge_fade

    f = _edge_fade((50, 80), masks.Box(0, 10, 80, 60), (80, 100), 10)
    assert f[25, 0] == 1.0 and f[25, 79] == 1.0  # box sides on the frame edge: no fade
    assert f[0, 40] == 0.0 and f[49, 40] == 0.0 and f[25, 40] == 1.0


def test_spoken_prompt_joins_sam_parts():
    from ob_tools.core.cleanup import job as cj

    assert cj.spoken_prompt("metal camera dolly track + wooden block") == "metal camera dolly track and wooden block"
    assert cj.spoken_prompt("left orange buoy") == "left orange buoy"


def test_model_safe_rewrites_words_moderation_flags():
    from ob_tools.core.cleanup.objects import model_safe

    text = "reduce the blood on the bloody handprint so only the fingers remain marked with blood"
    assert model_safe(text) == (
        "reduce the red stain on the red-stained handprint so only the fingers remain marked with red stain"
    )
    assert model_safe("remove the Bloodstains and the wound") == "remove the red stains and the mark"
    assert model_safe("change the boot to black leather") == "change the boot to black leather"


def _textured(h: int = 160, w: int = 240, seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = np.linspace(0.2, 0.6, w, dtype=np.float32)[None, :, None] * np.ones((h, 1, 3), np.float32)
    return (base + 0.08 * rng.standard_normal((h, w, 3))).astype(np.float32)


def test_band_blend_bands_add_back_up():
    from ob_tools.core.cleanup.job import _bands

    img = _textured()
    assert np.allclose(sum(_bands(img)), img, atol=1e-5)


def test_band_blend_matches_detail_and_keeps_plate_texture_at_the_outer_edge():
    from ob_tools.core.cleanup import masks
    from ob_tools.core.cleanup.job import _bands, band_blend

    plate = _textured()
    soft = np.stack([masks.blur(plate[..., c], 3) for c in range(3)], axis=-1)  # a softer "edit" of the same ground
    matte = np.zeros(plate.shape[:2], np.float32)
    matte[:, 120:] = 1.0
    matte[:, 100:120] = np.linspace(0, 1, 20, endpoint=False)[None, :]
    rgb, gains = band_blend(plate, soft, matte, matte < 0.01, 48)

    assert gains[0] > 1.4  # the soft edit's fine detail was brought up
    fine = lambda x: _bands(x)[0][:, 140:-20]  # noqa: E731
    rms = lambda x: float(np.sqrt((x**2).mean()))  # noqa: E731
    assert rms(fine(rgb)) > 1.05 * rms(fine(soft))
    # Comped over the plate, the outer part of the soft edge keeps the plate's own fine texture.
    comp = matte[..., None] * rgb + (1 - matte[..., None]) * plate
    outer = slice(102, 104)
    assert np.allclose(_bands(comp)[0][20:-20, outer], _bands(plate)[0][20:-20, outer], atol=0.02)
    # Outside the matte the patch is left as made.
    assert np.array_equal(rgb[:, :100], soft[:, :100])


def _bar(x0, x1, h=64, w=96):
    m = np.zeros((h, w), np.float32)
    m[20:40, x0:x1] = 1
    return m


def test_hero_frame_is_the_first_frame_fully_in_view():
    # enters from the left edge, fully in from frame 2, then grows: frame 2
    assert masks.hero_frame(np.stack([_bar(0, 10), _bar(0, 20), _bar(5, 25), _bar(10, 40), _bar(10, 60)])) == 2
    # in view from the start and coming closer: the first frame, not the biggest
    assert masks.hero_frame(np.stack([_bar(30, 50), _bar(30, 60), _bar(20, 80)])) == 0
    # a sliver at first (half-found / hidden), then whole: skip the sliver
    assert masks.hero_frame(np.stack([_bar(40, 42), _bar(30, 60), _bar(30, 62)])) == 1
    # never clear of the edge: first big-enough frame
    assert masks.hero_frame(np.stack([_bar(0, 5), _bar(0, 30), _bar(0, 40)])) == 1
    assert masks.hero_frame(np.zeros((4, 8, 8))) == 2  # nothing found: middle frame
