"""make_proxy.py helpers that need no EXR, OCIO or ffmpeg (the render itself is smoke-tested by hand)."""

from __future__ import annotations

import sys
from pathlib import Path

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import pytest  # noqa: E402

import make_proxy as mp  # noqa: E402


def test_sequence_frames_and_movie_name(tmp_path: Path) -> None:
    for f in (1003, 1001, 1002):
        (tmp_path / f"PINE_0010_denoise.{f:06d}.exr").write_bytes(b"x")
    (tmp_path / "PINE_0010_denoise.nk").write_text("")
    pattern = str(tmp_path / "PINE_0010_denoise.######.exr")
    assert [f for f, _ in mp.sequence_frames(pattern)] == [1001, 1002, 1003]
    assert [f for f, _ in mp.sequence_frames(pattern.replace("######", "%06d"))] == [1001, 1002, 1003]
    assert mp.sequence_frames(str(tmp_path / "none" / "x.####.exr")) == []
    assert mp.default_movie_path(pattern) == tmp_path / "PINE_0010_denoise_proxy.mov"


def test_proxy_size_is_even_and_capped() -> None:
    assert mp.proxy_size(2560, 1440, 1920) == (1920, 1080)
    assert mp.proxy_size(1280, 720, 1920) == (1280, 720)
    assert mp.proxy_size(4097, 1715, 1920) == (1920, 804)


def test_ffmpeg_command_is_h264_rec709() -> None:
    cmd = mp.ffmpeg_command("/bin/ffmpeg", 1920, 1080, 24, Path("/o/a_proxy.mov"))
    joined = " ".join(cmd)
    assert "-c:v libx264" in joined and "-pix_fmt yuv420p" in joined and "-s 1920x1080" in joined
    assert "-color_primaries bt709" in joined and "-r 24" in joined and cmd[-1] == "/o/a_proxy.mov"


def test_main_reports_failure_as_result_line(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    assert mp.main([str(tmp_path / "x.####.exr"), "--ffmpeg", "/nope"]) == 1
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert out.startswith("PROXY_RESULT ") and '"ok": false' in out


def test_a_still_shows_only_the_picture_not_the_overscan(tmp_path: Path) -> None:
    np, exr = pytest.importorskip("numpy"), pytest.importorskip("OpenEXR")
    pytest.importorskip("PyOpenColorIO")
    image = pytest.importorskip("PIL.Image")
    rgb = np.zeros((20, 36, 3), np.float32)  # 2 px of black overscan round a 32x16 grey picture
    rgb[2:18, 2:34] = 0.5
    window = lambda x0, y0, x1, y1: (np.array([x0, y0], np.int32), np.array([x1, y1], np.int32))  # noqa: E731
    exr.File({"compression": exr.ZIP_COMPRESSION, "type": exr.scanlineimage, "dataWindow": window(-2, -2, 33, 17),
              "displayWindow": window(0, 0, 31, 15)}, {"RGB": rgb}).write(str(tmp_path / "a.1001.exr"))
    got = mp.make_still(str(tmp_path / "a.####.exr"))
    assert got["movie"] == str(tmp_path / "a_still.jpg")
    img = np.asarray(image.open(got["movie"]))
    assert img.shape == (16, 32, 3) and img.min() > 60
