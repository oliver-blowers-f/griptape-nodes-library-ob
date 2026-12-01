"""Small ffmpeg helpers for cleanup: write 8-bit frames to an MP4, read an MP4 back at a given size."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Iterator
from fractions import Fraction
from pathlib import Path

import numpy as np


class MediaError(RuntimeError):
    """ffmpeg failed to write or read a video."""


def to_uint8(rgb: np.ndarray) -> np.ndarray:
    """0-1 float RGB -> uint8, rounded."""
    return (np.clip(np.asarray(rgb, dtype=np.float32), 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def write_mp4(
    ffmpeg: str,
    path: Path,
    frames: Iterable[np.ndarray],
    width: int,
    height: int,
    fps: Fraction | float,
    *,
    out_size: tuple[int, int] | None = None,
    crf: int = 12,
) -> Path:
    """Encode uint8 (H, W, 3) frames as an H.264 MP4 (yuv420p, BT.709 tagged), scaled to `out_size` if given."""
    ow, oh = out_size or (width, height)
    if ow % 2 or oh % 2:
        raise MediaError(f"H.264 needs even sizes, got {ow}x{oh}.")
    rate = Fraction(fps).limit_denominator(1001)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", f"{rate.numerator}/{rate.denominator}",
        "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-vf", f"scale={ow}:{oh}:flags=bicubic:out_color_matrix=bt709:out_range=tv",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-movflags", "+faststart",
        str(path),
    ]  # fmt: skip
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    count = 0
    try:
        for frame in frames:
            if frame.shape != (height, width, 3) or frame.dtype != np.uint8:
                raise MediaError(
                    f"Frame {count} is {frame.shape} {frame.dtype}, expected ({height}, {width}, 3) uint8."
                )
            proc.stdin.write(np.ascontiguousarray(frame).tobytes())  # type: ignore[union-attr]
            count += 1
    except BrokenPipeError:
        pass
    finally:
        proc.stdin.close()  # type: ignore[union-attr]
        err = proc.stderr.read().decode(errors="replace")  # type: ignore[union-attr]
        code = proc.wait()
    if code != 0 or count == 0:
        raise MediaError(f"ffmpeg could not write {path.name} ({count} frames): {err.strip()[-800:]}")
    return path


def read_frames(ffmpeg: str, path: str | Path, width: int, height: int, *, gray: bool = False) -> Iterator[np.ndarray]:
    """Decode a video scaled to width x height: float32 0-1, (H, W, 3) or (H, W) for gray."""
    pix, channels = ("gray", 1) if gray else ("rgb24", 3)
    cmd = [
        ffmpeg, "-v", "error", "-i", str(path),
        "-vf", f"scale={width}:{height}:flags=bicubic:in_range=auto:out_range=pc,format={pix}",
        "-f", "rawvideo", "-pix_fmt", pix, "-",
    ]  # fmt: skip
    size = width * height * channels
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while True:
            buf = proc.stdout.read(size)  # type: ignore[union-attr]
            if len(buf) < size:
                break
            frame = np.frombuffer(buf, dtype=np.uint8).astype(np.float32) / 255.0
            yield frame.reshape(height, width) if gray else frame.reshape(height, width, 3)
    finally:
        proc.stdout.close()  # type: ignore[union-attr]
        err = proc.stderr.read().decode(errors="replace")  # type: ignore[union-attr]
        code = proc.wait()
        if code not in (0, None) and code > 0:
            raise MediaError(f"ffmpeg could not read {Path(path).name}: {err.strip()[-800:]}")


def probe_size(ffprobe: str, path: str | Path) -> tuple[int, int, int]:
    """(width, height, frame count) of a video's first stream."""
    out = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0", "-count_packets",
            "-show_entries", "stream=width,height,nb_read_packets", "-of", "csv=p=0", str(path),
        ],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    try:
        w, h, n = (int(v) for v in out.stdout.strip().split(",")[:3])
    except ValueError as e:
        raise MediaError(f"ffprobe could not read {Path(path).name}: {out.stderr.strip() or out.stdout.strip()}") from e
    return w, h, n


def resample_indices(src_count: int, dst_count: int) -> list[int]:
    """For each of dst_count frames, the nearest of src_count frames covering the same span of time."""
    if src_count <= 0:
        return []
    if dst_count <= 1 or src_count == 1:
        return [0] * max(dst_count, 0)
    return [min(src_count - 1, round(i * (src_count - 1) / (dst_count - 1))) for i in range(dst_count)]
