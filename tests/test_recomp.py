"""Compositing: element EXRs merged back over the denoised plate, redistorted through the Lens STMap,
regrained, with untouched pixels kept from the plate."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import recomp
from tests.test_regrain import H, W, _scene

PAD = 8  # overscan of the "undistorted" frames
FRAMES = (1001, 1002, 1003)
BOX = (slice(40, 120), slice(420, 540))  # where the element is, in plate pixels


def _write(path: Path, channels: dict[str, np.ndarray], header: dict | None = None, origin=(0, 0)) -> str:
    h, w = next(iter(channels.values())).shape
    hdr = {
        "type": OpenEXR.scanlineimage,
        "compression": OpenEXR.ZIP_COMPRESSION,
        "displayWindow": (np.array([0, 0], np.int32), np.array([W - 1, H - 1], np.int32)),
        "dataWindow": (np.array(origin, np.int32), np.array([origin[0] + w - 1, origin[1] + h - 1], np.int32)),
    } | (header or {})
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(hdr, {k: np.ascontiguousarray(v.astype(np.float32)) for k, v in channels.items()}).write(str(path))
    return str(path)


def _rgb(prefix: str, image: np.ndarray) -> dict[str, np.ndarray]:
    return {f"{prefix}{c}": image[..., i] for i, c in enumerate("RGB")}


def _shot(tmp: Path, *, lens: bool) -> tuple[str, dict[int, np.ndarray], dict[int, np.ndarray]]:
    """Plate, denoise (and lens) frames plus a one-element cleanup EXR; returns its pattern and the frames."""
    plates, degrs = {}, {}
    for n in FRAMES:
        plate, degr = _scene(n)
        plates[n], degrs[n] = plate, degr
        p = _write(tmp / "plate" / f"sh.{n}.exr", _rgb("", plate))
        d = _write(tmp / "denoise" / f"sh_denoise.{n}.exr", _rgb("", degr), {"prepbuddy/denoiseSource": p})
        hdr = {"prepbuddy/denoiseSource": p, recomp.ELEMENTS_ATTR: "box", recomp.PREMULT_ATTR: "0"}
        el = np.zeros((H, W, 4), np.float32)
        el[BOX] = (0.8, 0.7, 0.6, 1.0)
        if lens:
            src = _write(
                tmp / "lens" / f"sh_lens.{n}.exr",
                _rgb("", np.pad(degr, ((PAD, PAD), (PAD, PAD), (0, 0)), mode="edge")),
                origin=(-PAD, -PAD),
            )
            el = np.pad(el, ((PAD, PAD), (PAD, PAD), (0, 0)))
            hdr |= {"prepbuddy/lensSource": d, "prepbuddy/source": src}
            origin = (-PAD, -PAD)
        else:
            hdr |= {"prepbuddy/source": d}
            origin = (0, 0)
        base = np.pad(degr, ((PAD, PAD), (PAD, PAD), (0, 0)), mode="edge") if lens else degr
        comp = el[..., :3] * el[..., 3:] + base * (1 - el[..., 3:])
        _write(
            tmp / "cleanup" / "v001" / f"sh_cleanup.{n}.exr",
            _rgb("", comp) | {f"box.{c}": el[..., i] for i, c in enumerate("RGBA")},
            hdr,
            origin,
        )
    if lens:  # an identity redistort STMap: each plate pixel centre samples the same undistorted pixel
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        st = {"R": (xx + 0.5) / W, "G": 1 - (yy + 0.5) / H, "B": np.zeros((H, W), np.float32)}
        _write(tmp / "lens" / "sh_lens_redistort_stmap.exr", st)
    return str(tmp / "cleanup" / "v001" / "sh_cleanup.####.exr"), plates, degrs


def _read(path: str) -> dict[str, np.ndarray]:
    return recomp.read_exr(path)[1]


@pytest.mark.parametrize("lens", [False, True])
def test_comp_regrains_the_change_and_keeps_the_plate(tmp_path: Path, lens: bool):
    pattern, plates, degrs = _shot(tmp_path, lens=lens)
    plan = recomp.plan([pattern])
    assert [f.number for f in plan.frames] == list(FRAMES) and plan.layers == [("box", 0, "box")]
    assert bool(plan.stmap) == lens and plan.frames[0].degrained.endswith("sh_denoise.1001.exr")
    out = str(tmp_path / "comp" / "v001" / "sh_comp.####.exr")
    seen = []
    res = recomp.run([pattern], out, shot="sh", pixel_type="FLOAT", progress=lambda d, t, _: seen.append((d, t)))
    assert res.frames == len(FRAMES) and seen[-1][0] == seen[-1][1]
    assert any("grain response" in n for n in res.notes) and res.sample_box is not None
    for n in FRAMES:
        ch = _read(out.replace("####", str(n)))
        img = recomp.rgb(ch)
        mask = ch["REGRAIN.mask"]
        assert mask[BOX][10:-10, 10:-10].min() == 1.0  # (softened at the edge, as the Blur in Nuke)
        far = mask == 0
        assert far.mean() > 0.8
        assert np.array_equal(img[far], plates[n][far])  # untouched pixels are the plate, bit for bit
        patch = img[BOX] - np.array([0.8, 0.7, 0.6], np.float32)
        assert np.abs(patch[10:-10, 10:-10]).mean() == pytest.approx(0.05 * np.sqrt(0.7), rel=0.2)  # grain to match
        assert np.allclose(recomp.rgb(ch, "box")[BOX], (0.8, 0.7, 0.6), atol=1e-4) and ch["box.A"][BOX].min() > 0.999
        assert np.array_equal(recomp.rgb(ch, "PLATE"), plates[n]) and ch["A"].min() == 1.0
    nk = Path(res.nuke_script).read_text()
    assert "Element_box" in nk and "CompOverDegrained" in nk and ("Redistort" in nk) == lens
    assert json.loads((tmp_path / "comp" / "v001" / "comp.json").read_text())["sample_frame"] == res.sample_frame


def test_box_from_the_description_is_dasgrains_y_up_box(tmp_path: Path):
    pattern, _, _ = _shot(tmp_path, lens=False)
    assert recomp.parse_box("Grain box: 32 20 352 150 @ 1002") == ((32, 20, 352, 150), 1002)
    assert recomp.parse_box("nothing here") is None
    out = str(tmp_path / "comp" / "sh_comp.####.exr")
    res = recomp.run([pattern], out, box_override="grain box: 32 20 352 150 @ 1002", pixel_type="FLOAT")
    assert res.sample_box == (32, H - 150, 352, H - 20) and res.sample_frame == 1002
    assert res.grain_box == "32 20 352 150 @ 1002"


def test_errors(tmp_path: Path):
    with pytest.raises(recomp.CompError, match="No element EXR"):
        recomp.plan([])
    with pytest.raises(recomp.CompError, match="No frames"):
        recomp.plan([str(tmp_path / "none.####.exr")])
    pattern, _, _ = _shot(tmp_path, lens=True)
    (tmp_path / "lens" / "sh_lens_redistort_stmap.exr").unlink()
    with pytest.raises(recomp.CompError, match="STMap"):
        recomp.plan([pattern])
