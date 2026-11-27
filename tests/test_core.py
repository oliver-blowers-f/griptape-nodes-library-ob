"""Engine-free tests for probing, decoding, colour and EXR writing."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import colour, exr, video


def _convert(src: Path, out_dir: Path, ffmpeg_bins, **kw) -> list[Path]:
    ffmpeg, ffprobe = ffmpeg_bins
    info = video.probe(ffprobe, str(src))
    cfg = colour.load_config(colour.BUILTIN_CONFIG)
    plan = colour.plan_transform(
        cfg,
        info,
        mode=kw.pop("mode", colour.MODE_COLORSPACE),
        input_colorspace=kw.pop("input_colorspace", colour.INPUT_AUTO),
        output_colorspace=kw.pop("output_colorspace", "ACEScg"),
    )
    settings = exr.FrameSettings(
        processor=colour.build_processor(cfg, plan),
        header=exr.base_header(plan=plan, frame_rate=info.frame_rate, source=str(src), config_source="builtin"),
        source_timecode=info.timecode,
        frame_rate=info.frame_rate,
        **{k: kw.pop(k) for k in ("pixel_type", "compression") if k in kw},
    )
    start = kw.get("start_frame", 0)
    cmd = video.decode_command(ffmpeg, str(src), info, with_alpha=info.has_alpha, **kw)
    paths = []
    with video.FrameReader(cmd, info.width, info.height, 4 if info.has_alpha else 3) as reader:
        while (pixels := reader.read()) is not None:
            i = len(paths)
            paths.append(
                exr.write_frame(out_dir / f"plate.{1001 + i:04d}.exr", pixels, settings, source_index=start + i)
            )
        reader.finish()
    return paths


def test_probe_reads_tags(grey_709_mov, ffmpeg_bins):
    info = video.probe(ffmpeg_bins[1], str(grey_709_mov))
    assert (info.width, info.height) == (320, 180)
    assert info.frame_rate == Fraction(24000, 1001)
    assert info.frame_count == 12
    assert info.color_transfer == "bt709"
    assert info.timecode == "01:00:00:00"
    assert not info.has_alpha


def test_rec709_grey_becomes_acescg_linear(grey_709_mov, ffmpeg_bins, tmp_path):
    paths = _convert(grey_709_mov, tmp_path, ffmpeg_bins)
    assert len(paths) == 12
    f = OpenEXR.File(str(paths[0]))
    rgb = f.channels()["RGB"].pixels
    assert rgb.dtype == np.float16
    # Code 128 of 255 through a 2.4 gamma is ~0.19 linear; grey stays neutral in AP1.
    assert np.allclose(rgb[90, 160], (128 / 255) ** 2.4, atol=0.004)
    header = f.header()
    assert header["colorspace"] == "ACEScg"
    assert header["framesPerSecond"] == Fraction(24000, 1001)
    assert header["compression"] == OpenEXR.ZIP_COMPRESSION
    assert tuple(round(v, 3) for v in header["chromaticities"][:2]) == (0.713, 0.293)
    tc = header["timeCode"]
    assert (tc.hours, tc.minutes, tc.seconds, tc.frame) == (1, 0, 0, 0)


def test_frame_range_and_timecode(grey_709_mov, ffmpeg_bins, tmp_path):
    paths = _convert(grey_709_mov, tmp_path, ffmpeg_bins, start_frame=3, frame_count=4)
    assert len(paths) == 4
    tc = OpenEXR.File(str(paths[0])).header()["timeCode"]
    assert (tc.hours, tc.minutes, tc.seconds, tc.frame) == (1, 0, 0, 3)


def test_alpha_is_kept_and_premultiplied(alpha_mov, ffmpeg_bins, tmp_path):
    paths = _convert(alpha_mov, tmp_path, ffmpeg_bins, pixel_type=exr.PIXEL_FLOAT, compression="PIZ")
    rgba = OpenEXR.File(str(paths[0])).channels()["RGBA"].pixels
    assert rgba.dtype == np.float32
    a = rgba[45, 80, 3]
    assert a == pytest.approx(0.5, abs=0.01)
    # White (1.0 linear) premultiplied by 0.5 alpha.
    assert rgba[45, 80, 0] == pytest.approx(a, abs=0.01)


def test_raw_mode_skips_ocio(grey_709_mov, ffmpeg_bins, tmp_path):
    paths = _convert(grey_709_mov, tmp_path, ffmpeg_bins, mode=colour.MODE_NONE, frame_count=1)
    rgb = OpenEXR.File(str(paths[0])).channels()["RGB"].pixels
    assert rgb[90, 160, 0] == pytest.approx(128 / 255, abs=0.003)


def test_inverse_view_round_trips_the_aces_output_transform():
    cfg = colour.load_config(colour.BUILTIN_CONFIG)
    info = video.VideoInfo(1, 1, Fraction(24), 1, "prores", "yuv422p10le", "", "", "", "", "")
    plan = colour.plan_transform(
        cfg,
        info,
        mode=colour.MODE_INVERSE_VIEW,
        input_colorspace="",
        output_colorspace="ACEScg",
        display=colour.DEFAULT_DISPLAY,
        view=colour.DEFAULT_VIEW,
    )
    inverse = colour.build_processor(cfg, plan)
    import PyOpenColorIO as ocio

    forward = cfg.getProcessor(
        ocio.DisplayViewTransform(src="ACEScg", display=colour.DEFAULT_DISPLAY, view=colour.DEFAULT_VIEW)
    ).getDefaultCPUProcessor()
    scene = np.array([[[0.18, 0.18, 0.18], [0.05, 0.3, 0.6]]], dtype=np.float32)
    display = scene.copy()
    forward.applyRGB(display)
    back = display.copy()
    inverse.applyRGB(back)
    assert np.allclose(back, scene, atol=2e-3)


def test_unknown_colourspace_is_a_clear_error():
    cfg = colour.load_config(colour.BUILTIN_CONFIG)
    info = video.VideoInfo(1, 1, Fraction(24), 1, "h264", "yuv420p", "", "", "", "", "")
    with pytest.raises(colour.ColourError, match="not in the OCIO config"):
        colour.plan_transform(
            cfg, info, mode=colour.MODE_COLORSPACE, input_colorspace="Nope", output_colorspace="ACEScg"
        )


@pytest.mark.parametrize(
    ("transfer", "primaries", "expected"),
    [
        ("bt709", "bt709", "Gamma 2.4 Encoded Rec.709"),
        ("", "", "Gamma 2.4 Encoded Rec.709"),
        ("iec61966-2-1", "bt709", "sRGB Encoded Rec.709 (sRGB)"),
        ("smpte2084", "bt2020", "Rec.2100-PQ - Display"),
        ("arib-std-b67", "bt2020", "Rec.2100-HLG - Display"),
    ],
)
def test_auto_input_guess(transfer, primaries, expected):
    cfg = colour.load_config(colour.BUILTIN_CONFIG)
    info = video.VideoInfo(1, 1, Fraction(24), 1, "h264", "yuv420p", "", transfer, primaries, "", "")
    assert colour.guess_input_colourspace(info, cfg)[0] == expected


def test_untagged_hd_uses_bt709_matrix():
    hd = video.VideoInfo(1920, 1080, Fraction(24), 1, "h264", "yuv420p", "", "", "", "", "")
    sd = video.VideoInfo(720, 576, Fraction(25), 1, "h264", "yuv420p", "", "", "", "", "")
    assert video.resolve_matrix(hd) == "bt709"
    assert video.resolve_matrix(sd) == "bt601"
    assert video.resolve_range(hd) == "tv"


def test_timecode_maths():
    tc = exr.timecode_at("00:59:59:23", 1, Fraction(24))
    assert (tc.hours, tc.minutes, tc.seconds, tc.frame) == (1, 0, 0, 0)
    assert exr.timecode_at("garbage", 1, Fraction(24)) is None


@pytest.mark.parametrize(
    ("fit", "expected"),
    [
        (video.FIT_WIDTH, (2560, 1349)),
        (video.FIT_HEIGHT, (2561, 1350)),
        (video.FIT_INSIDE, (2560, 1349)),
        (video.FIT_FILL, (2561, 1350)),
        (video.FIT_STRETCH, (2560, 1350)),
    ],
)
def test_reformat_scaled_size(fit, expected):
    assert video.Reformat(2560, 1350, fit=fit).scaled_size(1920, 1012) == expected


def test_reformat_pads_alpha_transparent(alpha_mov, ffmpeg_bins):
    # 160x90 into 200x200 with fit: scaled to 200x113 and padded top and bottom.
    ffmpeg, ffprobe = ffmpeg_bins
    info = video.probe(ffprobe, str(alpha_mov))
    reformat = video.Reformat(200, 200, fit=video.FIT_INSIDE)
    cmd = video.decode_command(ffmpeg, str(alpha_mov), info, frame_count=1, with_alpha=True, reformat=reformat)
    with video.FrameReader(cmd, 200, 200, 4) as reader:
        frame = reader.read()
        reader.finish()
    assert frame.shape == (200, 200, 4)
    assert float(frame[0, :, 3].max()) == 0.0  # pad row is transparent
    assert abs(float(frame[100, 100, 3]) - 0.5) < 0.02  # image keeps its alpha
