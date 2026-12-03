"""The cleanup job, step by step, free of Griptape so tests and the batch runner can use it.

1. `prepare`: read the object list, write a display-referred proxy MP4 of the plate for SAM 3, and
   save `job.json` in a work folder next to the output.
2. `crop_object`: per object, join SAM's mask videos into one matte per frame, find a padded box
   around it for the whole shot, and write that box of the plate as an MP4 for the video edit model.
3. `make_element`: per object, bring the edited video back to scene-linear, keep it only inside the
   parts of the object's matte that the edit changed, extended to what the edit also changed right
   next to the object (reflections, clips, rope ends the mask missed), grown and softened; match its
   colour locally to the plate around the matte, and write it as an unpremultiplied RGBA element
   sequence (RGB = the whole clean patch, A = the matte).
4. `merge`: write the multilayer cleanup EXR (comp, PLATE, one RGBA layer per element, whose alpha is
   its matte) and a Nuke script. Objects with no element (failed or skipped) are left out and reported.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

from ob_tools.core import colour
from ob_tools.core import denoise_job as djob
from ob_tools.core.cleanup import combine, masks, media
from ob_tools.core.cleanup import nuke as nk
from ob_tools.core.cleanup.objects import CleanupObject, parse_objects
from ob_tools.core.paths import frame_path
from ob_tools.core.reference import _rational

JOB_FILE = "job.json"
DEFAULT_FPS = Fraction(24)
DEFAULT_EDIT_PROMPT = (
    "Remove the {prompt} from the video. Fill where it was with the background behind it, matching the "
    "surrounding texture, lighting, grain and camera motion. Keep everything else exactly the same."
)
_FRAME_TOKEN = re.compile(r"(#+|%0\d+d|@+)")


class CleanupError(ValueError):
    """Anything in the cleanup job that the user has to fix."""


@dataclass
class Job:
    job_path: str
    work_dir: str
    plate: str
    frames: list[tuple[int, str]]
    colourspace: str
    config_source: str
    context_vars: dict[str, str]
    display: str
    view: str
    data_window: tuple[int, int, int, int]  # x0, y0, x1, y1 inclusive
    display_window: tuple[int, int, int, int]
    fps: str
    proxy_video: str
    proxy_size: tuple[int, int]
    objects: list[dict]
    output_pattern: str
    nuke_script: str
    shot: str = ""
    redistort_stmap: str = ""
    edit_prompt: str = DEFAULT_EDIT_PROMPT
    pixel_type: str = "HALF"
    compression: str = "ZIP"
    notes: list[str] = field(default_factory=list)

    # --- helpers ---------------------------------------------------------------------------
    @property
    def data_size(self) -> tuple[int, int]:
        x0, y0, x1, y1 = self.data_window
        return x1 - x0 + 1, y1 - y0 + 1

    @property
    def frame_rate(self) -> Fraction:
        return Fraction(self.fps)

    def cleanup_objects(self) -> list[CleanupObject]:
        return [CleanupObject(**o) for o in self.objects]

    def object(self, name: str) -> CleanupObject:
        for o in self.cleanup_objects():
            if o.name == name:
                return o
        raise CleanupError(
            f"No object named '{name}' in this job. It has: {', '.join(o['name'] for o in self.objects)}."
        )

    def object_dir(self, name: str) -> Path:
        return Path(self.work_dir) / name

    def items(self, *, pending_only: bool = False) -> list[dict]:
        """The objects as For Each items: name, prompt (for the mask node), edit_prompt, job, proxy_video.

        pending_only leaves out objects that already have an element (from an earlier run of this job).
        """
        return [
            {
                **o,
                "edit_prompt": self.edit_prompt.format(prompt=o["prompt"], name=o["name"]),
                "job": self.job_path,
                "proxy_video": self.proxy_video,
            }
            for o in self.objects
            if not (pending_only and element_ready(self, o["name"]))
        ]

    def save(self) -> Path:
        path = Path(self.job_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2))
        return path


def load_job(path: str | Path) -> Job:
    p = Path(str(path).strip())
    if p.is_dir():
        p = p / JOB_FILE
    if not p.is_file():
        raise CleanupError(f"No cleanup job at '{path}'. Connect the 'job' output of Cleanup Prep.")
    data = json.loads(p.read_text())
    for key in ("data_window", "display_window", "proxy_size"):
        data[key] = tuple(data[key])
    data["frames"] = [tuple(f) for f in data["frames"]]
    return Job(**data)


def item_dict(item: object) -> dict:
    """A For Each item as a dict ({} if it is only a name)."""
    if isinstance(item, dict):
        return item
    if isinstance(item, str) and item.strip().startswith("{"):
        try:
            data = json.loads(item)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def item_name(item: object) -> str:
    """An object's name from a For Each item (the dict from Cleanup Prep) or a plain name string."""
    if isinstance(item, dict):
        return str(item.get("name") or "")
    if isinstance(item, str):
        text = item.strip()
        if text.startswith("{"):
            try:
                return str(json.loads(text).get("name") or "")
            except ValueError:
                return text
        return text
    return str(getattr(item, "value", "") or "")


# --- colour ------------------------------------------------------------------------------------


def _view(config: ocio.Config) -> tuple[str, str]:
    displays = colour.display_names(config)
    display = colour.DEFAULT_DISPLAY if colour.DEFAULT_DISPLAY in displays else config.getDefaultDisplay()
    views = colour.view_names(config, display)
    view = colour.DEFAULT_VIEW if colour.DEFAULT_VIEW in views else config.getDefaultView(display)
    return display, view


