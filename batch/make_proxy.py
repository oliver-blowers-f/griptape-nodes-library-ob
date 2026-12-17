#!/usr/bin/env python3
"""Make a review proxy movie from an EXR sequence: OCIO display transform, H.264 MOV, frame burn-in.

    python make_proxy.py /path/shot_denoise.######.exr [--out X_proxy.mov] [--colourspace ACEScg]

Reads every frame of the sequence that exists on disk, converts it from the scene colourspace to a
display with the ACES studio OCIO config (default: ACEScg -> "sRGB - Display" / "ACES 2.0 - SDR 100
nits (Rec.709)"), scales it to at most 1920 wide, burns in the frame number and pipes it to ffmpeg
(libx264, yuv420p, Rec.709/sRGB tags). Run it with a Python that has numpy, OpenEXR, PyOpenColorIO
and Pillow, e.g. the OB TOOLING library's .venv. The Flow bridge runs it after making a Version.

--still makes one JPEG of the first frame instead (no ffmpeg, no burn-in), cropped to the picture (display window)
so undistort overscan isn't shown: the Flow thumbnail of a single-frame Version.

The last line printed is  PROXY_RESULT {"ok": ..., "movie": ..., "frames": ..., "error": ...}.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_CONFIG = "ocio://studio-config-latest"
DEFAULT_DISPLAY = "sRGB - Display"
DEFAULT_VIEW = "ACES 2.0 - SDR 100 nits (Rec.709)"
DEFAULT_COLOURSPACE = "ACEScg"
GRIPTAPE_FFMPEG = Path(
    "~/Library/Application Support/Griptape Nodes/xdg_data_home/griptape_nodes/ffmpeg/bin/darwin_arm64/ffmpeg"
).expanduser()

_FRAME_TOKEN = re.compile(r"(#+|%0(\d+)d|@+)")


class ProxyError(Exception):
    """The proxy can't be made (no frames, no ffmpeg, unreadable EXR, OCIO problem)."""


def sequence_frames(pattern: str) -> list[tuple[int, Path]]:
    """(frame, path) for the frames of a '####' / '%04d' sequence that exist, in order."""
    folder, base = os.path.split(pattern)
    tokens = list(_FRAME_TOKEN.finditer(base))
    if not tokens:
        return [(0, Path(pattern))] if os.path.isfile(pattern) else []
    if not os.path.isdir(folder or "."):
        return []
    m = tokens[-1]
    rx = re.compile(re.escape(base[: m.start()]) + r"(-?\d+)" + re.escape(base[m.end():]) + "$")
    found = [(int(f.group(1)), Path(folder or ".") / f.group(0)) for f in map(rx.match, os.listdir(folder or ".")) if f]
    return sorted(found)


def default_movie_path(pattern: str) -> Path:
    """/x/v002/PINE_0010_denoise.######.exr -> /x/v002/PINE_0010_denoise_proxy.mov"""
    folder, base = os.path.split(pattern)
    tokens = list(_FRAME_TOKEN.finditer(base))
    stem = (base[: tokens[-1].start()] if tokens else os.path.splitext(base)[0]).rstrip("._-") or "frames"
    return Path(folder or ".") / f"{stem}_proxy.mov"


def proxy_size(width: int, height: int, max_width: int) -> tuple[int, int]:
    """Scale down to max_width keeping the aspect; both sides even (yuv420p needs it)."""
    if max_width and width > max_width:
        height = round(height * max_width / width)
        width = max_width
    return max(2, width - width % 2), max(2, height - height % 2)


def find_ffmpeg(explicit: str = "") -> str:
    for cand in (explicit, os.environ.get("FFMPEG", ""), str(GRIPTAPE_FFMPEG), shutil.which("ffmpeg") or ""):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise ProxyError("no ffmpeg found (pass --ffmpeg, set $FFMPEG, or install Griptape Nodes' ffmpeg)")


def ffmpeg_command(ffmpeg: str, width: int, height: int, fps: float, out: Path, crf: int = 18) -> list[str]:
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", f"{fps:g}", "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "iec61966-2-1", "-colorspace", "bt709", "-color_range", "tv",
        "-movflags", "+faststart", "-f", "mov", str(out),
    ]  # fmt: skip


