"""Recombine a NAFNet result with the source: frequency wrap, edge protection and strength.

All maths happens in the denoise working space (a log or display encoding, roughly 0-1), on
(H, W, 3) float32 arrays, using torch so it runs on the same device as the network.

    low   = blur(source, frequency_blur)            low frequencies always come from the source
    hi_dn = denoised - blur(denoised, frequency_blur)
    hi_src = source - low
    edges = smoothstep(threshold, threshold + softness, |sobel(luma(denoised))|)
    hi    = hi_dn + (hi_src - hi_dn) * edges * edge_detail
    out   = source + (low + hi - source) * strength

NAFNet's SIDD weights were trained on 0-1 camera images. A log space like ACEScct squeezes a plate
into roughly 0.07-0.55, which is outside what the network knows, and on some patches it blows up
into bursts of coloured pixels (thousands in linear after the log is undone). So the network sees
the working values rescaled so that [network_low, network_high] (the node sets these to the working
values of scene-linear 0 and 4) fills 0-1, and its output is kept within the local range of what it
was given (`guard`): denoising never needs to go beyond the values in a pixel's neighbourhood.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import torch
from torch.nn import functional as F

from ob_tools.core import nafnet

_LUMA = (0.2126, 0.7152, 0.0722)
_EDGE_PREBLUR = 1.0  # sigma, px: steadies the edge detector
_EDGE_MASK_BLUR = 1.5  # sigma, px: softens the mask so detail fades in


@dataclass(frozen=True)
class DenoiseSettings:
    frequency_blur: float = 6.0  # Gaussian sigma in px; 0 turns the frequency wrap off
    edge_detail: float = 0.5  # 0 = pure NAFNet on edges, 1 = keep all source detail on edges
    edge_threshold: float = 0.02  # gradient (per pixel, working-space units) where protection starts
    edge_softness: float = 0.04  # gradient range over which protection ramps to full
    strength: float = 1.0  # 0 = source, 1 = full result
    tile: int = 512
    tile_overlap: int = 32
    network_low: float = 0.0  # working value shown to NAFNet as 0
    network_high: float = 1.0  # working value shown to NAFNet as 1
    guard: bool = True  # keep NAFNet's output within the local range of its input
    guard_radius: int = 2  # px: neighbourhood for the guard (5x5)
    guard_margin: float = 0.02  # how far beyond that range it may go, in network (0-1) units


def _to_tensor(img: np.ndarray, device: torch.device) -> torch.Tensor:
    return torch.from_numpy(np.ascontiguousarray(img.transpose(2, 0, 1)))[None].to(device)


def _to_numpy(t: torch.Tensor) -> np.ndarray:
    return t[0].float().cpu().numpy().transpose(1, 2, 0)


def gaussian_blur(t: torch.Tensor, sigma: float) -> torch.Tensor:
    """Separable Gaussian blur of a (1, C, H, W) tensor with reflected edges."""
    if sigma <= 0:
        return t
    radius = max(1, math.ceil(3 * sigma))
    _, c, h, w = t.shape
    # Reflect padding needs pad < size; fall back to replicate on tiny images.
    mode = "reflect" if radius < min(h, w) else "replicate"
    x = torch.arange(-radius, radius + 1, dtype=t.dtype, device=t.device)
    k = torch.exp(-(x**2) / (2 * sigma * sigma))
    k = k / k.sum()
    kx = k.view(1, 1, 1, -1).repeat(c, 1, 1, 1)
    ky = k.view(1, 1, -1, 1).repeat(c, 1, 1, 1)
    t = F.conv2d(F.pad(t, (radius, radius, 0, 0), mode=mode), kx, groups=c)
    return F.conv2d(F.pad(t, (0, 0, radius, radius), mode=mode), ky, groups=c)


def edge_mask(t: torch.Tensor, threshold: float, softness: float) -> torch.Tensor:
    """0-1 mask of strong gradients in a (1, 3, H, W) image, (1, 1, H, W)."""
    w = torch.tensor(_LUMA, dtype=t.dtype, device=t.device).view(1, 3, 1, 1)
    luma = gaussian_blur((t * w).sum(1, keepdim=True), _EDGE_PREBLUR)
    sx = torch.tensor([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]], dtype=t.dtype, device=t.device) / 8
    gx = F.conv2d(F.pad(luma, (1, 1, 1, 1), mode="replicate"), sx.view(1, 1, 3, 3))
    gy = F.conv2d(F.pad(luma, (1, 1, 1, 1), mode="replicate"), sx.t().contiguous().view(1, 1, 3, 3))
    mag = torch.sqrt(gx * gx + gy * gy) * 2  # *2: a hard step reads as its full height
    lo, hi = threshold, threshold + max(softness, 1e-6)
    m = ((mag - lo) / (hi - lo)).clamp(0, 1)
    m = m * m * (3 - 2 * m)  # smoothstep
    m = F.max_pool2d(m, 3, stride=1, padding=1)  # widen by a pixel so the soften keeps edges at full
    return gaussian_blur(m, _EDGE_MASK_BLUR).clamp(0, 1)


def recombine(
    source: np.ndarray, denoised: np.ndarray, settings: DenoiseSettings, device: torch.device
) -> tuple[np.ndarray, np.ndarray]:
    """Blend NAFNet's output with the source. Returns (result, edge mask (H, W))."""
    with torch.inference_mode():
        x = _to_tensor(source.astype(np.float32, copy=False), device)
        d = _to_tensor(denoised.astype(np.float32, copy=False), device)
        s = float(settings.frequency_blur)
        if s > 0:
            low = gaussian_blur(x, s)
            hi_src = x - low
            hi_dn = d - gaussian_blur(d, s)
        else:
            low = torch.zeros_like(x)
            hi_src, hi_dn = x, d
        mask = edge_mask(d, settings.edge_threshold, settings.edge_softness)
        hi = hi_dn + (hi_src - hi_dn) * (mask * float(settings.edge_detail))
        out = x + (low + hi - x) * float(settings.strength)
        return _to_numpy(out), _to_numpy(mask)[..., 0]