def view_processors(job: Job) -> tuple[ocio.CPUProcessor, ocio.CPUProcessor]:
    """(plate -> display 0-1, display -> plate) using the job's display/view."""
    config = colour.load_config(job.config_source)
    context = config.getCurrentContext()
    if job.context_vars:
        context = context.createEditableCopy()
        for k, v in job.context_vars.items():
            context[k] = str(v)
    t = ocio.DisplayViewTransform(src=job.colourspace, display=job.display, view=job.view)
    try:
        fwd = config.getProcessor(context, t, ocio.TRANSFORM_DIR_FORWARD).getDefaultCPUProcessor()
        inv = config.getProcessor(context, t, ocio.TRANSFORM_DIR_INVERSE).getDefaultCPUProcessor()
    except Exception as e:
        raise CleanupError(f"OCIO can't build '{job.colourspace}' -> '{job.display}/{job.view}': {e}") from e
    return fwd, inv


# --- plate -------------------------------------------------------------------------------------


def read_plate(path: str | Path) -> tuple[dict, np.ndarray]:
    """(header, RGB float32 over the data window)."""
    header, channels = djob.read_exr(Path(path))
    names = djob.rgb_names(channels, Path(path))
    return header, np.stack([channels[n].astype(np.float32) for n in names], axis=-1)


def _input_colourspace(config: ocio.Config, header: dict, choice: str) -> tuple[str, str]:
    """The plate's colourspace and where it came from (same rules as Denoise and Lens Undistort)."""
    if choice and choice not in (djob.AUTO, colour.INPUT_AUTO):
        return djob._need(config, choice, "input_colorspace"), ""
    tagged = str(header.get("colorspace") or "")
    if tagged and config.getColorSpace(tagged) is not None:
        return config.getColorSpace(tagged).getName(), "from the EXR's colorspace attribute"
    return djob._need(config, djob.FALLBACK_EXR_SPACE, "input_colorspace"), f"assumed {djob.FALLBACK_EXR_SPACE}"


def _window(header: dict, key: str) -> tuple[int, int, int, int]:
    (x0, y0), (x1, y1) = header.get(key, header["dataWindow"])
    return int(x0), int(y0), int(x1), int(y1)


def _even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


# FLUX Video Edit returns clips up to this size (multiples of 32) unchanged. Bigger ones it shrinks
# to about 0.85 MP *and centre-crops* to its own multiples of 32: a 1920x768 crop came back as
# 1472x576, missing ~1% top and bottom, so stretching it back misaligned the whole element.
EDIT_MAX_PIXELS = 819_200  # 1280 x 640; 1216 x 704 (856k) has come back unchanged