def _rgb(path: Path):  # noqa: ANN202 - numpy is imported lazily
    import numpy as np
    import OpenEXR

    f = OpenEXR.File(str(path), separate_channels=True)
    ch = f.channels()
    for names in (("R", "G", "B"), ("rgba.R", "rgba.G", "rgba.B"), ("r", "g", "b")):
        if all(n in ch for n in names):
            return np.dstack([np.asarray(ch[n].pixels, dtype=np.float32) for n in names])
    if "Y" in ch:
        y = np.asarray(ch["Y"].pixels, dtype=np.float32)
        return np.dstack([y, y, y])
    raise ProxyError(f"{path.name} has no R, G, B channels (it has {', '.join(sorted(ch))})")


def _processor(config_src: str, colourspace: str, display: str, view: str):  # noqa: ANN202
    import PyOpenColorIO as ocio

    config = ocio.Config.CreateFromFile(config_src)
    names = {c.getName() for c in config.getColorSpaces()}
    if colourspace not in names:
        raise ProxyError(f"colourspace '{colourspace}' is not in the OCIO config {config_src}")
    if display not in config.getDisplays() or view not in config.getViews(display):
        raise ProxyError(f"display/view '{display}' / '{view}' is not in the OCIO config {config_src}")
    t = ocio.DisplayViewTransform(src=colourspace, display=display, view=view)
    return config.getProcessor(t).getDefaultCPUProcessor()


def _burn_in(img, text: str):  # noqa: ANN001, ANN202 - PIL image
    from PIL import ImageDraw, ImageFont

    size = max(12, img.height // 28)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(img)
    box = draw.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    pad = size // 2
    x, y = img.width - w - 2 * pad, img.height - h - 2 * pad
    draw.rectangle((x - pad, y - pad, x + w + pad, y + h + pad + box[1]), fill=(0, 0, 0))
    draw.text((x, y), text, font=font, fill=(235, 235, 235))
    return img


def make_proxy(  # noqa: PLR0913
    pattern: str,
    out: Path | None = None,
    colourspace: str = DEFAULT_COLOURSPACE,
    display: str = DEFAULT_DISPLAY,
    view: str = DEFAULT_VIEW,
    fps: float = 24.0,
    max_width: int = 1920,
    burn_in: bool = True,
    ffmpeg: str = "",
    config_src: str = "",
) -> dict:
    import numpy as np
    from PIL import Image

    frames = sequence_frames(pattern)
    if not frames:
        raise ProxyError(f"no frames on disk for {pattern}")
    out = Path(out) if out else default_movie_path(pattern)
    cs = colourspace if colourspace and colourspace.lower() != "auto" else DEFAULT_COLOURSPACE
    proc = _processor(config_src or os.environ.get("OCIO", "").strip() or DEFAULT_CONFIG, cs, display, view)
    ffmpeg = find_ffmpeg(ffmpeg)

    first = _rgb(frames[0][1])
    width, height = proxy_size(first.shape[1], first.shape[0], max_width)
    tmp = out.with_name(out.stem + ".partial" + out.suffix)
    cmd = ffmpeg_command(ffmpeg, width, height, fps, tmp)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i, (frame, path) in enumerate(frames):
            rgb = first if i == 0 else _rgb(path)
            rgb = np.ascontiguousarray(np.nan_to_num(rgb, nan=0.0, posinf=0.0, neginf=0.0), dtype=np.float32)
            proc.applyRGB(rgb)
            img = Image.fromarray((np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8), "RGB")
            if img.size != (width, height):
                img = img.resize((width, height), Image.Resampling.LANCZOS)
            if burn_in:
                img = _burn_in(img, str(frame))
            p.stdin.write(img.tobytes())
        p.stdin.close()
        err = p.stderr.read().decode(errors="replace")
        if p.wait() != 0:
            raise ProxyError(f"ffmpeg failed: {err.strip()[-500:]}")
    except BaseException:
        p.kill()
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, out)
    return {
        "ok": True,
        "movie": str(out),
        "frames": len(frames),
        "first": frames[0][0],
        "last": frames[-1][0],
        "size": f"{width}x{height}",
        "fps": fps,
        "transform": f"{cs} -> {display} / {view}",
    }