def local_range_clamp(
    result: np.ndarray, reference: np.ndarray, radius: int, margin: float, device: torch.device
) -> tuple[np.ndarray, int]:
    """Clamp each channel of `result` to the min/max of `reference` within `radius` px, +-`margin`.
    Returns (clamped, number of pixels that were out of range by more than 4 x margin)."""
    with torch.inference_mode():
        r = _to_tensor(result.astype(np.float32, copy=False), device)
        x = _to_tensor(reference.astype(np.float32, copy=False), device)
        k = 2 * radius + 1
        hi = F.max_pool2d(F.pad(x, (radius,) * 4, mode="replicate"), k, stride=1) + margin
        lo = -F.max_pool2d(F.pad(-x, (radius,) * 4, mode="replicate"), k, stride=1) - margin
        clamped = torch.minimum(torch.maximum(r, lo), hi)
        wild = int(((r - clamped).abs().amax(1) > 4 * margin).sum())
        return _to_numpy(clamped), wild


def denoise(
    model: nafnet.NAFNet, source: np.ndarray, settings: DenoiseSettings, device: torch.device
) -> tuple[np.ndarray, np.ndarray]:
    """Run NAFNet on an (H, W, 3) working-space image and recombine. Returns (result, edge mask).

    NAFNet sees the working values rescaled from [network_low, network_high] to 0-1 and clipped
    there; whatever was clipped (e.g. bright highlights) is added back afterwards, so it passes
    through un-denoised instead of being lost. With `guard`, the network's output is kept within
    the local range of its input (see local_range_clamp), which removes the bursts of coloured
    pixels it sometimes makes.
    """
    lo, hi = float(settings.network_low), float(settings.network_high)
    scale = hi - lo if hi - lo > 1e-6 else 1.0
    net_in = ((source - lo) / scale).astype(np.float32)
    clipped = np.clip(net_in, 0.0, 1.0).astype(np.float32)
    dn = nafnet.run(model, clipped, device, tile=settings.tile, overlap=settings.tile_overlap)
    if settings.guard:
        dn, _ = local_range_clamp(dn, clipped, settings.guard_radius, settings.guard_margin, device)
    dn = (dn + (net_in - clipped)) * scale + lo
    return recombine(source, dn.astype(np.float32), settings, device)
