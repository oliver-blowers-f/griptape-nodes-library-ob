"""NAFNet image denoiser: network, weights download and tiled inference.

The network is NAFNet from "Simple Baselines for Image Restoration" (Chen, Chu, Zhang, Sun, 2022),
https://github.com/megvii-research/NAFNet, MIT licence, Copyright (c) 2022 megvii-model.
It is re-implemented here for inference only (no basicsr dependency); parameter names match the
official checkpoints so they load with strict=True.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

logger = logging.getLogger("ob_tooling")


@dataclass(frozen=True)
class ModelSpec:
    name: str
    filename: str
    url: str
    sha256: str
    size_bytes: int
    width: int
    enc_blk_nums: tuple[int, ...]
    middle_blk_num: int
    dec_blk_nums: tuple[int, ...]


# Official SIDD (real camera noise) checkpoint, hosted by NAFNet co-author Xiaojie Chu, pinned to a commit.
SIDD_WIDTH64 = ModelSpec(
    name="NAFNet SIDD width64",
    filename="NAFNet-SIDD-width64.pth",
    url=(
        "https://huggingface.co/spaces/chuxiaojie/NAFNet/resolve/"
        "5964ed4955416df99210106b708e4a2df9e9eca0/NAFNet-SIDD-width64.pth?download=true"
    ),
    sha256="cd685efaae01f7c4e9951f2deab05780079c8eb1e49ed664b72f6db04dabb445",
    size_bytes=464_154_961,
    width=64,
    enc_blk_nums=(2, 2, 4, 8),
    middle_blk_num=12,
    dec_blk_nums=(2, 2, 2, 2),
)
MODELS = {SIDD_WIDTH64.name: SIDD_WIDTH64}
DEFAULT_MODEL = SIDD_WIDTH64.name

DEVICE_AUTO = "auto"
DEVICE_CHOICES = [DEVICE_AUTO, "mps", "cuda", "cpu"]


class ModelError(RuntimeError):
    """The model can't be downloaded, loaded or run."""


# --- Network ---------------------------------------------------------------------------------


class LayerNorm2d(nn.Module):
    def __init__(self, channels: int, eps: float = 1e-6) -> None:
        super().__init__()
        self.weight = nn.Parameter(torch.ones(channels))
        self.bias = nn.Parameter(torch.zeros(channels))
        self.eps = eps

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        mu = x.mean(1, keepdim=True)
        var = (x - mu).pow(2).mean(1, keepdim=True)
        y = (x - mu) / (var + self.eps).sqrt()
        return self.weight.view(1, -1, 1, 1) * y + self.bias.view(1, -1, 1, 1)


