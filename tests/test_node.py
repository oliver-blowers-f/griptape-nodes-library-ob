"""Node tests: build the node and run it end to end with the output folder mocked."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import OpenEXR

_NODE = "ob_tools.nodes.mov_to_exr"


def _make_node():
    from ob_tools.nodes.mov_to_exr import MovToEXR

    return MovToEXR("mov_to_exr")


def _fake_destination(out_dir: Path) -> MagicMock:
    dest = MagicMock()

    def _entry(n: int) -> MagicMock:
        entry = MagicMock()
        entry.resolve.return_value = str(out_dir / "plate_v001" / f"plate.{n:04d}.exr")
        return entry

    dest.entry.side_effect = _entry
    return dest


def _run(node, out_dir: Path, ffmpeg_bins) -> None:
    node._output_sequence.build_sequence = MagicMock(return_value=_fake_destination(out_dir))
    with patch(f"{_NODE}.run") as fake_run:
        fake_run.get_or_fetch_platform_executables_else_raise.return_value = ffmpeg_bins
        asyncio.run(node.aprocess())


def test_parameters_exist():
    node = _make_node()
    for name in (
        "video", "start_frame", "max_frames", "first_frame_number", "ocio_config", "color_mode",
        "input_colorspace", "output_colorspace", "display", "view", "pixel_type", "compression",
        "keep_alpha", "threads", "output_path", "first_frame_path", "frames_written", "output_sequence",
    ):  # fmt: skip
        assert node.get_parameter_by_name(name) is not None, name
    assert node.get_parameter_value("output_colorspace") == "ACEScg"
    assert node.get_parameter_value("first_frame_number") == 1001


def test_inverse_mode_shows_display_and_view():
    node = _make_node()
    node.set_parameter_value("color_mode", "inverse display/view")
    assert not node.get_parameter_by_name("display").hide
    assert not node.get_parameter_by_name("view").hide
    assert node.get_parameter_by_name("input_colorspace").hide


def test_converts_mov_to_sequence(grey_709_mov, ffmpeg_bins, tmp_path):
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("start_frame", 2)
    node.set_parameter_value("max_frames", 6)
    node.set_parameter_value("threads", 3)
    _run(node, tmp_path, ffmpeg_bins)

    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert out["frames_written"] == 6
    assert out["output_path"] == str(tmp_path / "plate_v001" / "plate.####.exr")
    files = sorted((tmp_path / "plate_v001").glob("*.exr"))
    assert [f.name for f in files] == [f"plate.{n}.exr" for n in range(1001, 1007)]
    header = OpenEXR.File(str(files[-1])).header()
    assert header["prepbuddy/sourceFrame"] == 7
    assert "ACEScg" in out["result_details"]


def test_missing_video_fails_cleanly(tmp_path, ffmpeg_bins):
    node = _make_node()
    _run(node, tmp_path, ffmpeg_bins)
    assert node.parameter_output_values["was_successful"] is False
    assert "No video" in node.parameter_output_values["result_details"]


def test_bad_colourspace_fails_before_writing(grey_709_mov, ffmpeg_bins, tmp_path):
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("output_colorspace", "Not A Space")
    _run(node, tmp_path, ffmpeg_bins)
    assert node.parameter_output_values["was_successful"] is False
    assert "not in the OCIO config" in node.parameter_output_values["result_details"]
    assert not list(tmp_path.rglob("*.exr"))


def _write_reference(
    directory: Path, frames: range, *, colorspace: str = "ACEScg", size: tuple[int, int] = (320, 180)
) -> Path:
    import numpy as np

    directory.mkdir(parents=True, exist_ok=True)
    tc = OpenEXR.TimeCode()
    tc.hours = 10
    for n in frames:
        header = {
            "compression": OpenEXR.PIZ_COMPRESSION,
            "type": OpenEXR.scanlineimage,
            "timeCode": tc,
            "framesPerSecond": (24000, 1001),
            "colorspace": colorspace,
            "owner": "Vendor X",
            "camera/lens": "35mm",
        }
        pixels = np.zeros((size[1], size[0]), dtype=np.float32)
        OpenEXR.File(header, {"R": pixels, "G": pixels, "B": pixels}).write(str(directory / f"ref.{n:04d}.exr"))
    return directory / "ref.####.exr"


def test_reference_exr_sets_numbering_format_and_metadata(grey_709_mov, ffmpeg_bins, tmp_path):
    ref = _write_reference(tmp_path / "ref", range(1009, 1013))
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("max_frames", 4)
    node.set_parameter_value("reference_exr", str(ref))
    _run(node, tmp_path / "out", ffmpeg_bins)

    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    files = sorted((tmp_path / "out" / "plate_v001").glob("*.exr"))
    assert [f.name for f in files] == [f"plate.{n}.exr" for n in range(1009, 1013)]
    last = OpenEXR.File(str(files[-1]))
    header = last.header()
    assert header["compression"] == OpenEXR.PIZ_COMPRESSION
    assert last.channels()["RGB"].pixels.dtype.name == "float32"
    assert header["owner"] == "Vendor X"
    assert header["camera/lens"] == "35mm"
    tc = header["timeCode"]
    assert (tc.hours, tc.minutes, tc.seconds, tc.frame) == (10, 0, 0, 3)
    assert "matched reference" in out["result_details"]


def test_reference_single_frame_path_finds_first_frame(grey_709_mov, ffmpeg_bins, tmp_path):
    ref = _write_reference(tmp_path / "ref", range(2001, 2004))
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("max_frames", 2)
    node.set_parameter_value("reference_exr", str(ref.with_name("ref.2002.exr")))
    _run(node, tmp_path / "out", ffmpeg_bins)
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert out["first_frame_path"].endswith("plate.2001.exr")
    assert "reference has 3" in out["result_details"]


def test_missing_reference_fails(grey_709_mov, ffmpeg_bins, tmp_path):
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("reference_exr", str(tmp_path / "nope.####.exr"))
    _run(node, tmp_path / "out", ffmpeg_bins)
    assert node.parameter_output_values["was_successful"] is False
    assert "No EXR files match" in node.parameter_output_values["result_details"]


def test_reference_reformats_to_its_resolution(grey_709_mov, ffmpeg_bins, tmp_path):
    # 320x180 video onto a 640x338 plate: like 1920x1012 onto 2560x1350, nearly but not exactly 2x.
    ref = _write_reference(tmp_path / "ref", range(1001, 1003), size=(640, 338))
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("max_frames", 2)
    node.set_parameter_value("reference_exr", str(ref))
    _run(node, tmp_path / "out", ffmpeg_bins)

    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    exr_file = OpenEXR.File(out["first_frame_path"])
    header = exr_file.header()
    assert [list(c) for c in header["dataWindow"]] == [[0, 0], [639, 337]]
    assert [list(c) for c in header["displayWindow"]] == [[0, 0], [639, 337]]
    rgb = exr_file.channels()["RGB"].pixels
    assert rgb.shape == (338, 640, 3)
    # Width fit: 320x180 scales to 640x360 and is cropped to 338 rows, so no black pad rows.
    assert float(rgb[0].min()) > 0.1
    assert float(rgb[-1].min()) > 0.1
    assert "reformatted 320x180 to 640x338 (width)" in out["result_details"]


def test_reformat_off_keeps_video_size(grey_709_mov, ffmpeg_bins, tmp_path):
    ref = _write_reference(tmp_path / "ref", range(1001, 1002), size=(640, 338))
    node = _make_node()
    node.set_parameter_value("video", str(grey_709_mov))
    node.set_parameter_value("max_frames", 1)
    node.set_parameter_value("reference_exr", str(ref))
    node.set_parameter_value("reformat", "off")
    _run(node, tmp_path / "out", ffmpeg_bins)
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert OpenEXR.File(out["first_frame_path"]).channels()["RGB"].pixels.shape == (180, 320, 3)
    assert "reformat off" in out["result_details"]