def edit_size(width: int, height: int, *, max_side: int = 1920, max_pixels: int = EDIT_MAX_PIXELS) -> tuple[int, int]:
    """The size to encode a crop at for the edit model: at most `max_side` and `max_pixels`, both
    sides multiples of 32 (16 for tiny crops), so the model sends back exactly this size. The small
    change of aspect this needs is undone when the result is scaled back to the crop."""
    scale = min(1.0, max_side / max(width, height), (max_pixels / float(width * height)) ** 0.5)
    step = 32 if min(width, height) * scale >= 64 else 16  # noqa: PLR2004

    def _snap(v: float) -> int:
        return max(step, int(v * scale // step) * step)

    return _snap(width), _snap(height)


def default_output(plate: str, shot: str = "") -> str:
    """Next to the plate's folder: ../cleanup/<shot or plate name>_cleanup.####.exr."""
    p = Path(plate)
    stem = shot or _FRAME_TOKEN.sub("", p.name).split(".")[0].rstrip("._") or "plate"
    return str(p.parent.parent / "cleanup" / f"{stem}_cleanup.####.exr")


def output_and_work_dir(plate: str, output_pattern: str = "", shot: str = "") -> tuple[str, Path]:
    """(cleanup EXR #### pattern, work folder beside it) for a plate and an optional output_file."""
    output_pattern = (output_pattern or default_output(plate, shot)).strip()
    if not _FRAME_TOKEN.search(Path(output_pattern).name):
        raise CleanupError(f"output_file '{output_pattern}' needs a frame token such as ####.")
    stem = _FRAME_TOKEN.split(Path(output_pattern).name)[0].rstrip("._") or "cleanup"
    return output_pattern, Path(output_pattern).parent / f"_work_{stem}"


def prepare(  # noqa: PLR0913
    *,
    plate: str,
    description: str,
    ffmpeg: str,
    output_pattern: str = "",
    input_colorspace: str = "auto",
    config_source: str = "",
    context_vars: dict[str, str] | None = None,
    start_frame: int = 0,
    max_frames: int = 0,
    proxy_width: int = 1280,
    shot: str = "",
    redistort_stmap: str = "",
    edit_prompt: str = "",
    pixel_type: str = "HALF",
    compression: str = "ZIP",
) -> Job:
    objects = parse_objects(description)
    frames = djob.exr_frames(plate, start_frame, max_frames)
    if frames[0][0] is None:
        raise CleanupError("The plate must be a numbered EXR sequence (e.g. plate.####.exr).")
    output_pattern, work = output_and_work_dir(plate, output_pattern, shot)

    first_header = OpenEXR.File(str(frames[0][1]), header_only=True).header()
    config_source = config_source or colour.config_source()
    config = colour.load_config(config_source)
    src, note = _input_colourspace(config, first_header, input_colorspace)
    display, view = _view(config)
    fps = _rational(first_header.get("framesPerSecond")) or DEFAULT_FPS

    data_window = _window(first_header, "dataWindow")
    w, h = data_window[2] - data_window[0] + 1, data_window[3] - data_window[1] + 1
    pw = _even(min(proxy_width or w, w))
    ph = _even(h * pw / w)

    job = Job(
        job_path=str(work / JOB_FILE),
        work_dir=str(work),
        plate=plate,
        frames=[(int(n), str(p)) for n, p in frames],
        colourspace=src,
        config_source=config_source,
        context_vars=dict(context_vars or {}),
        display=display,
        view=view,
        data_window=data_window,
        display_window=_window(first_header, "displayWindow"),
        fps=str(fps),
        proxy_video=str(work / "proxy.mp4"),
        proxy_size=(pw, ph),
        objects=[asdict(o) for o in objects],
        output_pattern=output_pattern,
        nuke_script=str(work.parent / f"{work.name.removeprefix('_work_')}.nk"),
        shot=shot,
        redistort_stmap=redistort_stmap,
        edit_prompt=edit_prompt or DEFAULT_EDIT_PROMPT,
        pixel_type=pixel_type,
        compression=compression,
        notes=[f"plate colourspace {src}" + (f" ({note})" if note else "")],
    )
    kept = _carry_over(job)
    if kept:
        job.notes.append(f"kept finished element(s) from the last run: {', '.join(kept)}")
    fwd, _ = view_processors(job)

    def _proxy_frames():
        for _, path in job.frames:
            _, rgb = read_plate(path)
            if rgb.shape[:2] != (h, w):
                raise CleanupError(f"{Path(path).name} is {rgb.shape[1]}x{rgb.shape[0]}, the first frame is {w}x{h}.")
            yield media.to_uint8(djob.apply_rgb(fwd, rgb))

    media.write_mp4(ffmpeg, Path(job.proxy_video), _proxy_frames(), w, h, fps, out_size=(pw, ph))
    job.save()
    return job


def _carry_over(job: Job) -> list[str]:
    """Keep elements from an earlier run of the same job (same plate, frames and object prompt).

    Anything that changed is marked unfinished so it is redone. Returns the names kept.
    """
    path = Path(job.job_path)
    if not path.is_file():
        return []
    try:
        old = load_job(path)
    except Exception:  # noqa: BLE001 - an unreadable old job just means starting fresh
        return []
    same_shot = old.frames == job.frames and old.data_window == job.data_window and old.colourspace == job.colourspace
    old_prompts = {o["name"]: o["prompt"] for o in old.objects}
    kept = []
    for o in job.objects:
        marker = job.object_dir(o["name"]) / "element.json"
        if not marker.is_file():
            continue
        if same_shot and old_prompts.get(o["name"]) == o["prompt"] and old.edit_prompt == job.edit_prompt:
            kept.append(o["name"])
        else:
            marker.unlink()
    return kept


# --- masks -------------------------------------------------------------------------------------


def _masks_path(job: Job, name: str) -> Path:
    return job.object_dir(name) / "masks.npz"


def load_sam_masks(ffmpeg: str, videos: list[str], size: tuple[int, int], count: int) -> np.ndarray:
    """Union of SAM's per-object mask videos as (count, h, w) bool at proxy size."""
    w, h = size
    out = np.zeros((count, h, w), dtype=bool)
    for video in videos:
        for i, frame in enumerate(media.read_frames(ffmpeg, video, w, h, gray=True)):
            if i >= count:
                break
            out[i] |= frame >= 0.5
    return out


def sample_mask(mask: np.ndarray, box: masks.Box, scale_x: float, scale_y: float) -> np.ndarray:
    """Bilinear sample of a low-res mask over a full-res box (box in full-res array pixels)."""
    m = mask.astype(np.float32)
    h, w = m.shape
    xs = np.clip((np.arange(box.x0, box.x1) + 0.5) / scale_x - 0.5, 0, w - 1)
    ys = np.clip((np.arange(box.y0, box.y1) + 0.5) / scale_y - 0.5, 0, h - 1)
    x0 = np.floor(xs).astype(int)
    y0 = np.floor(ys).astype(int)
    x1, y1 = np.minimum(x0 + 1, w - 1), np.minimum(y0 + 1, h - 1)
    fx, fy = (xs - x0)[None, :], (ys - y0)[:, None]
    top = m[y0][:, x0] * (1 - fx) + m[y0][:, x1] * fx
    bot = m[y1][:, x0] * (1 - fx) + m[y1][:, x1] * fx
    return top * (1 - fy) + bot * fy


def outlier_frames(
    areas: list[float] | np.ndarray, total: float, *, max_jump: float = 3.0, min_fraction: float = 0.05
) -> list[int]:
    """Frames whose mask suddenly covers far more than the rest of the shot.

    A frame is an outlier when its area is more than `max_jump` x the median of the non-empty frames
    AND more than `min_fraction` of `total` (the frame's area), so small masks that wobble (a rope
    going from 0.5% to 2%) are left alone. Text-prompted segmentation sometimes grabs the background
    (the water around a rope) for a few frames; those frames are the ones this finds.
    """
    a = np.asarray(areas, np.float64)
    nonzero = a[a > 0]
    if nonzero.size < 3 or total <= 0:
        return []
    bar = max(max_jump * float(np.median(nonzero)), min_fraction * float(total))
    return [int(i) for i in np.flatnonzero(a > bar)]


def nearest_good(count: int, bad: list[int]) -> dict[int, int]:
    """For each bad frame, the nearest frame that isn't bad (earlier wins a tie). Empty if all are bad."""
    bad_set = set(bad)
    good = [i for i in range(count) if i not in bad_set]
    if not good:
        return {}
    g = np.asarray(good)
    return {i: int(g[np.argmin(np.abs(g - i) * 2 + (g > i))]) for i in bad}


def _frame_list(frames: list[int], first: int = 0) -> str:
    """[3, 4, 5, 9] -> '3-5, 9' (offset by `first`)."""
    out: list[str] = []
    for f in sorted(frames):
        if out and out[-1][1] == f - 1:
            out[-1][1] = f
        else:
            out.append([f, f])
    return ", ".join(f"{a + first}" if a == b else f"{a + first}-{b + first}" for a, b in out)


@dataclass
class Crop:
    name: str
    video: str
    edit_prompt: str
    box: tuple[int, int, int, int]
    encode_size: tuple[int, int]
    frames: int
    fps: str
    note: str = ""
    mask_video: str = ""  # the object's mask over the same crop (white on black), for checking and inpainting


def crop_object(  # noqa: PLR0913
    job: Job,
    name: str,
    mask_videos: list[str],
    ffmpeg: str,
    *,
    padding: float = 0.5,
    max_edit_size: int = 1920,
    max_seconds: float = 15.0,
    max_jump: float = 3.0,
    max_mask_fraction: float = 0.25,
) -> Crop:
    """Join SAM's masks for one object, find its crop for the whole shot and write the clip to edit.

    Frames where the mask suddenly covers far more than the rest of the shot (see outlier_frames)
    take the mask of the nearest good frame. An object whose mask still covers more than
    `max_mask_fraction` of the frame on a typical frame is refused: the prompt has found the
    background, and editing it would regenerate most of the plate (0 = no limit).
    """
    obj = job.object(name)
    n = len(job.frames)
    pw, ph = job.proxy_size
    if not mask_videos:
        raise CleanupError(f"SAM 3 found nothing for '{obj.prompt}' ({name}). Try a simpler noun or another frame.")
    stack = load_sam_masks(ffmpeg, mask_videos, (pw, ph), n)
    if not stack.any():
        raise CleanupError(f"The masks for '{name}' are empty on every frame.")
    notes = []
    areas = stack.reshape(n, -1).sum(axis=1)
    bad = outlier_frames(areas, pw * ph, max_jump=max_jump)
    swap = nearest_good(n, bad)
    for i, j in swap.items():
        stack[i] = stack[j]
    if swap:
        first = job.frames[0][0]
        notes.append(
            f"mask jumped to cover much more of the frame on frame(s) {_frame_list(list(swap), first)}; "
            "used the nearest good frame's mask there"
        )
    typical = float(np.median(stack.reshape(n, -1).mean(axis=1)))
    if max_mask_fraction > 0 and typical > max_mask_fraction:
        raise CleanupError(
            f"The mask for '{name}' ('{obj.prompt}') covers {100 * typical:.0f}% of the frame, more than the "
            f"{100 * max_mask_fraction:.0f}% limit, so it has probably found the background rather than the "
            "object. Describe the object more narrowly (e.g. what it is attached to, its colour), or remove it "
            "from the task description."
        )
    d = job.object_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(_masks_path(job, name), masks=np.packbits(stack, axis=-1), shape=np.array(stack.shape))

    w, h = job.data_size
    sx, sy = w / pw, h / ph
    pbox = masks.bounding_box(stack)
    full = masks.Box(int(pbox.x0 * sx), int(pbox.y0 * sy), int(np.ceil(pbox.x1 * sx)), int(np.ceil(pbox.y1 * sy)))
    box = masks.crop_box(full, w, h, padding=padding, multiple=32, minimum=256)
    ew, eh = edit_size(box.width, box.height, max_side=max_edit_size)

    fps = job.frame_rate
    if n / float(fps) > max_seconds:
        fps = Fraction(int(np.ceil(n / max_seconds)))
        notes.append(
            f"{n} frames is longer than {max_seconds:g}s at {float(job.frame_rate):g} fps, so the edit clip plays at "
            f"{fps} fps to fit. Results on long shots may be weaker; split the shot if they are."
        )
    note = "\n".join(notes)

    fwd, _ = view_processors(job)

    def _frames():
        for _, path in job.frames:
            _, rgb = read_plate(path)
            yield media.to_uint8(djob.apply_rgb(fwd, masks.crop(rgb, box)))

    video = d / f"{name}_crop.mp4"
    media.write_mp4(ffmpeg, video, _frames(), box.width, box.height, fps, out_size=(ew, eh))

    def _mask_frames():  # noqa: ANN202
        for m in stack:
            g = media.to_uint8(sample_mask(m, box, sx, sy))
            yield np.repeat(g[..., None], 3, axis=2)

    mask_video = d / f"{name}_crop_mask.mp4"
    media.write_mp4(ffmpeg, mask_video, _mask_frames(), box.width, box.height, fps, out_size=(ew, eh), crf=1)
    crop = Crop(
        name=name,
        video=str(video),
        edit_prompt=job.edit_prompt.format(prompt=obj.prompt, name=name),
        box=(box.x0, box.y0, box.x1, box.y1),
        encode_size=(ew, eh),
        frames=n,
        fps=str(fps),
        note=note,
        mask_video=str(mask_video),
    )
    (d / "crop.json").write_text(json.dumps(asdict(crop), indent=2))
    return crop


def _load_crop(job: Job, name: str) -> tuple[Crop, np.ndarray]:
    d = job.object_dir(name)
    if not (d / "crop.json").is_file():
        raise CleanupError(f"'{name}' has no crop yet. Run Cleanup Crop for it first.")
    data = json.loads((d / "crop.json").read_text())
    data["box"], data["encode_size"] = tuple(data["box"]), tuple(data["encode_size"])
    packed = np.load(_masks_path(job, name))
    shape = tuple(int(v) for v in packed["shape"])
    stack = np.unpackbits(packed["masks"], axis=-1, count=shape[-1]).astype(bool).reshape(shape)
    return Crop(**data), stack


# --- per-object state between the mask/crop loop and the edit loop ------------------------------

FAILED_FILE = "failed.txt"


def mark_failed(job: Job, name: str, reason: str, *, overwrite: bool = False) -> None:
    """Note why an object has no crop, for the edit loop and the task's note. Keeps the first reason
    (the mask node's) unless `overwrite`."""
    d = job.object_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    path = d / FAILED_FILE
    if overwrite or not path.is_file():
        path.write_text(str(reason).strip() + "\n")


def failure_reason(job: Job, name: str) -> str:
    path = job.object_dir(name) / FAILED_FILE
    return path.read_text().strip() if path.is_file() else ""


def reset_object(job: Job, name: str) -> None:
    """Forget an object's crop and failure from an earlier attempt, before masking it again."""
    d = job.object_dir(name)
    for stale in (d / "crop.json", d / FAILED_FILE):
        stale.unlink(missing_ok=True)


def edit_items(job: Job, items: list[dict]) -> tuple[list[dict], list[tuple[str, str]]]:
    """Split the mask/crop loop's objects into those ready to edit (with their crop clip, crop mask
    and edit prompt) and those that failed, with why."""
    ready: list[dict] = []
    failed: list[tuple[str, str]] = []
    for item in items:
        name = item_name(item)
        if not name:
            continue
        if (job.object_dir(name) / "crop.json").is_file() and not failure_reason(job, name):
            crop, _ = _load_crop(job, name)
            ready.append(
                {
                    **item_dict(item),
                    "name": name,
                    "job": job.job_path,
                    "crop_video": crop.video,
                    "crop_mask_video": crop.mask_video,
                    "edit_prompt": crop.edit_prompt,
                }
            )
        else:
            failed.append((name, failure_reason(job, name) or "no mask or crop (see the log)"))
    return ready, failed


# --- elements ----------------------------------------------------------------------------------


def element_pattern(job: Job, name: str) -> str:
    return str(job.object_dir(name) / f"{name}.####.exr")


def _ring_gain(plate: np.ndarray, edit: np.ndarray, ring: np.ndarray) -> np.ndarray:
    """Per-channel gain that makes the edit match the plate in the ring around the matte."""
    sel = ring > 0.5
    if sel.sum() < 64:
        return np.ones(3, np.float32)
    p = np.median(plate[sel], axis=0)
    e = np.median(edit[sel], axis=0)
    gain = np.where(np.abs(e) > 1e-4, p / np.where(np.abs(e) > 1e-4, e, 1), 1.0)
    return np.clip(gain, 0.5, 2.0).astype(np.float32)


def _local_gain(plate: np.ndarray, edit: np.ndarray, trust: np.ndarray, radius: int) -> np.ndarray:
    """Per-pixel, per-channel gain that makes the edit's local average match the plate's, (H, W, 3).

    Averages are taken only where `trust` is set (outside the matte, where the plate is the truth) and
    spread inward over about `radius` pixels, so a model that shifts colour differently across the
    crop is corrected where it is pasted. Deep inside a big matte, where no plate is near, it falls
    back to the median gain over the trusted pixels.
    """
    t = (np.asarray(trust) >= 0.5).astype(np.float32)
    fallback = _ring_gain(plate, edit, t)
    wsum = masks.blur(t, radius)
    weight = np.clip(wsum / 0.25, 0.0, 1.0)[..., None]
    out = np.empty(plate.shape, np.float32)
    for c in range(3):
        num = masks.blur(plate[..., c] * t, radius)
        den = masks.blur(edit[..., c] * t, radius)
        ok = (np.abs(den) > 1e-4) & (wsum > 1e-3)
        local = np.where(ok, num / np.where(ok, den, 1.0), fallback[c])
        out[..., c] = np.clip(local, 0.5, 2.0)
    return weight * out + (1.0 - weight) * fallback[None, None, :]


def changed_parts(  # noqa: PLR0913
    mask: np.ndarray,
    box: masks.Box,
    scale_x: float,
    scale_y: float,
    edit_display: np.ndarray,
    plate_display: np.ndarray,
    min_change: float,
) -> tuple[np.ndarray, int, np.ndarray]:
    """The parts of a (proxy) mask that the edit actually changed, at full res over `box`.

    The text-prompted mask often holds more than the object asked for (G-DINO finds both buoys for
    "left buoy"). The edit model only removes the one in its prompt, so each separate blob is kept
    only if the edit differs from the plate there by at least `min_change` (display 0-1, mean of
    RGB) and by at least half as much as the most-changed blob. A single blob is always kept, and so
    is the most-changed one.
    Returns (mask, number of blobs left out, the blobs left out as one mask).
    """
    parts = [sample_mask(p, box, scale_x, scale_y) >= 0.5 for p in masks.components(mask)]
    parts = [p for p in parts if p.any()]
    none = np.zeros((box.height, box.width), bool)
    if not parts:
        return none, 0, none
    if len(parts) == 1 or min_change <= 0:
        return np.logical_or.reduce(parts), 0, none
    diff = np.abs(np.asarray(edit_display, np.float32) - np.asarray(plate_display, np.float32)).mean(axis=-1)
    scores = [float(diff[p].mean()) for p in parts]
    # Video re-encoding changes everything a little, so a part must also change at least half as much
    # as the most-changed part: the removed object stands far above the rest.
    bar = max(min_change, 0.5 * max(scores))
    keep = [p for p, s in zip(parts, scores, strict=True) if s >= bar]
    drop = [p for p, s in zip(parts, scores, strict=True) if s < bar]
    others = np.logical_or.reduce(drop) if drop else none
    return np.logical_or.reduce(keep), len(drop), others


_LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)


def change_maps(edit_display: np.ndarray, plate_display: np.ndarray, blur: int = 4) -> tuple[np.ndarray, np.ndarray]:
    """(colour change, brightness change) between the edit and the plate, display 0-1, lightly blurred.

    Colour change is the distance between the two images' chroma (RGB minus luma) after taking out
    the edit's overall colour shift (its median), so a model that tints the whole clip doesn't light
    up everywhere. Video models regenerate busy texture such as water, which changes brightness all
    over but barely changes colour; what the object leaves behind (a red reflection, a blue clip)
    changes colour. Brightness change is kept for thin bright things like ropes.
    """
    e = np.asarray(edit_display, np.float32)
    p = np.asarray(plate_display, np.float32)
    ye, yp = e @ _LUMA, p @ _LUMA
    dc = (e - ye[..., None]) - (p - yp[..., None])
    dc -= np.median(dc.reshape(-1, 3), axis=0)
    colour = masks.feather(np.linalg.norm(dc, axis=-1), blur)
    luma = masks.feather(np.abs(ye - yp), max(1, blur // 2))
    return colour, luma


def change_extension(  # noqa: PLR0913
    mask: np.ndarray,
    others: np.ndarray,
    edit_display: np.ndarray,
    plate_display: np.ndarray,
    *,
    reach: int,
    threshold: float = 0.035,
    luma_threshold: float = 0.15,
) -> tuple[np.ndarray, np.ndarray]:
    """What the edit changed next to the object that the mask missed. Returns (extension, zone).

    1. Change region: colour change above `threshold`, cleaned with open/close, grown from seeds
       that change at least twice as much (hysteresis).
    2. Only change connected to the object counts: components touching the zone within `reach`
       pixels of the mask (and nearer to it than to `others`, the other objects in the mask), and
       only the part of them inside that zone, so busy regenerated texture can't run off across the
       crop.
    3. Bright thin changes (ropes) above `luma_threshold` are added where they touch the result.
    """
    m = np.asarray(mask) >= 0.5
    if reach <= 0 or not m.any():
        none = np.zeros(m.shape, bool)
        return none, none
    zone = masks.nearer_zone(m, others, reach)
    colour, luma = change_maps(edit_display, plate_display)
    region = masks.open_close(colour > threshold, 2, 4) & zone
    seeds = region & ((colour > 2 * threshold) | masks.dilate_round(m, 2))
    kept = masks.reconstruct(region, seeds)
    if luma_threshold > 0:
        bright = (luma > luma_threshold) & zone
        kept |= masks.reconstruct(bright, masks.dilate_round(kept | m, 6))
    return kept & ~m, zone


def _edge_fade(shape: tuple[int, int], box: masks.Box, frame: tuple[int, int], width: int) -> np.ndarray:
    """1 inside the crop, falling to 0 at crop sides that are inside the frame, so a matte never ends
    in a hard line at the crop edge. Sides on the frame edge are left alone."""
    h, w = shape
    fw, fh = frame
    width = max(1, width)

    def _ramp(n: int, lo_open: bool, hi_open: bool) -> np.ndarray:
        i = np.arange(n, dtype=np.float32)
        r = np.ones(n, np.float32)
        if lo_open:
            r = np.minimum(r, i / width)
        if hi_open:
            r = np.minimum(r, (n - 1 - i) / width)
        return np.clip(r, 0.0, 1.0)

    ry = _ramp(h, box.y0 > 0, box.y1 < fh)
    rx = _ramp(w, box.x0 > 0, box.x1 < fw)
    return ry[:, None] * rx[None, :]


def soft_matte(mask: np.ndarray, grow: int, softness: int) -> np.ndarray:
    """Matte that is solid over the object grown by `grow` and fades to 0 over about 2 x `softness` outside it.

    The edge is blurred around a line `softness` further out, so the fade starts at the grown edge
    (value ~1 there) instead of cutting from 1 to 0.5 at it. Growing is round, so a round object
    gets a round matte (a square kernel made a rounded rectangle, which read as a flat patch).
    """
    hard = masks.dilate_round(mask, grow).astype(np.float32)
    if softness <= 0:
        return hard
    return np.maximum(masks.feather(masks.dilate_round(mask, grow + softness), softness), hard)


def auto_reach(box: masks.Box) -> int:
    """Default `reach`: 15% of the crop's diagonal."""
    return int(round(0.15 * float(np.hypot(box.width, box.height))))


def model_crop(out_w: int, out_h: int, enc_w: int, enc_h: int, box_w: int, box_h: int) -> tuple[int, int, int, int] | None:
    """Where an edit result sits in the crop when the model changed the clip's aspect.

    FLUX Video Edit shrinks a clip that is too big and centre-crops it to its own size, so an aspect
    change means the result covers only the middle of the crop. Returns (x offset, y offset, width,
    height) of that part in crop pixels, or None when the aspects match (plain scaling is right)."""
    if min(out_w, out_h, enc_w, enc_h) <= 0 or abs((out_w / out_h) / (enc_w / enc_h) - 1) < 0.004:  # noqa: PLR2004
        return None
    s = max(out_w / enc_w, out_h / enc_h)
    cw = min(box_w, int(round(out_w / s * box_w / enc_w)))
    ch = min(box_h, int(round(out_h / s * box_h / enc_h)))
    return (box_w - cw) // 2, (box_h - ch) // 2, cw, ch


def make_element(  # noqa: PLR0913, PLR0915
    job: Job,
    name: str,
    edited_video: str,
    ffmpeg: str,
    ffprobe: str,
    *,
    grow: int = 16,
    softness: int = 40,
    colour_match: bool = True,
    min_change: float = 0.04,
    extend_to_changes: bool = True,
    reach: int = 0,
    change_threshold: float = 0.035,
    max_jump: float = 3.0,
    protect_earlier: bool = True,
) -> tuple[str, str]:
    """Write the object's cleanup element sequence. Returns (#### pattern, note).

    The element's alpha is its matte: the parts of the mask the edit changed (see changed_parts),
    plus, with `extend_to_changes`, what the edit also changed right next to the object that the
    mask missed (reflections, clips, rope ends; see change_extension) within `reach` pixels (0 =
    15% of the crop's diagonal), held for a frame either side so it doesn't flicker; then grown
    and softened, and faded out before the crop's edge.

    Frames where that matte suddenly covers far more than on the rest of the shot (the edit model
    regenerated the whole crop, so everything counts as changed) take the matte of the nearest good
    frame. With `protect_earlier`, the matte is kept off what the elements of the objects listed
    before this one took (their hard mattes, grown by `grow`): those elements sit under this one in
    the comp, and this edit still shows those objects, so it would paste them back.
    """
    crop, stack = _load_crop(job, name)
    box = masks.Box(*crop.box)
    out_w, out_h, n_edit = media.probe_size(ffprobe, edited_video)
    notes = []
    # What the edit model saw: the crop clip, with the same video compression as its result.
    sources: list[np.ndarray] = []
    if Path(crop.video).is_file():
        sources = list(media.read_frames(ffmpeg, crop.video, box.width, box.height))
    fit = model_crop(out_w, out_h, *crop.encode_size, box.width, box.height)
    if fit is None or not sources:
        edits = list(media.read_frames(ffmpeg, edited_video, box.width, box.height))
    else:
        # The model shrank and centre-cropped the clip: put its result back where it came from,
        # unstretched, and keep the crop clip in the strips it cut off (those count as unchanged).
        x_off, y_off, cw, ch = fit
        raw = list(media.read_frames(ffmpeg, edited_video, cw, ch))
        base = media.resample_indices(len(sources), len(raw)) if raw else []
        edits = []
        for k, frame in enumerate(raw):
            full = sources[base[k]].copy()
            full[y_off : y_off + ch, x_off : x_off + cw] = frame
            edits.append(full)
        lost = [f"{y_off}px top and bottom"] if y_off else []
        lost += [f"{x_off}px left and right"] if x_off else []
        notes.append(
            f"the edit model returned {out_w}x{out_h} for a {crop.encode_size[0]}x{crop.encode_size[1]} clip "
            f"(scaled and centre-cropped), so it was placed back without stretching; the outer "
            f"{' and '.join(lost)} of the crop were not edited"
        )
    if not edits:
        raise CleanupError(f"No frames could be read from the edited video for '{name}' ({edited_video}).")
    index = media.resample_indices(len(edits), len(job.frames))
    if len(edits) != len(job.frames):
        notes.append(f"edited video has {len(edits)} frames for {len(job.frames)} plate frames; matched by time")
    fwd, inv = view_processors(job)
    w, h = job.data_size
    sx, sy = w / job.proxy_size[0], h / job.proxy_size[1]
    n = len(job.frames)
    reach = int(reach) if reach and reach > 0 else auto_reach(box)
    if not extend_to_changes or len(sources) != n:
        sources = []

    # Pass 1: the matte for every frame (needs neighbours for the temporal hold).
    cores: list[np.ndarray] = []
    extensions: list[np.ndarray] = []
    zones: list[np.ndarray] = []
    left_out = 0
    for i, (_, path) in enumerate(job.frames):
        _, plate = read_plate(path)
        plate_display = djob.apply_rgb(fwd, masks.crop(plate, box).copy())
        edit_display = edits[index[i]]
        m, dropped, others = changed_parts(stack[i], box, sx, sy, edit_display, plate_display, min_change)
        left_out += dropped > 0
        cores.append(m)
        if extend_to_changes:
            ext, zone = change_extension(
                m, others, edit_display, sources[i] if sources else plate_display,
                reach=reach, threshold=change_threshold,
            )  # fmt: skip
        else:
            ext = zone = np.zeros(m.shape, bool)
        extensions.append(ext)
        zones.append(zone)
    added = []
    hards = []
    for i in range(n):
        ext = extensions[i]
        if extend_to_changes:
            near = [extensions[j] for j in (i - 1, i + 1) if 0 <= j < n]
            ext = (np.logical_or.reduce([ext, *near]) & zones[i]) & ~cores[i]
            added.append(int(ext.sum()))
        hards.append(cores[i] | ext)
    bad = outlier_frames([h_.sum() for h_ in hards], w * h, max_jump=max_jump)
    swap = nearest_good(n, bad)
    for i, j in swap.items():
        hards[i] = hards[j]
    if swap:
        notes.append(
            f"matte jumped on frame(s) {_frame_list(list(swap), job.frames[0][0])} (the edit changed most of the "
            "crop there); used the nearest good frame's matte"
        )
    _save_mattes(job, name, box, hards)
    earlier = _earlier_mattes(job, name) if protect_earlier else []

    # Pass 2: write the element.
    fade = _edge_fade((box.height, box.width), box, (w, h), max(8, softness))
    radius = max(48, 3 * (grow + softness))
    pattern = element_pattern(job, name)
    gains = []
    protected = 0
    for i, (number, path) in enumerate(job.frames):
        header, plate = read_plate(path)
        plate_box = masks.crop(plate, box)
        matte = soft_matte(hards[i], grow, softness) * fade
        if earlier:
            keep_off = np.logical_or.reduce([_overlap(box, b, m[i]) for b, m in earlier if i < len(m)])
            if keep_off.any():
                shield = np.clip(masks.feather(masks.dilate_round(keep_off, grow), max(1, softness // 4)), 0, 1)
                matte = matte * (1.0 - shield)
                protected += 1
        edit = djob.apply_rgb(inv, edits[index[i]].copy())
        if colour_match:
            g = _local_gain(plate_box, edit, matte < 0.01, radius)
            inside = matte > 0.5
            gains.append(g[inside].mean(axis=0) if inside.any() else np.ones(3, np.float32))
            edit = edit * g
        rgba = np.zeros((h, w, 4), np.float32)
        rgba[box.slices()] = masks.element_rgba(edit, matte)
        hdr = {k: v for k, v in header.items() if k in ("dataWindow", "displayWindow", "framesPerSecond", "timeCode")}
        hdr |= {"type": OpenEXR.scanlineimage, "compression": combine.COMPRESSION[job.compression]}
        hdr["prepbuddy/cleanupElement"] = name
        hdr[combine.PREMULT_ATTR] = "0"
        dtype = np.float16 if job.pixel_type == "HALF" else np.float32
        out = Path(frame_path(pattern, number))
        out.parent.mkdir(parents=True, exist_ok=True)
        OpenEXR.File(hdr, {"RGBA": rgba.astype(dtype)}).write(str(out))
    if left_out:
        notes.append(f"left out mask parts the edit didn't change on {left_out} frame(s) (other objects)")
    if added:
        core = float(np.mean([c.sum() for c in cores])) or 1.0
        notes.append(
            f"matte extended to nearby changes on {sum(a > 0 for a in added)} frame(s), "
            f"+{100 * np.mean(added) / core:.0f}% of the mask on average (reach {reach} px)"
        )
    if protected:
        notes.append(f"kept off the earlier objects' mattes on {protected} frame(s)")
    if gains:
        g = np.mean(gains, axis=0)
        notes.append(f"colour matched to the plate locally (mean gain {g[0]:.2f} {g[1]:.2f} {g[2]:.2f})")
    note = "; ".join(notes)
    (job.object_dir(name) / "element.json").write_text(
        json.dumps({"pattern": pattern, "edited_video": str(edited_video), "frames": n_edit, "note": note})
    )
    return pattern, note


def _matte_path(job: Job, name: str) -> Path:
    return job.object_dir(name) / "matte.npz"


def _save_mattes(job: Job, name: str, box: masks.Box, hards: list[np.ndarray]) -> None:
    """The element's hard matte per frame (inside its crop box), for later objects to keep off."""
    stack = np.stack(hards).astype(bool)
    np.savez_compressed(
        _matte_path(job, name),
        mattes=np.packbits(stack, axis=-1),
        shape=np.array(stack.shape),
        box=np.array([box.x0, box.y0, box.x1, box.y1]),
    )


def _earlier_mattes(job: Job, name: str) -> list[tuple[masks.Box, np.ndarray]]:
    """(box, hard mattes) of the objects before `name` in the job that have an element.

    These are what those elements actually took (the parts their edit changed), not SAM's raw masks,
    which often hold other objects too (G-DINO finds both buoys for "left buoy").
    """
    out = []
    for o in job.objects:
        if o["name"] == name:
            break
        path = _matte_path(job, o["name"])
        if path.is_file():
            packed = np.load(path)
            shape = tuple(int(v) for v in packed["shape"])
            stack = np.unpackbits(packed["mattes"], axis=-1, count=shape[-1]).astype(bool).reshape(shape)
            out.append((masks.Box(*(int(v) for v in packed["box"])), stack))
    return out


def _overlap(box: masks.Box, other: masks.Box, matte: np.ndarray) -> np.ndarray:
    """`matte` (inside `other`) placed in `box`'s pixels."""
    out = np.zeros((box.height, box.width), bool)
    x0, y0 = max(box.x0, other.x0), max(box.y0, other.y0)
    x1, y1 = min(box.x1, other.x1), min(box.y1, other.y1)
    if x1 > x0 and y1 > y0:
        out[y0 - box.y0 : y1 - box.y0, x0 - box.x0 : x1 - box.x0] = matte[
            y0 - other.y0 : y1 - other.y0, x0 - other.x0 : x1 - other.x0
        ]
    return out


def element_ready(job: Job, name: str) -> bool:
    return (job.object_dir(name) / "element.json").is_file()


# --- merge -------------------------------------------------------------------------------------


@dataclass
class MergeResult:
    output_pattern: str
    nuke_script: str
    used: list[str]
    missing: list[str]
    dropped: list[str]


def merge(job: Job, *, drop: list[str] | None = None) -> MergeResult:
    names = [o["name"] for o in job.objects]
    drop = [d for d in (drop or []) if d]
    unknown = [d for d in drop if d not in names]
    if unknown:
        raise CleanupError(f"Can't drop {', '.join(unknown)}: not in this job. Objects: {', '.join(names)}.")
    missing = [n for n in names if not element_ready(job, n)]
    used = [n for n in names if n not in drop and n not in missing]
    if not used:
        raise CleanupError(
            "No cleanup elements to merge. "
            + (f"These objects have no element yet: {', '.join(missing)}." if missing else "Every object was dropped.")
        )
    first_frame = job.frames[0][0]
    for number, path in job.frames:
        header, plate = read_plate(path)
        elements: dict[str, np.ndarray] = {}
        for n in used:
            e = OpenEXR.File(frame_path(element_pattern(job, n), number), separate_channels=True)
            ch = e.channels()
            rgba = np.stack([np.asarray(ch[c].pixels, np.float32) for c in ("R", "G", "B", "A")], axis=-1)
            if str(e.header().get(combine.PREMULT_ATTR, "1")) != "0":  # element from an older run
                a = rgba[..., 3:4]
                rgba[..., :3] = np.where(a > 1e-6, rgba[..., :3] / np.maximum(a, 1e-6), 0.0)
            elements[n] = rgba
        hdr = dict(header)
        hdr["prepbuddy/cleanupObjects"] = "; ".join(o.describe() for o in job.cleanup_objects() if o.name in used)
        hdr["prepbuddy/source"] = str(path)
        combine.write_frame(
            Path(frame_path(job.output_pattern, number)),
            plate,
            elements,
            header=hdr,
            pixel_type=job.pixel_type,
            compression=job.compression,
        )
    fx0, fy0, fx1, fy1 = job.display_window
    objs = [o for o in job.cleanup_objects() if o.name in used]
    script = nk.cleanup_script(
        exr=job.output_pattern,
        first=first_frame,
        last=job.frames[-1][0],
        width=fx1 - fx0 + 1,
        height=fy1 - fy0 + 1,
        objects=objs,
        shot=job.shot,
        redistort_stmap=job.redistort_stmap,
        notes=f"Not in the comp: {', '.join(missing + drop)}" if (missing or drop) else "",
    )
    Path(job.nuke_script).parent.mkdir(parents=True, exist_ok=True)
    Path(job.nuke_script).write_text(script)
    return MergeResult(job.output_pattern, job.nuke_script, used, missing, drop)
