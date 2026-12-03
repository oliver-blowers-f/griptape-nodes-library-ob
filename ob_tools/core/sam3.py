"""SAM 3 video segmentation on the Mac: Meta's SAM 3 through Hugging Face transformers.

Griptape's own SAM3 library needs CUDA. transformers ships SAM 3 (`Sam3VideoModel`) as plain
PyTorch, which runs on Apple Silicon (MPS). Given a video and a text prompt ("left orange buoy"),
SAM 3 finds every matching instance on every frame and tracks it: one concept-aware model instead
of Grounding DINO boxes on one frame + SAM 2 tracking.

`segment_video` returns the per-frame union mask of the instances it kept (score at or above the
threshold), plus per-frame stats. `write_mask_video` / `write_overlay_video` turn that into a
white-on-black MP4 (what Cleanup Crop reads) and a tinted preview to check in the node graph.

The model is gated on Hugging Face (facebook/sam3): accept its licence and set HF_TOKEN in
Griptape. Weights are loaded once per process and kept for the next object.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np

from ob_tools.core.cleanup import media

logger = logging.getLogger("griptape_nodes")

MODEL_ID = "facebook/sam3"
PRECISIONS = ("bf16", "fp16", "fp32")

_lock = threading.Lock()
_loaded: dict[tuple[str, str, str], tuple[object, object]] = {}


class Sam3Error(RuntimeError):
    """SAM 3 couldn't load or run."""


@dataclass
class Segmentation:
    masks: np.ndarray  # (frames, h, w) bool: union of the kept instances
    instances: list[int] = field(default_factory=list)  # instances kept per frame
    scores: list[float] = field(default_factory=list)  # best score per frame (0 = none)
    object_ids: list[int] = field(default_factory=list)  # every instance id kept anywhere
    note: str = ""  # e.g. which instance a position word picked

    @property
    def frames(self) -> int:
        return int(self.masks.shape[0])

    @property
    def empty_frames(self) -> list[int]:
        return [i for i, n in enumerate(self.instances) if n == 0]

    def summary(self) -> str:
        n = self.frames
        hit = n - len(self.empty_frames)
        area = 100.0 * float(self.masks.mean()) if n else 0.0
        best = max(self.scores) if self.scores else 0.0
        text = (
            f"{len(self.object_ids)} instance(s), on {hit}/{n} frames; best score {best:.2f}; "
            f"mask covers {area:.2f}% of the frame on average"
        )
        if 0 < len(self.empty_frames) < n:
            text += f"; no mask on {len(self.empty_frames)} frame(s)"
        if self.note:
            text += f"; {self.note}"
        return text


_POSITIONS = {
    "left": (0, min), "leftmost": (0, min), "right": (0, max), "rightmost": (0, max),
    "top": (1, min), "upper": (1, min), "bottom": (1, max), "lower": (1, max),
}  # fmt: skip


def position_word(prompt: str) -> str:
    """The position the prompt asks for ('left orange buoy' -> 'left'), or ''."""
    for word in re.findall(r"[a-z]+", str(prompt or "").lower()):
        if word in _POSITIONS:
            return word
    return ""


def pick_by_position(centres: dict[int, tuple[float, float]], word: str) -> int | None:
    """The instance whose mean centre (x, y) is furthest in the asked direction."""
    if not centres or word not in _POSITIONS:
        return None
    axis, choose = _POSITIONS[word]
    return choose(centres, key=lambda k: centres[k][axis])


def without_position(prompt: str) -> str:
    """The prompt with its position words removed ('right rope' -> 'rope'). SAM 3 scores the plain
    concept much higher (0.75 for 'rope' against 0.52 on 3 frames for 'right rope' on PINE_0020);
    the position then picks the instance."""
    kept = [w for w in str(prompt or "").split() if w.lower().strip(",.") not in _POSITIONS]
    return " ".join(kept) or str(prompt or "").strip()


def text_prompt(prompt: str) -> str:
    """SAM 3 takes a short noun phrase: drop Grounding DINO's trailing '.' and extra spaces."""
    return " ".join(str(prompt or "").split()).rstrip(" .")


