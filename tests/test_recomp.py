"""Compositing: element EXRs merged back over the denoised plate, redistorted through the Lens STMap,
regrained, with untouched pixels kept from the plate."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import recomp
from ob_tools.core.nukescript import wiring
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


DASGRAIN = """set cut_paste_input [stack 0]
version 18.0 v1
push $cut_paste_input
Group {
 name DasGrain
 selected true
 xpos 1
 ypos 2304
 addUserKnob {6 scatter l activate}
 addUserKnob {15 box l "sample box"}
 box {100 100 500 300}
 addUserKnob {3 sample_frame l "sample frame"}
 sample_frame 1
 addUserKnob {7 cell_size l "cell size"}
 cell_size 40
}
 Sampler {
  inputs 0
  lut {red {curve}
    green {curve}
    blue {curve}}
  name Sampler1
 }
 ColorLookup {
  lut {master {}
    red {curve}
    green {curve}
    blue {curve}
    alpha {}}
  name ColorLookup1
 }
 ColorLookup {
  lut {master {}
    red {curve}
    green {curve}
    blue {curve}
    alpha {}}
  name ColorLookup2
 }
 Output {
  name Output1
 }
end_group
"""


@pytest.fixture(autouse=True)
def _dasgrain(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stand-in DasGrain ToolSet (just the knobs the script sets), never the one on this machine."""
    f = tmp_path_factory.mktemp("toolsets") / "DasGrain.nk"
    f.write_text(DASGRAIN)
    monkeypatch.setenv("CSSTUDIO_DASGRAIN", str(f))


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
    w = wiring(nk)
    assert w["Shuffle_box"] == ["Dot_elements1"] and w["Premult_box"] == ["Shuffle_box"]
    assert w["Elements_over_Denoised"] == ["Dot_denoised", "Dot_elements_out"]  # B = denoised, A = elements
    assert w["Dot_elements_out"] == (["Redistort"] if lens else ["Dot_box"])
    if lens:
        assert w["Redistort"] == ["Dot_box", "RedistortSTMap"]  # src, stmap
    assert w["Difference_mask"] == ["Dot_denoised_mask", "Elements_over_Denoised"]
    assert w["DasGrain"] == ["Dot_comp_to_regrain", "Dot_plate", "Dot_denoised_mask", "Blur_mask"]
    assert w["Write_comp"] == ["COMP_OUT"] and w["COMP_OUT"] == ["DasGrain"]
    assert f'file "{(tmp_path / "comp" / "v002" / "sh_comp.####.exr").as_posix()}"' in nk
    assert "red {curve x" in nk and "scatter true" in nk and f"sample_frame {res.sample_frame}" in nk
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


def test_finished_comp_is_regrained_from_separate_plate_and_denoise(tmp_path: Path):
    _, plates, degrs = _shot(tmp_path, lens=False)
    for n in FRAMES:  # a comp made elsewhere (e.g. Nuke): the box painted over the denoised plate
        comp = degrs[n].copy()
        comp[BOX] = (0.8, 0.7, 0.6)
        _write(tmp_path / "nuke" / f"sh_comp.{n}.exr", _rgb("", comp))
    out = str(tmp_path / "regrain" / "sh_regrain.####.exr")
    res = recomp.run(
        [],
        out,
        plate=str(tmp_path / "plate" / "sh.####.exr"),
        denoised=str(tmp_path / "denoise" / "sh_denoise.####.exr"),
        comp=str(tmp_path / "nuke" / "sh_comp.####.exr"),
        pixel_type="FLOAT",
    )
    assert res.frames == len(FRAMES) and res.grain_box
    for n in FRAMES:
        ch = _read(out.replace("####", str(n)))
        img, mask = recomp.rgb(ch), ch["REGRAIN.mask"]
        far = mask == 0
        assert np.array_equal(img[far], plates[n][far])
        patch = img[BOX] - np.array([0.8, 0.7, 0.6], np.float32)
        assert np.abs(patch[10:-10, 10:-10]).mean() == pytest.approx(0.05 * np.sqrt(0.7), rel=0.2)
    assert "Comp" in Path(res.nuke_script).read_text()
    with pytest.raises(recomp.CompError, match="not both"):
        recomp.plan(["x.####.exr"], plate="p.####.exr", comp="c.####.exr")
    with pytest.raises(recomp.CompError, match="needs the original plate"):
        recomp.plan([], comp=str(tmp_path / "nuke" / "sh_comp.####.exr"))


