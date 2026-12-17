"""Lens distortion: estimate it from plate frames with AnyCalib, then undistort, write STMaps and a Nuke script.

AnyCalib ("AnyCalib: On-Manifold Learning for Model-Agnostic Single-View Camera Calibration",
Tirado-Garin and Civera, ICCV 2025, https://github.com/javrtg/AnyCalib, Apache-2.0 code and weights)
predicts a per-pixel ray field from one image and fits a camera model to it. We use its radial
(Brown-Conrady, radial terms only) models, so the result is OpenCV compatible.

Conventions (matching AnyCalib and Nuke):
- Pixel coordinates have their origin at the top-left *corner* of the top-left pixel, so pixel
  (i, j) has its centre at (i + 0.5, j + 0.5). OpenCV's centre-origin coordinates are 0.5 less.
- Distortion maps undistorted normalised coords to distorted ones: x_d = x_u * (1 + k1 r^2 + k2 r^4 + k3 r^6),
  with r^2 = x_u^2 + y_u^2 and x = (px - cx) / fx. Pixel coords = f * x + c.
- The undistorted image keeps the plate's focal length and principal point, so it lines up with
  the plate's format (display window). Anything that moves outside the format goes into overscan
  (the EXR data window), which Nuke reads as the bounding box.
- STMaps follow Nuke: s, t in 0-1 across the *source* format, t = 0 at the bottom.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from ob_tools.core import nafnet

logger = logging.getLogger("ob_tooling")

# --- Weights ---------------------------------------------------------------------------------

_RELEASE = "https://github.com/javrtg/AnyCalib/releases/download/v1.0.0"


@dataclass(frozen=True)
class WeightsSpec:
    """The fields nafnet.ensure_weights needs."""

    name: str
    filename: str
    url: str
    sha256: str
    size_bytes: int


MODELS = {
    "anycalib_gen": WeightsSpec(
        name="AnyCalib general",
        filename="anycalib_gen.pt",
        url=f"{_RELEASE}/anycalib_gen.pt",
        sha256="65d375de971456d0bcc2c8dcdeb711e4f2ac892366b8ae7dd4351868a9d4d940",
        size_bytes=1_281_193_843,
    ),
    "anycalib_dist": WeightsSpec(
        name="AnyCalib distorted",
        filename="anycalib_dist.pt",
        url=f"{_RELEASE}/anycalib_dist.pt",
        sha256="89090e4b43e78b3ba16fefdb305f500047b870fb93da4d498ffa935ee27e8ee5",
        size_bytes=1_281_194_246,
    ),
}
DEFAULT_MODEL = "anycalib_dist"
MODEL_CHOICES = list(MODELS)

# Radial (Brown-Conrady, no tangential) models. "simple_" = one focal length (square pixels).
CAMERA_MODELS = ["simple_radial:1", "simple_radial:2", "simple_radial:3", "radial:2", "radial:3"]
DEFAULT_CAMERA_MODEL = "simple_radial:1"


class LensError(RuntimeError):
    """Lens estimation or undistortion failed."""


def ensure_weights(model_id: str, override: str = "") -> Path:
    if model_id not in MODELS:
        raise LensError(f"Unknown AnyCalib model '{model_id}'. Choose one of: {', '.join(MODELS)}.")
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise LensError(f"AnyCalib weights file not found: {path}")
        return path
    try:
        return nafnet.ensure_weights(MODELS[model_id])  # type: ignore[arg-type] - same fields
    except nafnet.ModelError as e:
        raise LensError(str(e)) from e


_cache: dict[tuple[str, str], torch.nn.Module] = {}
_cache_lock = threading.Lock()


def load_model(weights: Path, device: torch.device) -> torch.nn.Module:
    """Build AnyCalib and load `weights` (cached per file and device; one model kept in memory)."""
    from ob_tools.vendor.anycalib import AnyCalib

    key = (str(weights), str(device))
    with _cache_lock:
        if key in _cache:
            return _cache[key]
        model = AnyCalib(model_id=None)
        try:
            state = torch.load(str(weights), map_location="cpu", weights_only=True)
            model.load_state_dict(state, strict=True)
        except Exception as e:
            raise LensError(f"Could not load AnyCalib weights '{weights}': {e}") from e
        model.eval().to(device)
        _cache.clear()
        _cache[key] = model
        return model


# --- Lens ------------------------------------------------------------------------------------


@dataclass
class Lens:
    """A radial lens for a plate of `width` x `height` pixels (corner-origin pixel coordinates)."""

    width: int
    height: int
    fx: float
    fy: float
    cx: float
    cy: float
    k: list[float] = field(default_factory=list)  # k1, k2, k3 ...
    camera_model: str = DEFAULT_CAMERA_MODEL
    source: str = ""
    per_frame: list[dict] = field(default_factory=list)

    def k_padded(self, n: int = 3) -> list[float]:
        return (list(self.k) + [0.0] * n)[:n] if len(self.k) <= n else list(self.k)

    def distortion_factor(self, r2: np.ndarray) -> np.ndarray:
        out = np.ones_like(r2)
        power = np.ones_like(r2)
        for kn in self.k:
            power = power * r2
            out = out + kn * power
        return out

    # --- point mapping (pixel coords, corner origin) ---

    def distort_px(self, ux: np.ndarray, uy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Undistorted pixel coords -> where that point is in the (distorted) plate."""
        x = (ux - self.cx) / self.fx
        y = (uy - self.cy) / self.fy
        d = self.distortion_factor(x * x + y * y)
        return x * d * self.fx + self.cx, y * d * self.fy + self.cy

    def undistort_px(
        self, dx: np.ndarray, dy: np.ndarray, iters: int = 30
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Plate (distorted) pixel coords -> undistorted pixel coords, plus a 'converged' mask."""
        xd = (dx - self.cx) / self.fx
        yd = (dy - self.cy) / self.fy
        rd = np.sqrt(xd * xd + yd * yd)
        ru = rd.copy()
        for _ in range(iters):  # Newton on f(ru) = ru * D(ru^2) - rd
            r2 = ru * ru
            d = self.distortion_factor(r2)
            grad = np.ones_like(r2)
            power = np.ones_like(r2)
            for n, kn in enumerate(self.k, start=1):
                power = power * r2
                grad = grad + (2 * n + 1) * kn * power
            step = (ru * d - rd) / np.where(np.abs(grad) < 1e-8, 1e-8, grad)
            ru = ru - step
        r2 = ru * ru
        ok = (np.abs(ru * self.distortion_factor(r2) - rd) < 1e-6) & (ru >= 0)
        # also require the mapping to be monotonic there, else it folds over
        grad = np.ones_like(r2)
        power = np.ones_like(r2)
        for n, kn in enumerate(self.k, start=1):
            power = power * r2
            grad = grad + (2 * n + 1) * kn * power
        ok &= grad > 0
        scale = np.where(rd > 1e-12, ru / np.where(rd > 1e-12, rd, 1.0), 1.0)
        return xd * scale * self.fx + self.cx, yd * scale * self.fy + self.cy, ok

    # --- export ---

    def opencv(self) -> dict:
        """OpenCV camera matrix and distCoeffs (k1, k2, p1, p2, k3[, k4]) in OpenCV's centre-origin pixels."""
        k = self.k_padded(3)
        dist = [k[0], k[1], 0.0, 0.0, k[2], *k[3:]]
        return {
            "camera_matrix": [[self.fx, 0.0, self.cx - 0.5], [0.0, self.fy, self.cy - 0.5], [0.0, 0.0, 1.0]],
            "dist_coeffs": dist,
            "image_size": [self.width, self.height],
        }

    def to_json(self) -> dict:
        data = asdict(self)
        data["opencv"] = self.opencv()
        data["conventions"] = (
            "Pixel origin at the top-left corner of the top-left pixel. x_d = x_u*(1 + k1 r^2 + k2 r^4 + k3 r^6), "
            "x = (px - cx)/fx. The 'opencv' block uses OpenCV's pixel-centre origin (cx - 0.5)."
        )
        return data

    @classmethod
    def from_json(cls, data: dict) -> Lens:
        keys = {"width", "height", "fx", "fy", "cx", "cy", "k", "camera_model", "source", "per_frame"}
        return cls(**{k: v for k, v in data.items() if k in keys})

    def describe(self) -> str:
        ks = ", ".join(f"k{i + 1}={v:+.5f}" for i, v in enumerate(self.k))
        hfov = 2 * np.degrees(np.arctan(self.width / (2 * self.fx)))
        return (
            f"{self.camera_model}: f={self.fx:.1f}px (hfov {hfov:.1f} deg), centre=({self.cx:.1f}, {self.cy:.1f}), {ks}"
        )


def write_lens_json(lens: Lens, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lens.to_json(), indent=2))
    return path


