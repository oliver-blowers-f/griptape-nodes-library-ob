"""Lens Undistort tests. The AnyCalib weights (1.3 GB) aren't downloaded here: the maps, STMaps,
EXR writing and node are tested with a known lens, and estimation is patched to return it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import lens as L
from ob_tools.core import lens_job
from ob_tools.core.nukescript import wiring

W, H = 160, 90


def _barrel(k1: float = -0.12, k2: float = 0.01) -> L.Lens:
    return L.Lens(W, H, fx=120.0, fy=120.0, cx=W / 2, cy=H / 2, k=[k1, k2], camera_model="simple_radial:2")


# --- Maths -------------------------------------------------------------------------------------


@pytest.mark.parametrize("k", [[-0.2], [-0.12, 0.01], [0.08], [0.05, -0.01, 0.002]])
def test_undistort_inverts_distort(k):
    lens = L.Lens(W, H, 110.0, 112.0, 81.0, 44.0, k)
    gx, gy = np.meshgrid(np.linspace(0, W, 41), np.linspace(0, H, 23))
    ux, uy, ok = lens.undistort_px(gx, gy)
    assert ok.all()
    dx, dy = lens.distort_px(ux, uy)
    np.testing.assert_allclose(dx, gx, atol=1e-6)
    np.testing.assert_allclose(dy, gy, atol=1e-6)


def test_no_distortion_is_identity_and_needs_no_overscan():
    lens = L.Lens(W, H, 100.0, 100.0, W / 2, H / 2, [0.0, 0.0])
    win = L.undistorted_window(lens)
    assert (win.x0, win.y0, win.x1, win.y1) == (0, 0, W - 1, H - 1)
    mx, my = L.undistort_map(lens, win)
    st = L.to_stmap(mx, my, W, H)
    # Nuke identity STMap: s = (x + 0.5) / W, t = 1 - (y + 0.5) / H
    np.testing.assert_allclose(st[0, 0, :2], [0.5 / W, 1 - 0.5 / H], atol=1e-7)
    np.testing.assert_allclose(st[-1, -1, :2], [1 - 0.5 / W, 0.5 / H], atol=1e-7)


def test_barrel_undistort_grows_into_overscan_and_pincushion_does_not():
    win = L.undistorted_window(_barrel())
    assert win.x0 < 0 and win.y0 < 0 and win.x1 > W - 1 and win.y1 > H - 1
    # symmetric about the centre
    assert -win.x0 == pytest.approx(win.x1 - (W - 1), abs=1)
    pin = L.Lens(W, H, 120.0, 120.0, W / 2, H / 2, [0.1])
    win = L.undistorted_window(pin)
    assert (win.x0, win.y0, win.x1, win.y1) == (0, 0, W - 1, H - 1)
    no_os = L.undistorted_window(_barrel(), overscan=False)
    assert (no_os.x0, no_os.x1) == (0, W - 1)


def test_undistort_then_redistort_round_trips_an_image():
    lens = _barrel()
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    img = np.stack([np.sin(xx / 7) * 0.5 + 0.5, np.cos(yy / 5) * 0.5 + 0.5, xx / W], axis=-1).astype(np.float32)
    win = L.undistorted_window(lens)
    mx, my = L.undistort_map(lens, win)
    und = L.remap(img, mx, my)
    rx, ry, ok = L.redistort_map(lens)
    back = L.remap(und, rx - win.x0, ry - win.y0)  # undistorted array starts at the window origin
    inner = (slice(4, H - 4), slice(4, W - 4))
    assert ok.all()
    assert np.abs(back[inner] - img[inner]).max() < 0.03


def test_straight_line_bent_by_the_lens_comes_out_straight():
    lens = _barrel(-0.2, 0.0)
    # a horizontal line near the top of the undistorted image is curved in the plate
    ux = np.linspace(5, W - 5, 50)
    uy = np.full_like(ux, 12.0)
    dx, dy = lens.distort_px(ux, uy)
    assert dy.max() - dy.min() > 1.0  # it is bent in the plate
    ux2, uy2, _ = lens.undistort_px(dx, dy)
    np.testing.assert_allclose(uy2, 12.0, atol=1e-6)


def test_opencv_block_matches_opencv_conventions():
    lens = _barrel()
    cv = lens.opencv()
    assert cv["camera_matrix"][0][2] == pytest.approx(W / 2 - 0.5)
    assert cv["dist_coeffs"] == pytest.approx([-0.12, 0.01, 0.0, 0.0, 0.0])
    cv2 = pytest.importorskip("cv2")
    k = np.array(cv["camera_matrix"])
    d = np.array(cv["dist_coeffs"])
    # OpenCV undistortPoints on a distorted pixel (centre origin) gives the same as ours
    px, py = 10.0, 7.0
    ours_x, ours_y, _ = lens.undistort_px(np.array([px + 0.5]), np.array([py + 0.5]))
    got = cv2.undistortPoints(np.array([[[px, py]]], dtype=np.float64), k, d, P=k)[0, 0]
    assert got[0] == pytest.approx(ours_x[0] - 0.5, abs=1e-3)
    assert got[1] == pytest.approx(ours_y[0] - 0.5, abs=1e-3)


def test_lens_json_round_trip(tmp_path):
    lens = _barrel()
    lens.per_frame = [{"frame": 1001, "intrinsics": [1.0]}]
    path = L.write_lens_json(lens, tmp_path / "lens.json")
    data = json.loads(path.read_text())
    assert "opencv" in data
    again = L.read_lens_json(path)
    assert again.k == lens.k and again.fx == lens.fx and again.width == W


def test_lens_from_intrinsics_takes_the_median():
    s = [
        np.array([100.0, 80.0, 45.0, -0.1, 0.0]),
        np.array([110.0, 80.0, 45.0, -0.2, 0.01]),
        np.array([300.0, 80.0, 45.0, 0.5, 0.0]),
    ]
    lens = L.lens_from_intrinsics(s, W, H, "simple_radial:2", frames=[1, 2, 3])
    assert lens.fx == lens.fy == 110.0
    assert lens.k == pytest.approx([-0.1, 0.0])
    lens = L.lens_from_intrinsics([np.array([100.0, 101.0, 80.0, 45.0, -0.1, 0.0])], W, H, "radial:2")
    assert (lens.fx, lens.fy, lens.k) == (100.0, 101.0, [-0.1, 0.0])


def test_sample_indices():
    assert L.sample_indices(100, 5) == [0, 25, 50, 74, 99]
    assert L.sample_indices(3, 5) == [0, 1, 2]
    assert L.sample_indices(10, 1) == [5]


def test_nuke_script_wires_stmap_inputs():
    nk = L.nuke_script(
        plate="/p/plate.####.exr", first=1001, last=1010, undistort_stmap="/o/u.exr", redistort_stmap="/o/r.exr",
        undistorted="/o/und.####.exr", lens=_barrel(), width=W, height=H,
    )  # fmt: skip
    w = wiring(nk)  # STMap input 0 = src, input 1 = stmap
    assert w["Undistort_STMap"] == ["Dot_plate", "UndistortSTMap"]
    assert w["Redistort_STMap"] == ["Undistort_STMap", "RedistortSTMap"]
    assert w["Write_undistorted"] == ["UNDISTORTED_OUT"] and 'file "/o/und_nuke.####.exr"' in nk
    assert nk.count("LensDistortion2 {") == 2
    assert "output Undistort" in nk and "output Redistort" in nk
    assert "distortionDenominator0" in nk and "Numerator" not in nk  # NukeX Classic reads the denominators
    assert "operation difference" in nk
    assert 'format "160 90 0 0 160 90 1' in nk
    assert nk.count("{") == nk.count("}")


def test_lens_distortion_fit_matches_the_lens():
    lens = _barrel(-0.12, 0.0)
    fit = L.nuke_lens_distortion(lens)
    assert fit["max_error_px"] < 0.05
    assert fit["k0"] < 0  # barrel: the undistorted radius is larger, so the divisor is below 1
    norm = fit["normalisation_px"]
    rd_px = np.array([30.0, 60.0, 90.0])
    ux, _, _ = lens.undistort_px(lens.cx + rd_px, np.full(3, lens.cy))
    rd = rd_px / norm
    np.testing.assert_allclose(rd_px / (1 + fit["k0"] * rd**2 + fit["k1"] * rd**4), ux - lens.cx, atol=0.05)
    assert fit["centre"] == (0.0, 0.0)


# --- EXR ---------------------------------------------------------------------------------------


def _write_plate(directory: Path, frames: range) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    for n in frames:
        rgb = np.stack([xx / W, yy / H, np.full_like(xx, 0.18)], axis=-1)
        header = {"compression": OpenEXR.PIZ_COMPRESSION, "type": OpenEXR.scanlineimage, "colorspace": "ACEScg"}
        channels = {
            "RGB": rgb.astype(np.float16),
            "A": np.ones((H, W), np.float16),
            "matte.Y": (xx > 80).astype(np.float16),
        }
        OpenEXR.File(header, channels).write(str(directory / f"plate.{n:04d}.exr"))
    return directory / "plate.####.exr"


def test_undistort_frame_keeps_channels_and_sets_overscan(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1001, 1002))
    lens = _barrel()
    win = L.undistorted_window(lens)
    plan = lens_job.plan_undistort(lens, win, {"prepbuddy/lens": "x"})
    out = lens_job.undistort_frame(
        plate.parent / "plate.1001.exr", tmp_path / "out.exr", plan, "same as input", "same as input"
    )
    f = OpenEXR.File(str(out), separate_channels=True)
    hdr, ch = f.header(), f.channels()
    assert set(ch) == {"R", "G", "B", "A", "matte.Y"}
    lo, hi = hdr["dataWindow"]
    assert (int(lo[0]), int(lo[1]), int(hi[0]), int(hi[1])) == (win.x0, win.y0, win.x1, win.y1)
    dlo, dhi = hdr["displayWindow"]
    assert (int(dhi[0]), int(dhi[1])) == (W - 1, H - 1)
    assert ch["R"].pixels.dtype == np.float16
    assert hdr["compression"] == OpenEXR.PIZ_COMPRESSION
    assert hdr["colorspace"] == "ACEScg"
    # centre pixel barely moves: the R ramp (x / W) is about the same at the centre
    r = ch["R"].pixels.astype(np.float32)
    cy, cx = H // 2 - win.y0, W // 2 - win.x0
    assert r[cy, cx] == pytest.approx((W // 2 + 0.5) / W, abs=0.01)


def test_stmaps_are_float_and_consistent(tmp_path):
    lens = _barrel()
    win = L.undistorted_window(lens)
    u, r, unreachable = lens_job.write_stmaps(lens, win, tmp_path / "u.exr", tmp_path / "r.exr")
    assert unreachable == 0.0
    fu = OpenEXR.File(str(u), separate_channels=True)
    fr = OpenEXR.File(str(r), separate_channels=True)
    assert fu.channels()["R"].pixels.dtype == np.float32
    assert fr.channels()["G"].pixels.shape == (H, W)
    # following the redistort map then the undistort map lands back on the same plate pixel
    rs, rt = fr.channels()["R"].pixels, fr.channels()["G"].pixels
    us, ut = fu.channels()["R"].pixels, fu.channels()["G"].pixels
    y, x = 20, 30
    ux = rs[y, x] * W - 0.5 - win.x0  # undistorted pixel index (centre origin) in the undistort map's array
    uy = (1 - rt[y, x]) * H - 0.5 - win.y0
    iy, ix = int(round(uy)), int(round(ux))
    assert us[iy, ix] * W == pytest.approx(x + 0.5, abs=1.0)
    assert (1 - ut[iy, ix]) * H == pytest.approx(y + 0.5, abs=1.0)


def test_analysis_rgb_is_a_display_image(tmp_path):
    from ob_tools.core import colour

    plate = _write_plate(tmp_path / "plate", range(1, 2))
    cfg = colour.load_config(colour.config_source())
    proc = lens_job.analysis_processor(cfg, "ACEScg")
    rgb = lens_job.analysis_rgb(plate.parent / "plate.0001.exr", proc)
    assert rgb.shape == (H, W, 3)
    assert 0.0 <= rgb.min() and rgb.max() <= 1.0
    assert 0.25 < float(rgb[..., 2].mean()) < 0.6  # 18% grey shows as a mid-tone


# --- Node --------------------------------------------------------------------------------------


def _make_node():
    from ob_tools.nodes.lens_undistort import LensUndistort

    return LensUndistort("lens")


def _fake_destination(out_dir: Path) -> MagicMock:
    dest = MagicMock()

    def _entry(n: int) -> MagicMock:
        entry = MagicMock()
        entry.resolve.return_value = str(out_dir / "lens_undistort_v001" / f"lens_undistort.{n:04d}.exr")
        return entry

    dest.entry.side_effect = _entry
    return dest


def _run(node, out_dir: Path, estimate=None) -> None:
    node._output_sequence.build_sequence = MagicMock(return_value=_fake_destination(out_dir))
    true = _barrel()
    fake = estimate or (lambda *a, **k: np.array([true.fx, true.cx, true.cy, *true.k]))
    with (
        patch("ob_tools.core.lens.ensure_weights", return_value=Path("/fake.pt")),
        patch("ob_tools.core.lens.load_model", return_value=object()),
        patch("ob_tools.core.lens.estimate_frame", side_effect=fake) as est,
    ):
        asyncio.run(node.aprocess())
    node._estimate_calls = est.call_count


def test_parameters_exist():
    node = _make_node()
    for name in (
        "input", "start_frame", "max_frames", "lens_file", "camera_model", "sample_frames", "centred_lens",
        "write_undistorted", "overscan", "pixel_type", "compression", "ocio_config", "input_colorspace", "model",
        "weights_path", "device", "output_path", "undistort_stmap", "redistort_stmap", "lens_json", "nuke_script",
        "lens_summary", "frames_written", "output_sequence", "output_file",
    ):  # fmt: skip
        assert node.get_parameter_by_name(name) is not None, name
    assert node.get_parameter_value("camera_model") == "simple_radial:1"
    assert node.get_parameter_value("model") == "anycalib_dist"


def test_node_undistorts_a_sequence(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1001, 1009))
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("sample_frames", 3)
    _run(node, tmp_path / "out")
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert node._estimate_calls == 3
    folder = tmp_path / "out" / "lens_undistort_v001"
    assert out["output_path"] == str(folder / "lens_undistort.####.exr")
    assert len(list(folder.glob("lens_undistort.1*.exr"))) == 8
    for key, name in (
        ("undistort_stmap", "lens_undistort_undistort_stmap.exr"),
        ("redistort_stmap", "lens_undistort_redistort_stmap.exr"),
        ("lens_json", "lens_undistort_lens.json"),
        ("nuke_script", "lens_undistort_lens.nk"),
    ):
        assert out[key] == str(folder / name)
        assert (folder / name).is_file()
    assert "k1=-0.12000" in out["lens_summary"]
    assert "overscan" in out["result_details"]
    nk = (folder / "lens_undistort_lens.nk").read_text()
    assert 'plate/plate.####.exr"' in nk and str(plate.parent) not in nk and "first 1001" in nk and "last 1008" in nk


def test_node_reuses_a_lens_file_without_estimating(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1, 3))
    lens_path = L.write_lens_json(_barrel(), tmp_path / "shared_lens.json")
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("lens_file", str(lens_path))
    node.set_parameter_value("write_undistorted", False)
    target = tmp_path / "shot" / "lens" / "v002" / "sh010_undistort.####.exr"
    node.set_parameter_value("output_file", str(target))
    _run(node, tmp_path / "out")
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert node._estimate_calls == 0
    assert out["output_path"] == ""
    assert Path(out["undistort_stmap"]) == target.parent / "sh010_undistort_undistort_stmap.exr"
    assert not list(target.parent.glob("sh010_undistort.*.exr"))


def test_node_rejects_a_lens_file_for_another_format(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1, 2))
    other = _barrel()
    other.width = 1920
    lens_path = L.write_lens_json(other, tmp_path / "lens.json")
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("lens_file", str(lens_path))
    _run(node, tmp_path / "out")
    assert not node.parameter_output_values["was_successful"]
    assert "1920x90" in node.parameter_output_values["result_details"]


def test_node_fails_cleanly_on_video_and_missing_input(tmp_path):
    node = _make_node()
    _run(node, tmp_path / "out")
    assert "No input" in node.parameter_output_values["result_details"]
    node.set_parameter_value("input", str(tmp_path / "shot.mov"))
    _run(node, tmp_path / "out")
    assert "MOV to EXR" in node.parameter_output_values["result_details"]