def pick_device(device: str = "auto") -> str:
    import torch  # noqa: PLC0415

    if device and device != "auto":
        return device
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _dtype(precision: str, device: str):  # noqa: ANN202
    import torch  # noqa: PLC0415

    if device == "cpu":
        return torch.float32  # half precision on CPU is slow or unsupported
    return {"bf16": torch.bfloat16, "fp16": torch.float16, "fp32": torch.float32}.get(precision, torch.bfloat16)


def load(device: str = "auto", precision: str = "bf16", token: str | None = None) -> tuple[object, object, str]:
    """(model, processor, device), loaded once per device and precision and kept."""
    from transformers import Sam3VideoModel, Sam3VideoProcessor  # noqa: PLC0415

    dev = pick_device(device)
    key = (MODEL_ID, dev, precision)
    with _lock:
        if key not in _loaded:
            try:
                model, proc = _from_pretrained(Sam3VideoModel, Sam3VideoProcessor, token)
            except OSError as e:
                raise Sam3Error(
                    f"Couldn't load {MODEL_ID}: {e}. It is gated on Hugging Face: accept the licence at "
                    f"https://huggingface.co/{MODEL_ID} and set HF_TOKEN in Griptape (Settings -> API Keys & Secrets)."
                ) from e
            model = model.to(dev, dtype=_dtype(precision, dev)).eval()
            _loaded.clear()  # one SAM 3 in memory at a time
            _loaded[key] = (model, proc)
        model, proc = _loaded[key]
    return model, proc, dev


def _from_pretrained(model_cls, proc_cls, token: str | None):  # noqa: ANN001, ANN202
    """From the local Hugging Face cache when it's there (no network), else download."""
    try:
        return (
            model_cls.from_pretrained(MODEL_ID, local_files_only=True),
            proc_cls.from_pretrained(MODEL_ID, local_files_only=True),
        )
    except OSError:
        logger.info("SAM 3: %s is not in the local cache yet; downloading (about 3.4 GB)", MODEL_ID)
        return (
            model_cls.from_pretrained(MODEL_ID, token=token or None),
            proc_cls.from_pretrained(MODEL_ID, token=token or None),
        )


def is_cached() -> bool:
    """Whether the SAM 3 weights are already in the local Hugging Face cache."""
    try:
        from huggingface_hub import try_to_load_from_cache  # noqa: PLC0415

        return isinstance(try_to_load_from_cache(MODEL_ID, "model.safetensors"), str)
    except Exception:  # noqa: BLE001
        return False


