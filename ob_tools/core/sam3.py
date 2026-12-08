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


_POSITION_WORDS = {"left", "right", "top", "bottom", "front", "back", "upper", "lower", "middle", "centre", "center"}


def simpler_prompts(prompt: str, most: int = 3) -> list[str]:
    """Shorter prompts to try when SAM 3 finds nothing for a descriptive one: the main phrase loses
    its first describing word each time ('dark red bloody handprint' -> 'red bloody handprint' ->
    'bloody handprint' -> 'handprint'); position words and '+' parts are kept."""
    main, *parts = [p.strip() for p in str(prompt or "").split("+")]
    words = text_prompt(main).split()
    out: list[str] = []
    while len(words) > 1 and len(out) < most:
        k = next((i for i, w in enumerate(words[:-1]) if w.lower() not in _POSITION_WORDS), None)
        if k is None:
            break
        words = words[:k] + words[k + 1 :]
        out.append(" + ".join([" ".join(words), *[p for p in parts if p]]))
    return out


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


def prompt_parts(prompt: str) -> list[str]:
    """'metal camera dolly track + wooden block' -> ['metal camera dolly track', 'wooden block']: the
    object's main prompt first, then parts of it that look different (SAM 3 finds simple single-thing
    nouns best: the track prompt missed the pale wooden blocks under the rails on PINE_0040)."""
    return [t for t in (text_prompt(x) for x in str(prompt or "").split("+")) if t]


def attached(main: np.ndarray, part: np.ndarray, near: int) -> tuple[np.ndarray, int]:
    """The blobs of `part` that touch `main` (grown by `near` px), frame by frame: a part of a
    structure is attached to it, so a match elsewhere (firewood for 'wooden block') is dropped.
    Returns (kept part masks, blobs dropped)."""
    from ob_tools.core.cleanup import masks as mk  # noqa: PLC0415

    out = np.zeros_like(part, dtype=bool)
    dropped = 0
    for i, frame in enumerate(part):
        if not frame.any():
            continue
        if not main[i].any():
            dropped += 1
            continue
        zone = mk.dilate(main[i], near) >= 0.5 if near > 0 else main[i]
        for blob in mk.components(frame):
            if (blob & zone).any():
                out[i] |= blob
            else:
                dropped += 1
    return out, dropped


def segment_parts(frames: np.ndarray, prompt: str, *, near: int = 12, **kwargs: object) -> Segmentation:
    """segment_video for a prompt that may list parts ('main + part + part'). With one prompt this
    is exactly segment_video. Each part is segmented on its own and only its blobs touching the main
    prompt's mask (within `near` px) are added to it, unless the part names a position ('steel rail
    right'): then it is one picked instance of the structure and is added wherever it is. An object whose main prompt finds nothing has
    no mask, whatever its parts find."""
    parts = prompt_parts(prompt)
    if len(parts) <= 1:
        return segment_video(frames, prompt, **kwargs)  # type: ignore[arg-type]
    main = segment_video(frames, parts[0], **kwargs)  # type: ignore[arg-type]
    if not main.object_ids:
        main.note = f"{main.note}; parts not searched" if main.note else "parts not searched"
        return main
    masks = main.masks.copy()
    notes = [main.note] if main.note else []
    for part in parts[1:]:
        seg = segment_video(frames, part, **kwargs)  # type: ignore[arg-type]
        if not seg.object_ids:
            notes.append(f"'{part}': found nothing")
            continue
        if position_word(part):  # a named instance ('steel rail right'): kept wherever it is, since
            kept, dropped = seg.masks.astype(bool), 0  # the position already picked it (PINE_0040's rails)
        else:
            kept, dropped = attached(main.masks, seg.masks, near)
        on = int(kept.reshape(len(kept), -1).any(axis=1).sum())
        text = f"'{part}': added on {on}/{len(kept)} frames"
        if dropped:
            text += f", left out {dropped} match(es) away from the '{parts[0]}'"
        notes.append(text)
        masks |= kept
    return Segmentation(
        masks=masks,
        instances=main.instances,
        scores=main.scores,
        object_ids=main.object_ids,
        note="; ".join(notes),
    )


SAM_INPUT_SIZE = 1008  # SAM 3 resizes every frame to 1008 x 1008 before it looks at it