def _picture(path: Path):  # noqa: ANN202
    """The frame's RGB inside its display window (black where the EXR has no pixels)."""
    import numpy as np
    import OpenEXR

    rgb = _rgb(path)
    h = OpenEXR.File(str(path), header_only=True).header()
    (dx0, dy0), _ = h["dataWindow"]
    (x0, y0), (x1, y1) = h["displayWindow"]
    out = np.zeros((int(y1 - y0) + 1, int(x1 - x0) + 1, 3), np.float32)
    ox, oy = int(dx0 - x0), int(dy0 - y0)
    top, left = max(0, oy), max(0, ox)
    bottom, right = min(out.shape[0], oy + rgb.shape[0]), min(out.shape[1], ox + rgb.shape[1])
    if bottom > top and right > left:
        out[top:bottom, left:right] = rgb[top - oy : bottom - oy, left - ox : right - ox]
    return out


def make_still(pattern: str, out: Path | None = None, colourspace: str = DEFAULT_COLOURSPACE,  # noqa: PLR0913
               display: str = DEFAULT_DISPLAY, view: str = DEFAULT_VIEW, max_width: int = 1920, config_src: str = "") -> dict:
    """One JPEG of the first frame, through the same display transform as the movies."""
    import numpy as np
    from PIL import Image

    frames = sequence_frames(pattern)
    if not frames:
        raise ProxyError(f"no frames on disk for {pattern}")
    movie = default_movie_path(pattern)
    out = Path(out) if out else movie.with_name(movie.name.replace("_proxy.mov", "_still.jpg"))
    cs = colourspace if colourspace and colourspace.lower() != "auto" else DEFAULT_COLOURSPACE
    proc = _processor(config_src or os.environ.get("OCIO", "").strip() or DEFAULT_CONFIG, cs, display, view)
    rgb = np.ascontiguousarray(np.nan_to_num(_picture(frames[0][1]), nan=0.0, posinf=0.0, neginf=0.0), dtype=np.float32)
    proc.applyRGB(rgb)
    img = Image.fromarray((np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8), "RGB")
    size = proxy_size(img.width, img.height, max_width)
    if img.size != size:
        img = img.resize(size, Image.Resampling.LANCZOS)
    img.save(out, quality=92, subsampling=0)
    return {"ok": True, "movie": str(out), "frames": 1, "first": frames[0][0], "last": frames[0][0],
            "size": f"{size[0]}x{size[1]}", "transform": f"{cs} -> {display} / {view}"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("pattern", help="EXR sequence, e.g. /path/shot.####.exr")
    ap.add_argument("--out", type=Path, help="movie path (default <name>_proxy.mov beside the frames)")
    ap.add_argument("--colourspace", default=DEFAULT_COLOURSPACE, help="scene colourspace of the EXRs (auto = ACEScg)")
    ap.add_argument("--display", default=DEFAULT_DISPLAY)
    ap.add_argument("--view", default=DEFAULT_VIEW)
    ap.add_argument("--fps", type=float, default=24.0)
    ap.add_argument("--max-width", type=int, default=1920)
    ap.add_argument("--still", action="store_true", help="one JPEG of the first frame (<name>_still.jpg)")
    ap.add_argument("--no-burn-in", action="store_true")
    ap.add_argument("--ffmpeg", default="")
    ap.add_argument("--ocio", default="", help="OCIO config (default $OCIO, else the ACES studio config)")
    args = ap.parse_args(argv)
    try:
        result = make_still(args.pattern, args.out, args.colourspace, args.display, args.view, args.max_width,
                            args.ocio) if args.still else make_proxy(args.pattern, args.out, args.colourspace, args.display, args.view, args.fps,
                            args.max_width, not args.no_burn_in, args.ffmpeg, args.ocio)
    except Exception as e:  # noqa: BLE001 - one plain line for the bridge
        result = {"ok": False, "movie": "", "error": f"{type(e).__name__}: {e}"}
    print("PROXY_RESULT " + json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