def read_lens_json(path: Path) -> Lens:
    try:
        return Lens.from_json(json.loads(Path(path).read_text()))
    except Exception as e:
        raise LensError(f"Could not read lens file '{path}': {e}") from e


# --- Estimation ------------------------------------------------------------------------------


def _to_tensor(display_rgb: np.ndarray, device: torch.device) -> torch.Tensor:
    img = np.clip(np.nan_to_num(display_rgb[..., :3].astype(np.float32)), 0.0, 1.0)
    return torch.from_numpy(np.ascontiguousarray(img)).permute(2, 0, 1).to(device)


def estimate_frame(
    model: torch.nn.Module,
    display_rgb: np.ndarray,
    device: torch.device,
    camera_model: str = DEFAULT_CAMERA_MODEL,
    centred: bool = True,
) -> np.ndarray:
    """Intrinsics (f.., cx, cy, k..) for one display-referred (0-1) RGB frame, in full-res pixels.

    `centred` fixes the principal point at the frame centre, which is steadier for most film and
    digital cinema lenses than letting AnyCalib fit it.
    """
    from ob_tools.vendor.anycalib.cameras import CameraFactory

    if camera_model not in CAMERA_MODELS:
        raise LensError(f"Unsupported camera model '{camera_model}'. Choose one of: {', '.join(CAMERA_MODELS)}.")
    im = _to_tensor(display_rgb, device).unsqueeze(0)
    ho, wo = im.shape[-2:]
    with torch.inference_mode():
        target_ar = max(model.AR_RANGE[0], min(ho / wo, model.AR_RANGE[1]))
        target_size = model.compute_target_size(model.RESOLUTION, target_ar)
        small, scale_xy, shift_xy = model.set_im_size(im, target_size)
        data: dict = {"image": small, "cam_id": [camera_model]}
        if centred:
            centre = torch.tensor([wo / 2.0, ho / 2.0], device=small.device, dtype=small.dtype)
            data["cxcy"] = [centre * scale_xy + shift_xy]
        pred = model.forward(data)
        cam = CameraFactory.create_from_id(camera_model)
        intrinsics = cam.reverse_scale_and_shift(pred["intrinsics"][0], scale_xy, shift_xy)
    return intrinsics.detach().float().cpu().numpy()