def segment_video(  # noqa: PLR0913
    frames: np.ndarray,
    prompt: str,
    *,
    score_threshold: float = 0.5,
    fallback_threshold: float = 0.3,
    max_instances: int = 0,
    by_position: bool = True,
    device: str = "auto",
    precision: str = "bf16",
    token: str | None = None,
    progress=None,  # noqa: ANN001 - callable(done, total) or None
) -> Segmentation:
    """Segment `prompt` in `frames` ((n, h, w, 3) uint8 RGB). Keeps instances scoring at least
    `score_threshold`; with `max_instances` > 0, only the best-scoring ones (by their best score).

    With `by_position`, a prompt naming a position ('left orange buoy') is sent to SAM 3 without it
    ('orange buoy'), and only the instance furthest that way is kept when several match: SAM 3 finds
    every instance of a concept, and position words only lower its scores."""
    import torch  # noqa: PLC0415

    text = text_prompt(prompt)
    if not text:
        raise Sam3Error("No prompt: say what to segment, e.g. 'left orange buoy'.")
    if frames.ndim != 4 or frames.shape[-1] != 3 or len(frames) == 0:
        raise Sam3Error(f"Expected (frames, h, w, 3) RGB, got {frames.shape}.")
    model, proc, dev = load(device, precision, token)
    n, h, w, _ = frames.shape
    dtype = _dtype(precision, dev)
    session = proc.init_video_session(
        video=list(frames), inference_device=dev, processing_device="cpu", video_storage_device="cpu", dtype=dtype
    )
    word = position_word(text) if by_position else ""
    session = proc.add_text_prompt(session, without_position(text) if word else text)

    floor = min(score_threshold, fallback_threshold)
    per_frame: list[dict[int, tuple[float, np.ndarray]]] = [{} for _ in range(n)]
    best: dict[int, float] = {}
    with torch.inference_mode():
        for done, out in enumerate(
            model.propagate_in_video_iterator(inference_session=session, max_frame_num_to_track=n), 1
        ):
            post = proc.postprocess_outputs(session, out)
            ids = post["object_ids"].cpu().tolist()
            scores = post["scores"].float().cpu().tolist()
            masks = post["masks"].cpu().numpy().astype(bool)
            i = int(out.frame_idx)
            for oid, score, m in zip(ids, scores, masks, strict=False):
                if score >= floor:
                    per_frame[i][int(oid)] = (float(score), m)
                    best[int(oid)] = max(best.get(int(oid), 0.0), float(score))
            if progress:
                progress(done, n)

    note = ""
    used = score_threshold
    if not any(s >= score_threshold for s in best.values()) and fallback_threshold < score_threshold:
        if any(s >= fallback_threshold for s in best.values()):
            used = fallback_threshold
            note = f"nothing scored {score_threshold:.2f} or more, so kept instances scoring {fallback_threshold:.2f}+"
    best = {k: s for k, s in best.items() if s >= used}
    keep = sorted(best, key=lambda k: -best[k])
    if word and len(keep) > 1:
        centres = _mean_centres(per_frame, keep)
        chosen = pick_by_position(centres, word)
        if chosen is not None:
            picked = (
                f"{len(keep)} instances of '{without_position(text)}'; kept the {word.removesuffix('most')}most one"
            )
            note = f"{note}; {picked}" if note else picked
            keep = [chosen]
    if max_instances > 0:
        keep = keep[:max_instances]
    keep_set = set(keep)
    out_masks = np.zeros((n, h, w), dtype=bool)
    counts, frame_scores = [], []
    for i, objs in enumerate(per_frame):
        kept = {k: v for k, v in objs.items() if k in keep_set and v[0] >= used}
        for _, m in kept.values():
            if m.shape == (h, w):
                out_masks[i] |= m
        counts.append(len(kept))
        frame_scores.append(max((s for s, _ in kept.values()), default=0.0))
    return Segmentation(masks=out_masks, instances=counts, scores=frame_scores, object_ids=sorted(keep_set), note=note)


def _mean_centres(
    per_frame: list[dict[int, tuple[float, np.ndarray]]], ids: list[int]
) -> dict[int, tuple[float, float]]:
    """Mean mask centre (x, y) of each instance over the frames it appears on."""
    sums: dict[int, list[float]] = {}
    for objs in per_frame:
        for oid, (_, m) in objs.items():
            if oid in ids and m.any():
                ys, xs = np.nonzero(m)
                s = sums.setdefault(oid, [0.0, 0.0, 0.0])
                s[0] += float(xs.mean())
                s[1] += float(ys.mean())
                s[2] += 1
    return {k: (v[0] / v[2], v[1] / v[2]) for k, v in sums.items() if v[2]}