def test_a_comp_that_changes_the_whole_frame_is_regrained_all_over(tmp_path: Path):
    """A regraded or regenerated plate leaves nothing untouched: the grain is measured on the whole
    plate instead and scattered grain is laid over the whole frame, rather than failing."""
    _, plates, degrs = _shot(tmp_path, lens=False)
    for n in FRAMES:
        _write(tmp_path / "graded" / f"sh_comp.{n}.exr", _rgb("", degrs[n] * 1.25 + 0.02))
    out = str(tmp_path / "regrain" / "sh_regrain.####.exr")
    res = recomp.run(
        [],
        out,
        plate=str(tmp_path / "plate" / "sh.####.exr"),
        denoised=str(tmp_path / "denoise" / "sh_denoise.####.exr"),
        comp=str(tmp_path / "graded" / "sh_comp.####.exr"),
        pixel_type="FLOAT",
    )
    assert res.frames == len(FRAMES) and res.grain_box
    assert any("whole plate" in note for note in res.notes)
    for n in FRAMES:
        ch = _read(out.replace("####", str(n)))
        comp = degrs[n] * 1.25 + 0.02
        assert (ch["REGRAIN.mask"] > 0.99).mean() > 0.95
        added = np.abs(recomp.rgb(ch) - comp).mean()
        plate_grain = np.abs(plates[n] - degrs[n]).mean()
        assert plate_grain < added < 2 * plate_grain  # plate-strength grain, a little stronger on the brighter comp


def test_a_mask_limits_a_finished_comp_to_where_it_is_white(tmp_path: Path):
    """A comp that changed the whole frame (e.g. a video edit model), limited by a SAM mask: outside the
    mask the result is the original plate exactly, inside it the comp (regrained)."""
    _, plates, degrs = _shot(tmp_path, lens=False)
    for n in FRAMES:
        _write(tmp_path / "edit" / f"sh_edit.{n}.exr", _rgb("", degrs[n] * 1.25 + 0.02))
    mask = np.zeros((len(FRAMES), H, W), np.uint8)
    mask[:, BOX[0], BOX[1]] = 255
    out = str(tmp_path / "limited" / "sh_limited.####.exr")
    res = recomp.run(
        [],
        out,
        plate=str(tmp_path / "plate" / "sh.####.exr"),
        denoised=str(tmp_path / "denoise" / "sh_denoise.####.exr"),
        comp=str(tmp_path / "edit" / "sh_edit.####.exr"),
        pixel_type="FLOAT",
        limit=recomp.LimitMask(path=str(tmp_path / "mask.mp4"), frames=mask),
    )
    assert res.frames == len(FRAMES)
    assert not any("whole plate" in note for note in res.notes)  # the grain is measured outside the mask
    assert any("limited to the mask" in note for note in res.notes)
    for n in FRAMES:
        ch = _read(out.replace("####", str(n)))
        img, inside = recomp.rgb(ch), np.zeros((H, W), bool)
        inside[BOX] = True
        far = ch["REGRAIN.mask"] == 0  # the regrain blends a few pixels past the mask's edge
        assert far.mean() > 0.9 and not far[BOX].any()
        assert np.array_equal(img[far], plates[n][far])
        edit = degrs[n] * 1.25 + 0.02
        assert np.abs(img[BOX][10:-10, 10:-10] - edit[BOX][10:-10, 10:-10]).mean() < 0.1
        assert np.array_equal(ch["LIMIT.mask"] > 0.5, inside)
    script = Path(res.nuke_script).read_text()
    assert "Keymix" in script and "mask.mp4" in script


def test_a_mask_is_grown_and_softened(tmp_path: Path):
    m = np.zeros((1, 64, 64), np.uint8)
    m[0, 30:34, 30:34] = 255
    lm = recomp.LimitMask(frames=m, grow=4, softness=4)
    got = lm.frame(0, (64, 64))
    assert got[32, 32] == pytest.approx(1.0) and got[32, 26] > 0.3 and got[32, 10] == 0
    assert 0 < got[32, 25] < 1  # a soft edge
    assert lm.frame(5, (64, 64)).shape == (64, 64)  # past the end: the last frame


def test_plate_and_denoise_inputs_override_the_headers(tmp_path: Path):
    pattern, _, _ = _shot(tmp_path, lens=False)
    other = tmp_path / "denoise_v2"
    other.mkdir()
    for f in (tmp_path / "denoise").glob("*.exr"):
        (other / f.name).write_bytes(f.read_bytes())
    p = recomp.plan([pattern], denoised=str(other / "sh_denoise.####.exr"))
    assert all(Path(f.degrained).parent == other for f in p.frames)
    assert all(Path(f.plate).parent.name == "plate" for f in p.frames)  # still from the header
