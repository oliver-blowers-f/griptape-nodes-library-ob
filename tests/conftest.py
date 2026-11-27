"""Shared fixtures: small test videos made with the system or static ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def _ffmpeg() -> tuple[str, str]:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return ffmpeg, ffprobe
    from static_ffmpeg import run

    return run.get_or_fetch_platform_executables_else_raise()


@pytest.fixture(scope="session")
def ffmpeg_bins() -> tuple[str, str]:
    return _ffmpeg()


def _make(ffmpeg: str, out: Path, *args: str) -> Path:
    subprocess.run([ffmpeg, "-v", "error", "-y", *args, str(out)], check=True)
    return out


@pytest.fixture(scope="session")
def grey_709_mov(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bins: tuple[str, str]) -> Path:
    """12 frames of mid grey (code 128), ProRes 422 HQ, tagged Rec.709, 23.976 fps, TC 01:00:00:00."""
    out = tmp_path_factory.mktemp("media") / "grey709.mov"
    return _make(
        ffmpeg_bins[0],
        out,
        "-f", "lavfi", "-i", "color=c=0x808080:s=320x180:r=24000/1001:d=0.5",
        "-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-timecode", "01:00:00:00",
    )  # fmt: skip


@pytest.fixture(scope="session")
def alpha_mov(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bins: tuple[str, str]) -> Path:
    """10 frames of ProRes 4444 with a half-transparent alpha, untagged, 25 fps."""
    out = tmp_path_factory.mktemp("media") / "alpha4444.mov"
    return _make(
        ffmpeg_bins[0],
        out,
        "-f", "lavfi", "-i", "color=c=0xFFFFFF@0.5:s=160x90:r=25:d=0.4,format=rgba",
        "-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", "yuva444p10le",
    )  # fmt: skip