def despeckle(
    masks: np.ndarray, *, min_fraction: float = 0.1, keep_within: int = 12, persist: int = 2, edge: int = 8
) -> tuple[np.ndarray, int]:
    """Drop the stray specks SAM 3 sometimes adds away from the object, frame by frame. These come
    and go between frames, which is what makes the cleanup flicker.

    A blob is removed only if all of these hold:
    - it is smaller than `min_fraction` of the frame's largest blob (so real instances all stay)
    - it is more than `keep_within` px from every larger blob (a broken rope or rail stays whole)
    - no mask lies under it (grown by `keep_within`) in any of the `persist` frames before or after,
      so something real that SAM 3 tracks steadily stays, e.g. a sleeper coming in at the frame edge.
      A sliver lying within `edge` px of the frame border only counts as tracked if the mask near it
      reaches further into the frame within twice as many frames: SAM 3 latched onto a tree trunk at the left
      edge of PINE_0040 for 5 frames that way.

    Unlike an erode + dilate, nothing thin is eaten away: an open of 3 px removed 73-100% of the
    rope masks on PINE_0020. Returns (masks, specks removed)."""
    from ob_tools.core.cleanup import masks as mk  # noqa: PLC0415

    src = np.asarray(masks, dtype=bool)
    out = src.copy()
    n = len(src)
    band = np.zeros(src.shape[1:], bool)
    if edge > 0:
        band[:edge] = band[-edge:] = True
        band[:, :edge] = band[:, -edge:] = True
    removed = 0
    for i, frame in enumerate(src):
        if not frame.any():
            continue
        blobs = mk.components(frame)
        if len(blobs) < 2:  # noqa: PLR2004
            continue
        biggest = int(blobs[0].sum())
        main = [b for b in blobs if b.sum() >= min_fraction * biggest]
        small = [b for b in blobs if b.sum() < min_fraction * biggest]
        near = mk.dilate(np.logical_or.reduce(main), keep_within) >= 0.5 if keep_within > 0 else np.zeros_like(frame)
        others = [k for k in range(max(0, i - persist), min(n, i + persist + 1)) if k != i]
        for b in small:
            if (b & near).any():
                continue
            reach = mk.dilate(b, keep_within) >= 0.5 if keep_within > 0 else b
            window = others
            if edge > 0 and not (b & ~band).any():  # a sliver at the frame edge: look twice as far,
                reach = (mk.dilate(b, keep_within + edge) >= 0.5) & ~band  # since things entering
                window = [k for k in range(max(0, i - 2 * persist), min(n, i + 2 * persist + 1)) if k != i]
            if any((src[k] & reach).any() for k in window):  # or leaving are slivers for a few frames
                continue
            out[i] &= ~b
            removed += 1
    return out, removed


def write_mask_video(ffmpeg: str, path: str | Path, masks: np.ndarray, fps: Fraction | float) -> Path:
    """White-on-black MP4 of the masks (what Cleanup Crop reads; >= 50% grey counts as mask)."""
    n, h, w = masks.shape

    def _frames():  # noqa: ANN202
        for m in masks:
            g = np.where(m, 255, 0).astype(np.uint8)
            yield np.repeat(g[..., None], 3, axis=2)

    return media.write_mp4(ffmpeg, Path(path), _frames(), w, h, fps, crf=1)


def overlay(frame: np.ndarray, mask: np.ndarray, colour: tuple[int, int, int] = (255, 40, 40)) -> np.ndarray:
    """The frame with the mask tinted and its edge drawn, for checking by eye."""
    out = frame.astype(np.float32)
    tint = np.array(colour, np.float32)
    out[mask] = out[mask] * 0.45 + tint * 0.55
    edge = mask & ~_erode1(mask)
    out[edge] = tint
    return out.clip(0, 255).astype(np.uint8)


def _erode1(m: np.ndarray) -> np.ndarray:
    e = m.copy()
    e[1:] &= m[:-1]
    e[:-1] &= m[1:]
    e[:, 1:] &= m[:, :-1]
    e[:, :-1] &= m[:, 1:]
    return e


def write_overlay_video(
    ffmpeg: str, path: str | Path, frames: np.ndarray, masks: np.ndarray, fps: Fraction | float
) -> Path:
    n, h, w, _ = frames.shape
    return media.write_mp4(ffmpeg, Path(path), (overlay(f, m) for f, m in zip(frames, masks, strict=False)), w, h, fps)


def read_video(ffmpeg: str, ffprobe: str, path: str | Path) -> tuple[np.ndarray, Fraction]:
    """All frames of an MP4 as (n, h, w, 3) uint8 RGB, and its frame rate."""
    w, h, _ = media.probe_size(ffprobe, path)
    frames = [media.to_uint8(f) for f in media.read_frames(ffmpeg, path, w, h)]
    if not frames:
        raise Sam3Error(f"No frames in {Path(path).name}.")
    return np.stack(frames), probe_fps(ffprobe, path)


def probe_fps(ffprobe: str, path: str | Path) -> Fraction:
    import subprocess  # noqa: PLC0415

    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=False,
    ).stdout.strip()  # fmt: skip
    try:
        rate = Fraction(out)
    except (ValueError, ZeroDivisionError):
        return Fraction(24)
    return rate if rate > 0 else Fraction(24)