def lens_from_intrinsics(
    samples: list[np.ndarray], width: int, height: int, camera_model: str, source: str = "", frames: list | None = None
) -> Lens:
    """Combine per-frame intrinsics into one lens (median of each parameter)."""
    if not samples:
        raise LensError("No frames were analysed.")
    arr = np.stack(samples).astype(np.float64)
    med = np.median(arr, axis=0)
    simple = camera_model.startswith("simple_")
    if simple:
        fx = fy = float(med[0])
        cx, cy = float(med[1]), float(med[2])
        k = [float(v) for v in med[3:]]
    else:
        fx, fy, cx, cy = (float(v) for v in med[:4])
        k = [float(v) for v in med[4:]]
    per_frame = [
        {"frame": (frames[i] if frames and i < len(frames) else i), "intrinsics": [float(v) for v in s]}
        for i, s in enumerate(samples)
    ]
    return Lens(width, height, fx, fy, cx, cy, k, camera_model, source, per_frame)


def sample_indices(count: int, samples: int) -> list[int]:
    """`samples` indices spread evenly over `count` frames (first and last included)."""
    if count <= 0:
        return []
    samples = max(1, min(samples, count))
    if samples == 1:
        return [count // 2]
    return sorted({round(i * (count - 1) / (samples - 1)) for i in range(samples)})


# --- Maps ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    """Inclusive pixel bounds, like an EXR data window."""

    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return self.x1 - self.x0 + 1

    @property
    def height(self) -> int:
        return self.y1 - self.y0 + 1

    def exr(self) -> tuple[np.ndarray, np.ndarray]:
        return (np.array([self.x0, self.y0], dtype=np.int32), np.array([self.x1, self.y1], dtype=np.int32))


def undistorted_window(lens: Lens, overscan: bool = True, margin: int = 2, max_overscan: float = 0.5) -> Window:
    """Data window of the undistorted plate: the format, grown to hold the whole undistorted plate if `overscan`."""
    fmt = Window(0, 0, lens.width - 1, lens.height - 1)
    if not overscan:
        return fmt
    n = 256
    xs = np.linspace(0.0, lens.width, n)
    ys = np.linspace(0.0, lens.height, n)
    bx = np.concatenate([xs, xs, np.zeros(n), np.full(n, float(lens.width))])
    by = np.concatenate([np.zeros(n), np.full(n, float(lens.height)), ys, ys])
    ux, uy, ok = lens.undistort_px(bx, by)
    if not ok.all():
        logger.warning(
            "Lens undistort did not converge at the plate edge; overscan clipped to %d%%.", max_overscan * 100
        )
    ux, uy = ux[ok], uy[ok]
    limit_x, limit_y = lens.width * max_overscan, lens.height * max_overscan
    x0 = int(np.floor(max(min(0.0, ux.min() if ux.size else 0.0), -limit_x))) - (
        margin if ux.size and ux.min() < 0 else 0
    )
    y0 = int(np.floor(max(min(0.0, uy.min() if uy.size else 0.0), -limit_y))) - (
        margin if uy.size and uy.min() < 0 else 0
    )
    x1 = int(np.ceil(min(max(lens.width, ux.max() if ux.size else 0.0), lens.width + limit_x))) - 1
    y1 = int(np.ceil(min(max(lens.height, uy.max() if uy.size else 0.0), lens.height + limit_y))) - 1
    if ux.size and ux.max() > lens.width:
        x1 += margin
    if uy.size and uy.max() > lens.height:
        y1 += margin
    return Window(x0, y0, x1, y1)


def undistort_map(lens: Lens, window: Window) -> tuple[np.ndarray, np.ndarray]:
    """For each pixel centre of the undistorted `window`, the plate pixel coords (corner origin) to sample."""
    ux = np.arange(window.x0, window.x1 + 1, dtype=np.float64) + 0.5
    uy = np.arange(window.y0, window.y1 + 1, dtype=np.float64) + 0.5
    gx, gy = np.meshgrid(ux, uy)
    return lens.distort_px(gx, gy)


def redistort_map(lens: Lens) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """For each plate pixel centre, the undistorted pixel coords (corner origin) to sample, plus validity."""
    gx, gy = np.meshgrid(np.arange(lens.width) + 0.5, np.arange(lens.height) + 0.5)
    return lens.undistort_px(gx, gy)


def to_stmap(px: np.ndarray, py: np.ndarray, src_width: int, src_height: int) -> np.ndarray:
    """Pixel coords (corner origin, y down) in a source of the given format -> Nuke ST (H, W, 3) float32."""
    st = np.zeros((*px.shape, 3), dtype=np.float32)
    st[..., 0] = px / src_width
    st[..., 1] = 1.0 - py / src_height
    return st


def remap(channels: np.ndarray, map_x: np.ndarray, map_y: np.ndarray) -> np.ndarray:
    """Sample (H, W, C) float `channels` at corner-origin pixel coords (bicubic, black outside).

    Uses torch grid_sample so any channel count and float32 data work; done on the CPU in row
    bands to keep memory down.
    """
    src = torch.from_numpy(np.ascontiguousarray(channels.astype(np.float32))).permute(2, 0, 1).unsqueeze(0)
    h, w = channels.shape[:2]
    out = np.zeros((*map_x.shape, channels.shape[2]), dtype=np.float32)
    band = max(1, 2_000_000 // max(1, map_x.shape[1]))
    for y0 in range(0, map_x.shape[0], band):
        mx = torch.from_numpy(map_x[y0 : y0 + band].astype(np.float32))
        my = torch.from_numpy(map_y[y0 : y0 + band].astype(np.float32))
        # grid_sample with align_corners=False: -1/+1 are the outer pixel edges, i.e. corner-origin coords
        grid = torch.stack([mx / w * 2 - 1, my / h * 2 - 1], dim=-1).unsqueeze(0)
        res = F.grid_sample(src, grid, mode="bicubic", padding_mode="zeros", align_corners=False)
        out[y0 : y0 + band] = res[0].permute(1, 2, 0).numpy()
    return out


# --- Nuke script -----------------------------------------------------------------------------


def nuke_lens_distortion(lens: Lens, samples: int = 400) -> dict:
    """Fit Nuke LensDistortion 'Radial Standard' coefficients to `lens`.

    Nuke's NukeX Classic model (its two 'Denominator' knobs) maps distorted to undistorted:
    x_u = x_d / (1 + k0 r_d^2 + k1 r_d^4), with coords
    relative to the centre and normalised. The node keeps Nuke's defaults (NukeX Classic preset,
    normalisationType Maximum), assumed here to mean half the larger side = 1. The two models differ, so k0 and k1 are a least-squares fit; `max_error_px` says how close.
    """
    norm = max(lens.width, lens.height) / 2.0
    # sample radially from the centre to the furthest plate corner
    corner = np.hypot(max(lens.cx, lens.width - lens.cx), max(lens.cy, lens.height - lens.cy))
    rd_px = np.linspace(corner / samples, corner, samples)
    ux, uy, ok = lens.undistort_px(lens.cx + rd_px, np.full_like(rd_px, lens.cy))
    rd_px, ru_px = rd_px[ok], (ux - lens.cx)[ok]
    rd = rd_px / norm
    # rd / ru - 1 = k0 rd^2 + k1 rd^4
    a = np.stack([rd**2, rd**4], axis=1)
    b = rd_px / ru_px - 1.0
    (k0, k1), *_ = np.linalg.lstsq(a, b, rcond=None)
    fit_ru = rd_px / (1 + k0 * rd**2 + k1 * rd**4)
    return {
        "k0": float(k0),
        "k1": float(k1),
        "centre": ((lens.cx - lens.width / 2.0) / norm, -(lens.cy - lens.height / 2.0) / norm),
        "normalisation_px": norm,
        "max_error_px": float(np.abs(fit_ru - ru_px).max()) if ru_px.size else 0.0,
    }


def _lens_distortion(s, name: str, src: str, output: str, fit: dict, x: int, y: int, label: str) -> str:  # noqa: ANN001
    return s.node(
        "LensDistortion2", name, [src], x=x, y=y, label=label,
        distortionDenominator0=f"{fit['k0']:.8f}",
        distortionDenominator1=f"{fit['k1']:.8f}",
        centre=f"{{{fit['centre'][0]:.8f} {fit['centre'][1]:.8f}}}",
        output=output,
    )  # fmt: skip


def nuke_script(
    *,
    plate: str,
    first: int,
    last: int,
    undistort_stmap: str,
    redistort_stmap: str,
    undistorted: str,
    lens: Lens,
    width: int,
    height: int,
) -> str:
    """A .nk script with two undistort -> redistort chains on the plate: STMaps (left) and Nuke
    LensDistortion fitted to them (right), a difference of the two undistorts (should be black),
    the undistorted plate Griptape wrote, and a Write of the STMap undistort to the next version.
    Wiring by name through ob_tools.core.nukescript (STMap inputs: src, then stmap)."""
    from ob_tools.core import nukescript as nks  # noqa: PLC0415

    fit = nuke_lens_distortion(lens)
    s = nks.Script(first, last, width, height)
    cs = nks.exr_colorspace(plate)
    col = 180
    pl = nks.read(s, "Plate", plate, x=0, y=0, label="plate the lens was solved on")
    bus = nks.dot(s, "Dot_plate", pl, x=0, y=130)
    umap = nks.read(s, "UndistortSTMap", undistort_stmap, x=-2 * col, y=173, raw=True, label="undistort STMap")
    rmap = nks.read(s, "RedistortSTMap", redistort_stmap, x=-2 * col, y=313, raw=True, label="redistort STMap")
    und_st = s.node("STMap", "Undistort_STMap", [bus, umap], x=0, y=200, uv="rgb", label="undistort")
    red_st = s.node("STMap", "Redistort_STMap", [und_st, rmap], x=0, y=340, uv="rgb", label="back to the plate's lens")
    bus2 = nks.dot(s, "Dot_plate_ld", bus, x=2 * col, y=130)
    und_ld = _lens_distortion(s, "Undistort_LensDistortion", bus2, "Undistort", fit, 2 * col, 200, "undistort")
    red_ld = _lens_distortion(s, "Redistort_LensDistortion", und_ld, "Redistort", fit, 2 * col, 340, "redistort")
    check = s.node("Merge2", "Check_STMap_vs_LensDistortion", [und_ld, und_st], x=col, y=270, operation="difference",
                   label="should be black")  # fmt: skip
    griptape = nks.read(s, "UndistortedPlate", undistorted, x=-2 * col, y=593, label="what Griptape wrote")
    out = nks.dot(s, "UNDISTORTED_OUT", und_st, x=0, y=620, label="UNDISTORTED OUT")
    write_to = nks.next_version(undistorted)
    wr = nks.write(s, "Write_undistorted", out, write_to, x=0, y=680, colorspace=cs,
                   label="renders to " + Path(write_to).parent.name)  # fmt: skip
    viewer = s.node("Viewer", "Viewer1", [out, griptape], x=0, y=800, frame_range=f"{first}-{last}")
    note = (
        f"AnyCalib lens estimate\n{lens.describe()}\n\n"
        "Left: STMaps (exact for this lens model).\n"
        f"Right: LensDistortion, fitted to it (max fit error {fit['max_error_px']:.2f} px).\n"
        "The difference of the two undistorts should be close to black.\n"
        f"Write_undistorted renders to {nks.short_path(write_to)}"
    )
    s.sticky("LensInfo", note, x=3 * col + 60, y=0)
    s.backdrop("Lens: STMaps", [pl, bus, umap, rmap, und_st, red_st], nks.OLIVE)
    s.backdrop("Check: LensDistortion", [bus2, und_ld, red_ld, check], nks.BLUE)
    s.backdrop("Render", [griptape, out, wr, viewer], nks.RED)
    return s.text("Lens Undistort (AnyCalib)")
