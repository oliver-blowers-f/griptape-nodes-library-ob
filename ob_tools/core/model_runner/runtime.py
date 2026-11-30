"""Load a descriptor's model through its wrapper and run it on frames.

A wrapper is a module in ob_tools/models with a function

    def load(resolved: source.Resolved, device: torch.device, dtype: torch.dtype) -> Callable

returning `fn(image, **params) -> np.ndarray`, where `image` is (H, W, 3) float32 in the
descriptor's colourspace (clipped to io.clip) and the result is (H, W, 3) for image_to_image or
(H, W) / (H, W, 1) in 0-1 for image_to_matte. Params arrive under their descriptor names.
"""

from __future__ import annotations

import importlib
import os
import threading
from collections.abc import Callable
from typing import Any

# Run layers that Metal (MPS) doesn't support yet on the CPU instead of failing. Needs to be set
# before torch starts using MPS; harmless elsewhere.
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import numpy as np  # noqa: E402
import torch  # noqa: E402

from ob_tools.core import nafnet  # noqa: E402
from ob_tools.core.model_runner import source  # noqa: E402
from ob_tools.core.model_runner.descriptor import ENTRY_PREFIX, Descriptor  # noqa: E402


class RunError(RuntimeError):
    """The model couldn't be loaded or run."""


def pick_device(desc: Descriptor, choice: str) -> torch.device:
    try:
        device = nafnet.pick_device(choice or nafnet.DEVICE_AUTO)
    except nafnet.ModelError as e:
        raise RunError(str(e)) from e
    if device.type not in desc.devices:
        if choice and choice != nafnet.DEVICE_AUTO:
            raise RunError(f"{desc.name} doesn't support '{device.type}'. It runs on: {', '.join(desc.devices)}.")
        device = torch.device(desc.devices[-1] if "cpu" not in desc.devices else "cpu")
    return device


def import_entry(entry: str) -> Callable[..., Any]:
    if not entry.startswith(ENTRY_PREFIX):
        raise RunError(f"entry '{entry}' isn't a wrapper in this library")
    module_name, _, func = entry.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as e:
        raise RunError(
            f"The wrapper module {module_name} doesn't exist yet. This model needs wrapper code in "
            f"ob_tools/models/ before it can run."
        ) from e
    fn = getattr(module, func, None)
    if not callable(fn):
        raise RunError(f"{module_name} has no function '{func}'")
    return fn


_cache: dict[tuple, Callable[..., np.ndarray]] = {}
_cache_lock = threading.Lock()


def _key(desc: Descriptor, device: torch.device) -> tuple:
    pins = tuple(f.sha256 for f in desc.source.files) + (desc.source.revision,)
    return (desc.id, desc.entry, pins, str(device), desc.dtype)


def load_model(desc: Descriptor, device: torch.device) -> Callable[..., np.ndarray]:
    """Fetch sources and build the model, keeping the last one in memory."""
    key = _key(desc, device)
    with _cache_lock:
        fn = _cache.get(key)
        if fn is not None:
            return fn
    loader = import_entry(desc.entry)
    try:
        resolved = source.resolve(desc)
    except source.SourceError as e:
        raise RunError(str(e)) from e
    dtype = torch.float16 if desc.dtype == "float16" else torch.float32
    try:
        fn = loader(resolved, device, dtype)
    except RunError:
        raise
    except Exception as e:  # noqa: BLE001
        raise RunError(f"{desc.name} failed to load: {type(e).__name__}: {e}") from e
    with _cache_lock:
        _cache.clear()
        _cache[key] = fn
    free_memory(device)
    return fn


def free_memory(device: torch.device) -> None:
    if device.type == "mps":
        torch.mps.empty_cache()
    elif device.type == "cuda":
        torch.cuda.empty_cache()


# --- Tiling ------------------------------------------------------------------------------------


def tiled(fn: Callable[[np.ndarray], np.ndarray], image: np.ndarray, tile: int, overlap: int) -> np.ndarray:
    """Run `fn` over overlapping tiles of an (H, W, C) image and blend the results."""
    h, w = image.shape[:2]
    if tile <= 0 or (h <= tile and w <= tile):
        return _as_hwc(fn(image))
    tile = max(32, int(tile))
    overlap = max(0, min(int(overlap), tile // 4))
    th, tw = min(tile, h), min(tile, w)
    ys = nafnet._starts(h, th, max(1, th - overlap))  # noqa: SLF001 - shared tiling maths
    xs = nafnet._starts(w, tw, max(1, tw - overlap))  # noqa: SLF001
    out = None
    weight = np.zeros((h, w, 1), dtype=np.float32)
    for y in ys:
        for x in xs:
            result = _as_hwc(fn(np.ascontiguousarray(image[y : y + th, x : x + tw])))
            if out is None:
                out = np.zeros((h, w, result.shape[-1]), dtype=np.float32)
            wy = nafnet._ramp(th, overlap, y == 0, y + th >= h)  # noqa: SLF001
            wx = nafnet._ramp(tw, overlap, x == 0, x + tw >= w)  # noqa: SLF001
            wt = (wy[:, None] * wx[None, :])[..., None]
            out[y : y + th, x : x + tw] += result * wt
            weight[y : y + th, x : x + tw] += wt
    return out / np.maximum(weight, 1e-8)


def _as_hwc(a: Any) -> np.ndarray:
    if isinstance(a, torch.Tensor):
        a = a.detach().float().cpu().numpy()
    a = np.asarray(a, dtype=np.float32)
    if a.ndim == 2:  # noqa: PLR2004
        a = a[..., None]
    return a


# --- One frame ---------------------------------------------------------------------------------


def run_frame(desc: Descriptor, fn: Callable[..., np.ndarray], image: np.ndarray, params: dict[str, Any]) -> np.ndarray:
    """Run the model on an (H, W, 3) image already in the model's colourspace.

    image_to_image returns (H, W, 3) in the same space; values the clip removed are added back so
    highlights pass through untouched. image_to_matte returns (H, W) clamped to 0-1.
    """
    io = desc.io
    src = np.ascontiguousarray(image, dtype=np.float32)
    x = np.clip(src, io.clip[0], io.clip[1]) if io.clip else src

    with torch.inference_mode():
        out = tiled(lambda t: fn(t, **params), x, io.tile, io.tile_overlap)
    h, w = src.shape[:2]
    if out.shape[:2] != (h, w):
        raise RunError(f"{desc.name} returned {out.shape[1]}x{out.shape[0]}, expected {w}x{h}")
    if io.kind == "image_to_matte":
        return np.clip(out[..., 0], 0.0, 1.0)
    if out.shape[-1] != 3:  # noqa: PLR2004
        raise RunError(f"{desc.name} returned {out.shape[-1]} channels, expected 3")
    if io.clip:
        out = out + (src - x)
    return out
