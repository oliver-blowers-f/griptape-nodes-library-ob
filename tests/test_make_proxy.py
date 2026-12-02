"""make_proxy.py helpers that need no EXR, OCIO or ffmpeg (the render itself is smoke-tested by hand)."""

from __future__ import annotations

import sys
from pathlib import Path

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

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
