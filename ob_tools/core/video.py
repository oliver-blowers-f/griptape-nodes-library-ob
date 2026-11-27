"""Probe and decode a video file with ffmpeg into float RGB(A) frames.

Nothing here imports the Griptape engine, so it can be used and tested on its own.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from typing import IO

import numpy as np

# Pixel formats whose names carry an alpha plane (yuva444p10le, gbrap12le, rgba64le, ...).
_ALPHA_PIX_FMT = re.compile(r"^(yuva|gbrap|ya\d|rgba|bgra|argb|abgr)")

# ffprobe colour matrix tags -> ffmpeg `scale` in_color_matrix values.
_MATRIX_FROM_TAG = {
    "bt709": "bt709",
    "smpte170m": "bt601",
    "bt470bg": "bt601",
    "bt2020nc": "bt2020",
    "bt2020c": "bt2020",
    "fcc": "fcc",
    "smpte240m": "smpte240m",
}

MATRIX_AUTO = "auto"
MATRIX_CHOICES = [MATRIX_AUTO, "bt709", "bt601", "bt2020"]

RANGE_AUTO = "auto"
RANGE_LIMITED = "limited"
RANGE_FULL = "full"
RANGE_CHOICES = [RANGE_AUTO, RANGE_LIMITED, RANGE_FULL]

# Reformat modes, named like Nuke's Reformat "resize type".
FIT_WIDTH = "width"  # scale to the target width, crop or pad the height (Nuke's default)
FIT_HEIGHT = "height"  # scale to the target height, crop or pad the width
FIT_INSIDE = "fit"  # whole image inside the target, pad the rest
FIT_FILL = "fill"  # fill the target, crop the overflow
FIT_STRETCH = "distort"  # scale each axis independently
FIT_CHOICES = [FIT_WIDTH, FIT_HEIGHT, FIT_INSIDE, FIT_FILL, FIT_STRETCH]

RESIZE_FILTERS = ["lanczos", "spline", "bicubic", "bilinear", "neighbor"]


@dataclass(frozen=True)
class Reformat:
    """Resize the decoded frames to `width` x `height` (ffmpeg scale, then centred crop/pad)."""

    width: int
    height: int
    fit: str = FIT_WIDTH
    filter: str = "lanczos"

    def scaled_size(self, src_w: int, src_h: int) -> tuple[int, int]:
        """Size the image is scaled to before the centred crop/pad."""
        sx, sy = self.width / src_w, self.height / src_h
        if self.fit == FIT_STRETCH:
            return self.width, self.height
        scale = {FIT_WIDTH: sx, FIT_HEIGHT: sy, FIT_INSIDE: min(sx, sy), FIT_FILL: max(sx, sy)}.get(self.fit)
        if scale is None:
            raise VideoError(f"Unknown reformat type '{self.fit}'. Use one of {', '.join(FIT_CHOICES)}.")
        # The axis the scale came from lands exactly on the target; the other is rounded.
        w = self.width if scale == sx else max(1, round(src_w * scale))
        h = self.height if scale == sy else max(1, round(src_h * scale))
        return w, h


_UINT16_MAX = 65535.0


class VideoError(RuntimeError):
    """ffprobe or ffmpeg could not read the video."""


@dataclass(frozen=True)
class VideoInfo:
    """What ffprobe reports about the first video stream."""

    width: int
    height: int
    frame_rate: Fraction
    frame_count: int | None
    codec: str
    pix_fmt: str
    color_space: str
    color_transfer: str
    color_primaries: str
    color_range: str
    timecode: str
    first_frame: int | None = None  # set for image sequences: the number of the first file

    @property
    def has_alpha(self) -> bool:
        return bool(_ALPHA_PIX_FMT.match(self.pix_fmt))

    @property
    def is_rgb(self) -> bool:
        """RGB-coded streams (e.g. PNG, QuickTime Animation) carry no YUV matrix."""
        return self.pix_fmt.startswith(("gbr", "rgb", "bgr", "argb", "abgr", "pal8"))


def _tag(value: object) -> str:
    text = str(value or "").strip().lower()
    return "" if text in {"unknown", "unspecified", "reserved", "n/a"} else text


def _parse_rate(text: str) -> Fraction:
    try:
        rate = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return Fraction(0)
    return rate if rate > 0 else Fraction(0)


SEQUENCE_FRAME_RATE = Fraction(24)


def is_sequence_path(path: str) -> bool:
    """True for an image sequence pattern (####, %04d, @@@@ or $F4 in the file name)."""
    from ob_tools.core.reference import _TOKEN

    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return bool(_TOKEN.search(name))


def sequence_input(path: str, frame_rate: Fraction | None = None) -> tuple[list[str], int, int]:
    """ffmpeg input options for an image sequence: (args, first frame number, frame count)."""
    from ob_tools.core.reference import _TOKEN, frames_on_disk

    frames = [f for f in frames_on_disk(path) if f[0] is not None]
    if not frames:
        raise VideoError(f"No image files match the sequence '{path}'.")
    first_number, first_path = frames[0]
    head, name = first_path.parent, first_path.name
    token = _TOKEN.search(path.replace("\\", "/").rsplit("/", 1)[-1])
    digits = re.search(r"(\d+)(\.[^.]+)$", name)
    if token is None or digits is None:
        raise VideoError(f"Can't read the frame numbers of '{path}'.")
    ff_pattern = str(head / (name[: digits.start(1)] + f"%0{len(digits[1])}d" + digits[2]))
    rate = frame_rate or SEQUENCE_FRAME_RATE
    args = ["-f", "image2", "-start_number", str(first_number), "-framerate", f"{rate.numerator}/{rate.denominator}"]
    return [*args, "-i", ff_pattern], first_number, len(frames)


def input_args(path: str, frame_rate: Fraction | None = None) -> list[str]:
    """ffmpeg/ffprobe input options for a video file or an image sequence pattern."""
    if is_sequence_path(path):
        return sequence_input(path, frame_rate)[0]
    return ["-i", path]


def probe(ffprobe: str, path: str, frame_rate: Fraction | None = None) -> VideoInfo:
    """Read stream properties with ffprobe. `frame_rate` sets an image sequence's rate (default 24)."""
    sequence = sequence_input(path, frame_rate) if is_sequence_path(path) else None
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,duration,codec_name,pix_fmt,"
        "color_space,color_transfer,color_primaries,color_range:stream_tags=timecode,rotate"
        ":stream_side_data=rotation:format=duration:format_tags=timecode",
        "-of",
        "json",
        *(sequence[0] if sequence else [path]),
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=120)  # noqa: S603
    except subprocess.CalledProcessError as e:
        raise VideoError(f"ffprobe could not read '{path}': {e.stderr.strip() or e}") from e
    except subprocess.TimeoutExpired as e:
        raise VideoError(f"ffprobe timed out reading '{path}'") from e

    data = json.loads(done.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise VideoError(f"'{path}' has no video stream.")
    s = streams[0]
    fmt = data.get("format") or {}

    width, height = int(s.get("width") or 0), int(s.get("height") or 0)
    if width <= 0 or height <= 0:
        raise VideoError(f"ffprobe reported no frame size for '{path}'.")

    # ffmpeg applies display-matrix rotation by default, so report the size it will deliver.
    rotation = 0
    for side in s.get("side_data_list") or []:
        if "rotation" in side:
            rotation = int(float(side["rotation"]))
    if not rotation and (s.get("tags") or {}).get("rotate"):
        rotation = int(float(s["tags"]["rotate"]))
    if abs(rotation) % 180 == 90:
        width, height = height, width

    rate = _parse_rate(str(s.get("avg_frame_rate") or "")) or _parse_rate(str(s.get("r_frame_rate") or ""))

    frame_count: int | None = None
    if str(s.get("nb_frames") or "").isdigit() and int(s["nb_frames"]) > 0:
        frame_count = int(s["nb_frames"])
    else:
        duration = s.get("duration") or fmt.get("duration")
        try:
            if duration and rate:
                frame_count = round(float(duration) * float(rate))
        except ValueError:
            frame_count = None

    timecode = (s.get("tags") or {}).get("timecode") or (fmt.get("tags") or {}).get("timecode") or ""
    first_frame = None
    if sequence is not None:
        first_frame, frame_count = sequence[1], sequence[2]
        rate = frame_rate or SEQUENCE_FRAME_RATE

    return VideoInfo(
        width=width,
        height=height,
        frame_rate=rate,
        frame_count=frame_count,
        codec=str(s.get("codec_name") or ""),
        pix_fmt=str(s.get("pix_fmt") or ""),
        color_space=_tag(s.get("color_space")),
        color_transfer=_tag(s.get("color_transfer")),
        color_primaries=_tag(s.get("color_primaries")),
        color_range=_tag(s.get("color_range")),
        timecode=str(timecode),
        first_frame=first_frame,
    )


def resolve_matrix(info: VideoInfo, override: str = MATRIX_AUTO) -> str:
    """Pick the YUV->RGB matrix: the override, else the stream tag, else by frame height.

    ffmpeg itself falls back to BT.601 for untagged video, which shifts the hues of
    HD material, so an untagged HD stream is decoded as BT.709 here instead.
    """
    if override and override != MATRIX_AUTO:
        return override
    tagged = _MATRIX_FROM_TAG.get(info.color_space)
    if tagged:
        return tagged
    return "bt709" if info.height >= 720 else "bt601"


def resolve_range(info: VideoInfo, override: str = RANGE_AUTO) -> str:
    """Pick limited (tv) or full (pc) code range: the override, else the stream tag, else limited."""
    if override == RANGE_FULL:
        return "pc"
    if override == RANGE_LIMITED:
        return "tv"
    if info.color_range in {"pc", "jpeg", "full"}:
        return "pc"
    return "tv"


def decode_command(  # noqa: PLR0913
    ffmpeg: str,
    path: str,
    info: VideoInfo,
    *,
    start_frame: int = 0,
    frame_count: int = 0,
    with_alpha: bool = False,
    matrix: str = MATRIX_AUTO,
    yuv_range: str = RANGE_AUTO,
    reformat: Reformat | None = None,
) -> list[str]:
    """Build the ffmpeg command that streams 16-bit RGB(A) frames to stdout."""
    filters: list[str] = []
    if start_frame > 0 or frame_count > 0:
        trim = f"trim=start_frame={start_frame}"
        if frame_count > 0:
            trim += f":end_frame={start_frame + frame_count}"
        filters += [trim, "setpts=PTS-STARTPTS"]

    out_fmt = "rgba64le" if with_alpha else "rgb48le"
    flags = "accurate_rnd+full_chroma_int+full_chroma_inp"
    scaled = None
    if reformat is not None and (reformat.width, reformat.height) != (info.width, info.height):
        if reformat.filter not in RESIZE_FILTERS:
            raise VideoError(f"Unknown resize filter '{reformat.filter}'. Use one of {', '.join(RESIZE_FILTERS)}.")
        scaled = reformat.scaled_size(info.width, info.height)
        flags = f"{reformat.filter}+{flags}"
    scale = f"scale=flags={flags}"
    if scaled is not None:
        scale += f":w={scaled[0]}:h={scaled[1]}"
    if not info.is_rgb:
        scale += f":in_color_matrix={resolve_matrix(info, matrix)}:in_range={resolve_range(info, yuv_range)}"
    filters += [scale, f"format={out_fmt}"]
    if scaled is not None and reformat is not None and scaled != (reformat.width, reformat.height):
        cw, ch = min(scaled[0], reformat.width), min(scaled[1], reformat.height)
        if (cw, ch) != scaled:
            filters.append(f"crop={cw}:{ch}:{(scaled[0] - cw) // 2}:{(scaled[1] - ch) // 2}")
        if (cw, ch) != (reformat.width, reformat.height):
            pad_colour = "black@0" if with_alpha else "black"
            filters.append(
                f"pad={reformat.width}:{reformat.height}:{(reformat.width - cw) // 2}:{(reformat.height - ch) // 2}"
                f":color={pad_colour}"
            )

    return [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        *input_args(path, info.frame_rate),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        # One output frame per decoded frame: no duplicates or drops for variable frame rate sources.
        "-fps_mode",
        "passthrough",
        "-vf",
        ",".join(filters),
        "-f",
        "rawvideo",
        "-pix_fmt",
        out_fmt,
        "-",
    ]


class FrameReader:
    """Stream decoded frames from ffmpeg as float32 arrays in [0, 1].

    Use as a context manager; `read()` returns an (H, W, C) array, or None at the end.
    """

    def __init__(self, cmd: list[str], width: int, height: int, channels: int) -> None:
        self._cmd = cmd
        self._shape = (height, width, channels)
        self._frame_bytes = width * height * channels * 2
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr: IO[bytes] | None = None

    def __enter__(self) -> FrameReader:
        self._stderr = tempfile.TemporaryFile()  # noqa: SIM115 - closed in __exit__
        self._proc = subprocess.Popen(self._cmd, stdout=subprocess.PIPE, stderr=self._stderr)  # noqa: S603
        return self

    def read(self) -> np.ndarray | None:
        assert self._proc is not None and self._proc.stdout is not None
        buf = self._proc.stdout.read(self._frame_bytes)
        if not buf:
            return None
        if len(buf) != self._frame_bytes:
            raise VideoError(f"ffmpeg returned a partial frame ({len(buf)} of {self._frame_bytes} bytes).")
        pixels = np.frombuffer(buf, dtype="<u2").reshape(self._shape)
        return pixels.astype(np.float32) / np.float32(_UINT16_MAX)

    def finish(self) -> None:
        """Wait for ffmpeg and raise with its message if it failed."""
        assert self._proc is not None
        code = self._proc.wait(timeout=60)
        if code != 0:
            raise VideoError(f"ffmpeg failed (exit {code}): {self.stderr_text() or 'no message'}")

    def stderr_text(self) -> str:
        if self._stderr is None:
            return ""
        self._stderr.seek(0)
        return self._stderr.read().decode("utf-8", "replace").strip()[-2000:]

    def __exit__(self, *exc: object) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.kill()
            if self._proc.stdout is not None:
                self._proc.stdout.close()
            self._proc.wait()
        if self._stderr is not None:
            self._stderr.close()