class SimpleGate(nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x1, x2 = x.chunk(2, dim=1)
        return x1 * x2


class NAFBlock(nn.Module):
    def __init__(self, c: int, dw_expand: int = 2, ffn_expand: int = 2) -> None:
        super().__init__()
        dw = c * dw_expand
        self.conv1 = nn.Conv2d(c, dw, 1)
        self.conv2 = nn.Conv2d(dw, dw, 3, padding=1, groups=dw)
        self.conv3 = nn.Conv2d(dw // 2, c, 1)
        self.sca = nn.Sequential(nn.AdaptiveAvgPool2d(1), nn.Conv2d(dw // 2, dw // 2, 1))
        self.sg = SimpleGate()
        ffn = ffn_expand * c
        self.conv4 = nn.Conv2d(c, ffn, 1)
        self.conv5 = nn.Conv2d(ffn // 2, c, 1)
        self.norm1 = LayerNorm2d(c)
        self.norm2 = LayerNorm2d(c)
        self.beta = nn.Parameter(torch.zeros((1, c, 1, 1)))
        self.gamma = nn.Parameter(torch.zeros((1, c, 1, 1)))

    def forward(self, inp: torch.Tensor) -> torch.Tensor:
        x = self.conv2(self.conv1(self.norm1(inp)))
        x = self.sg(x)
        x = self.conv3(x * self.sca(x))
        y = inp + x * self.beta
        x = self.conv5(self.sg(self.conv4(self.norm2(y))))
        return y + x * self.gamma


class NAFNet(nn.Module):
    def __init__(
        self,
        img_channel: int = 3,
        width: int = 16,
        middle_blk_num: int = 1,
        enc_blk_nums: tuple[int, ...] = (),
        dec_blk_nums: tuple[int, ...] = (),
    ) -> None:
        super().__init__()
        self.intro = nn.Conv2d(img_channel, width, 3, padding=1)
        self.ending = nn.Conv2d(width, img_channel, 3, padding=1)
        self.encoders = nn.ModuleList()
        self.decoders = nn.ModuleList()
        self.ups = nn.ModuleList()
        self.downs = nn.ModuleList()
        chan = width
        for num in enc_blk_nums:
            self.encoders.append(nn.Sequential(*[NAFBlock(chan) for _ in range(num)]))
            self.downs.append(nn.Conv2d(chan, 2 * chan, 2, 2))
            chan *= 2
        self.middle_blks = nn.Sequential(*[NAFBlock(chan) for _ in range(middle_blk_num)])
        for num in dec_blk_nums:
            self.ups.append(nn.Sequential(nn.Conv2d(chan, chan * 2, 1, bias=False), nn.PixelShuffle(2)))
            chan //= 2
            self.decoders.append(nn.Sequential(*[NAFBlock(chan) for _ in range(num)]))
        self.padder_size = 2 ** len(self.encoders)

    def forward(self, inp: torch.Tensor) -> torch.Tensor:
        _, _, h, w = inp.shape
        pad_h = (self.padder_size - h % self.padder_size) % self.padder_size
        pad_w = (self.padder_size - w % self.padder_size) % self.padder_size
        x_in = F.pad(inp, (0, pad_w, 0, pad_h))
        x = self.intro(x_in)
        encs = []
        for encoder, down in zip(self.encoders, self.downs, strict=True):
            x = encoder(x)
            encs.append(x)
            x = down(x)
        x = self.middle_blks(x)
        for decoder, up, skip in zip(self.decoders, self.ups, encs[::-1], strict=True):
            x = decoder(up(x) + skip)
        x = self.ending(x) + x_in
        return x[:, :, :h, :w]


def build(spec: ModelSpec) -> NAFNet:
    return NAFNet(
        img_channel=3,
        width=spec.width,
        middle_blk_num=spec.middle_blk_num,
        enc_blk_nums=spec.enc_blk_nums,
        dec_blk_nums=spec.dec_blk_nums,
    )


# --- Weights ---------------------------------------------------------------------------------


def models_dir() -> Path:
    """Where downloaded weights are kept: $OB_TOOLING_MODELS, else ~/.cache/ob_tooling/models."""
    env = os.environ.get("OB_TOOLING_MODELS")
    return Path(env).expanduser() if env else Path.home() / ".cache" / "ob_tooling" / "models"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


_download_lock = threading.Lock()


def ensure_weights(spec: ModelSpec, override: str = "") -> Path:
    """Path to the checkpoint: `override` if given, else the cached download (fetched on first use)."""
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise ModelError(f"NAFNet weights file not found: {path}")
        return path
    target = models_dir() / spec.filename
    with _download_lock:
        if target.is_file():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        logger.info("Downloading %s (%.0f MB) to %s", spec.name, spec.size_bytes / 1e6, target)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".part")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            urllib.request.urlretrieve(spec.url, tmp)  # noqa: S310 - fixed https URL
            got = _sha256(tmp)
            if got != spec.sha256:
                raise ModelError(f"Downloaded {spec.filename} has checksum {got}, expected {spec.sha256}.")
            tmp.replace(target)
        except ModelError:
            raise
        except Exception as e:
            raise ModelError(
                f"Could not download the {spec.name} weights from {spec.url}: {e}. "
                f"Download it yourself and set weights_path, or put it at {target}."
            ) from e
        finally:
            tmp.unlink(missing_ok=True)
    return target


def pick_device(choice: str = DEVICE_AUTO) -> torch.device:
    if choice and choice != DEVICE_AUTO:
        if choice == "mps" and not torch.backends.mps.is_available():
            raise ModelError("device 'mps' was chosen but Apple Metal (MPS) isn't available.")
        if choice == "cuda" and not torch.cuda.is_available():
            raise ModelError("device 'cuda' was chosen but CUDA isn't available.")
        return torch.device(choice)
    if torch.cuda.is_available():
        return torch.device("cuda")
    if torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


_cache: dict[tuple[str, str], NAFNet] = {}
_cache_lock = threading.Lock()


def load(spec: ModelSpec, weights: Path, device: torch.device) -> NAFNet:
    """Load (and cache, per weights file and device) the network in eval mode."""
    key = (str(weights), str(device))
    with _cache_lock:
        model = _cache.get(key)
        if model is not None:
            return model
        try:
            state = torch.load(str(weights), map_location="cpu", weights_only=True)
        except Exception as e:
            raise ModelError(f"Could not read NAFNet weights '{weights}': {e}") from e
        if isinstance(state, dict) and "params" in state:
            state = state["params"]
        model = build(spec)
        try:
            model.load_state_dict(state, strict=True)
        except RuntimeError as e:
            raise ModelError(f"'{weights.name}' doesn't match the {spec.name} network: {e}") from e
        model.eval().to(device)
        _cache.clear()  # keep one model in memory
        _cache[key] = model
        return model


# --- Inference -------------------------------------------------------------------------------


def _ramp(n: int, overlap: int, at_start: bool, at_end: bool) -> np.ndarray:
    """1D blend weight for a tile: linear ramps over the overlap, except at the image border."""
    w = np.ones(n, dtype=np.float32)
    if overlap > 0:
        ramp = (np.arange(overlap, dtype=np.float32) + 0.5) / overlap
        if not at_start:
            w[:overlap] = ramp[: min(overlap, n)]
        if not at_end:
            w[-overlap:] = np.minimum(w[-overlap:], ramp[::-1][: min(overlap, n)])
    return w


def _starts(length: int, tile: int, step: int) -> list[int]:
    if length <= tile:
        return [0]
    starts = list(range(0, length - tile, step))
    starts.append(length - tile)
    return starts


@torch.inference_mode()
def run(model: NAFNet, image: np.ndarray, device: torch.device, *, tile: int = 512, overlap: int = 32) -> np.ndarray:
    """Denoise an (H, W, 3) float32 image in [0, 1]. Large images are processed in blended tiles."""
    h, w, _ = image.shape
    tile = max(64, int(tile))
    overlap = max(0, min(int(overlap), tile // 4))
    if h <= tile and w <= tile:
        tile_h, tile_w = h, w
    else:
        tile_h, tile_w = min(tile, h), min(tile, w)
    step_h, step_w = max(1, tile_h - overlap), max(1, tile_w - overlap)

    out = np.zeros_like(image, dtype=np.float32)
    weight = np.zeros((h, w, 1), dtype=np.float32)
    ys, xs = _starts(h, tile_h, step_h), _starts(w, tile_w, step_w)
    for y in ys:
        for x in xs:
            patch = image[y : y + tile_h, x : x + tile_w]
            t = torch.from_numpy(np.ascontiguousarray(patch.transpose(2, 0, 1)))[None].to(device)
            result = model(t)[0].float().cpu().numpy().transpose(1, 2, 0)
            wy = _ramp(tile_h, overlap, y == 0, y + tile_h >= h)
            wx = _ramp(tile_w, overlap, x == 0, x + tile_w >= w)
            wt = (wy[:, None] * wx[None, :])[..., None]
            out[y : y + tile_h, x : x + tile_w] += result * wt
            weight[y : y + tile_h, x : x + tile_w] += wt
    return out / np.maximum(weight, 1e-8)