def refine_box(
    masks: np.ndarray, *, pad: float = 0.25, min_side: int = 128, min_gain: float = 1.3
) -> tuple[int, int, int, int] | None:
    """(x0, y0, x1, y1) of the area to look at again for `refine`: the object's box over the whole
    shot, padded by `pad` of its size. None when that box isn't at least `min_gain` times smaller
    than the frame on its longer side (SAM 3 would see it at about the same resolution)."""
    n, h, w = masks.shape
    if not masks.any():
        return None
    ys = np.flatnonzero(masks.any(axis=(0, 2)))
    xs = np.flatnonzero(masks.any(axis=(0, 1)))
    bw, bh = xs[-1] + 1 - xs[0], ys[-1] + 1 - ys[0]
    cw = min(w, max(min_side, int(np.ceil(bw * (1 + 2 * pad)))))
    ch = min(h, max(min_side, int(np.ceil(bh * (1 + 2 * pad)))))
    if max(w, h) / max(cw, ch) < min_gain:
        return None
    cx, cy = (xs[0] + xs[-1] + 1) / 2, (ys[0] + ys[-1] + 1) / 2
    x0 = min(max(0, int(round(cx - cw / 2))), w - cw)
    y0 = min(max(0, int(round(cy - ch / 2))), h - ch)
    return x0, y0, x0 + cw, y0 + ch


def merge_refined(
    coarse: np.ndarray, fine: np.ndarray, box: tuple[int, int, int, int], *, near: int = 4, max_ratio: float = 2.0
) -> tuple[np.ndarray, int]:
    """Add the close-up pass to the full-frame masks. Per frame, the fine mask's blobs that touch the
    coarse mask (within `near` px) are added to it; nothing is taken away, since a close-up can miss
    parts the first pass had (it dropped the dark end cap of a buoy on PINE_0020). A frame is left
    as it was when the close-up's area is more than `max_ratio` times the coarse one (it found
    something else). Returns (masks, frames that gained pixels)."""
    x0, y0, x1, y1 = box
    out = coarse.copy()
    inner = coarse[:, y0:y1, x0:x1]
    kept, _ = attached(inner, fine, near)
    grown = 0
    for i in range(len(coarse)):
        a, b = int(inner[i].sum()), int(kept[i].sum())
        if a == 0 or b == 0 or b > max_ratio * a:
            continue
        added = kept[i] & ~inner[i]
        if added.any():
            out[i, y0:y1, x0:x1] |= added
            grown += 1
    return out, grown


def refine(frames: np.ndarray, seg: Segmentation, prompt: str, **kwargs: object) -> tuple[np.ndarray, str]:
    """Look again at the object close up: crop every frame to the object's box (see refine_box) and
    run SAM 3 on that, so the object fills more of SAM 3's 1008 px input, and add what it finds
    touching the first mask (thin parts it missed). It never takes mask away. Runs on the same proxy frames, so it costs a second SAM 3
    pass and nothing else. The position word is not used again: only blobs touching the first
    mask are kept, so the instance stays the same. Returns (masks, note)."""
    _, h, w, _ = frames.shape
    box = refine_box(seg.masks)
    if box is None:
        return (
            seg.masks,
            "refine skipped: the object fills most of the frame, so a close-up wouldn't see it any sharper",
        )
    x0, y0, x1, y1 = box
    crop = np.ascontiguousarray(frames[:, y0:y1, x0:x1])
    kwargs = {**kwargs, "by_position": False, "max_instances": 0}
    fine = segment_parts(crop, prompt, **kwargs)
    if not fine.object_ids:
        return seg.masks, "refine found nothing close up; kept the first mask"
    out, refined = merge_refined(seg.masks, fine.masks, box)
    gain = max(w, h) / max(x1 - x0, y1 - y0)
    return (
        out,
        f"refined close up on {refined}/{len(out)} frames ({x1 - x0}x{y1 - y0} crop, {gain:.1f}x sharper for SAM 3)",
    )


def smooth(masks: np.ndarray, radius: int = 1, *, max_loss: float = 0.3) -> tuple[np.ndarray, int]:
    """Steady the mask over time: each pixel takes the majority over the `radius` frames either side,
    so a hole or an extra bit that lasts a frame or so goes. A frame keeps its own mask where the vote
    would leave it more than `max_loss` smaller than the frames around it (the object moved further
    than half its size in a frame, so its neighbours don't overlap it).
    Returns (masks, frames changed)."""
    src = np.asarray(masks, dtype=bool)
    n = len(src)
    if radius <= 0 or n < 3:  # noqa: PLR2004
        return src.copy(), 0
    counts = np.concatenate([np.zeros((1, *src.shape[1:]), np.int32), np.cumsum(src, axis=0, dtype=np.int32)])
    out = src.copy()
    changed = 0
    for i in range(n):
        lo, hi = max(0, i - radius), min(n, i + radius + 1)
        votes = counts[hi] - counts[lo]
        voted = (votes * 2 > (hi - lo)) | ((votes * 2 == (hi - lo)) & src[i])  # a tie (at the ends) keeps it
        around = [int(src[k].sum()) for k in range(lo, hi) if k != i]
        typical = min(int(src[i].sum()), int(np.median(around)))
        if int(voted.sum()) < (1 - max_loss) * typical:
            continue
        if not np.array_equal(voted, src[i]):
            out[i] = voted
            changed += 1
    return out, changed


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
