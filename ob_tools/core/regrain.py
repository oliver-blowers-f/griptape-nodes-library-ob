"""Regrain a comp built on a degrained plate, with the plate's own grain (numpy, no Nuke).

The method is the one compositors use with Nuke's DasGrain, re-implemented here so it can run
headless with no button to press:

1. **Plate grain** = plate - degrained plate.
2. **Response curves** (`analyse`): how strong the grain is at each brightness, per channel: the
   mean |grain| of the pixels in each brightness bin of the degrained plate, over a few frames.
   Grain gets stronger with brightness, so each curve is made non-decreasing.
3. **Normalise**: grain / response(degrained), times a fixed target, so it has the same strength
   everywhere.
4. **Replace** where the comp changed the plate (`mask`): the plate grain there still carries what
   was removed, so it's swapped for *scattered* grain: Voronoi cells, each copied from a random
   spot in a clean sample box (`find_sample_box`: the flattest patch of the plate, away from the
   changes) at one sample frame. The cell pattern changes every frame.
5. **Adapt**: normalised grain * response(comp) / target, so it suits the comp's brightness.
6. **Add** it to the comp. Where the comp didn't change, this gives the plate back exactly; the
   untouched pixels are copied from the plate to make sure.

All images are float32 (H, W, 3), in the plate's linear colourspace.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

TARGET = 0.01  # normalised grain strength (mean |grain|)
LOG_FLOOR = 1e-4  # brightness bins are in log2 of the degrained value, floored here
MIN_BIN_PIXELS = 200
CELL_SIZE = 40  # Voronoi cell size in pixels


class RegrainError(ValueError):
    """Inputs the regrain can't work with: mismatched sizes, no usable grain, no clean sample area."""


@dataclass
class Response:
    """Grain strength (mean |grain|) against log2 brightness, per channel."""

    x: list[np.ndarray] = field(default_factory=list)  # log2 brightness, per channel
    y: list[np.ndarray] = field(default_factory=list)  # mean |grain|, per channel

    def __call__(self, image: np.ndarray) -> np.ndarray:
        """Grain strength at each pixel's brightness (H, W, 3); flat beyond the measured range."""
        out = np.empty(image.shape[:2] + (3,), np.float32)
        for c in range(3):
            v = np.log2(np.maximum(image[..., c], LOG_FLOOR))
            out[..., c] = np.interp(v, self.x[c], self.y[c])
        return out

    def describe(self) -> str:
        parts = []
        for c, name in enumerate("RGB"):
            lo, hi = 2.0 ** self.x[c][0], 2.0 ** self.x[c][-1]
            parts.append(f"{name} {self.y[c][0]:.4f}@{lo:.3g} .. {self.y[c][-1]:.4f}@{hi:.3g}")
        return "grain response " + "; ".join(parts)


def _check(*images: np.ndarray) -> None:
    shapes = {im.shape[:2] for im in images}
    if len(shapes) != 1:
        raise RegrainError(f"Plate, degrained plate and comp must be the same size (got {sorted(shapes)}).")


def analyse(
    plates: list[np.ndarray], degrained: list[np.ndarray], masks: list[np.ndarray] | None = None, bins: int = 20
) -> Response:
    """Response curves from a few frames of plate and degrained plate (pixels under `masks` are left out)."""
    if not plates or len(plates) != len(degrained):
        raise RegrainError("analyse needs matching lists of plate and degrained frames.")
    resp = Response()
    for c in range(3):
        values, grain = [], []
        for i, (p, d) in enumerate(zip(plates, degrained, strict=True)):
            _check(p, d)
            keep = np.isfinite(p[..., c]) & np.isfinite(d[..., c])
            if masks is not None:
                keep &= masks[i] < 0.01  # noqa: PLR2004
            values.append(np.log2(np.maximum(d[..., c][keep], LOG_FLOOR)))
            grain.append(np.abs(p[..., c][keep] - d[..., c][keep]))
        v, g = np.concatenate(values), np.concatenate(grain)
        if v.size < MIN_BIN_PIXELS * 4:
            raise RegrainError("Too few unmasked pixels to measure the grain.")
        lo, hi = np.percentile(v, [0.5, 99.5])
        if hi - lo < 1e-3:  # noqa: PLR2004
            hi = lo + 1.0
        edges = np.linspace(lo, hi, bins + 1)
        idx = np.clip(np.digitize(v, edges) - 1, 0, bins - 1)
        counts = np.bincount(idx, minlength=bins)
        sums = np.bincount(idx, weights=g, minlength=bins)
        centres = (edges[:-1] + edges[1:]) / 2
        ok = counts >= MIN_BIN_PIXELS
        if ok.sum() < 2:  # noqa: PLR2004
            raise RegrainError("Not enough brightness range to measure the grain.")
        xs, ys = centres[ok], sums[ok] / counts[ok]
        ys = np.maximum.accumulate(ys)  # grain never gets weaker with brightness
        floor = max(1e-6, 0.05 * float(ys.max()))
        if float(ys.max()) <= 1e-7:  # noqa: PLR2004
            raise RegrainError("The plate and the degrained plate are the same: there is no grain to put back.")
        resp.x.append(xs.astype(np.float64))
        resp.y.append(np.maximum(ys, floor).astype(np.float64))
    return resp


def change_mask(comp: np.ndarray, degrained: np.ndarray, gain: float = 100.0, blur: float = 5.0) -> np.ndarray:
    """Where the comp differs from the degrained plate: |comp - degrained| (largest channel) x gain,
    clamped to 0-1 and softened (as a Difference -> Grade x100 -> Blur 5 in Nuke). (H, W) float32."""
    _check(comp, degrained)
    diff = np.nan_to_num(np.abs(comp[..., :3] - degrained[..., :3]).max(axis=-1)).astype(np.float32)
    m = np.clip(diff * gain, 0.0, 1.0)
    return np.clip(gaussian(m, blur / 2.0), 0.0, 1.0) if blur > 0 else m


def gaussian(image: np.ndarray, sigma: float) -> np.ndarray:
    """Separable Gaussian blur of a 2D float array (edges clamped)."""
    if sigma <= 0:
        return image
    r = max(1, int(np.ceil(3 * sigma)))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2).astype(np.float32)
    k /= k.sum()
    out = np.pad(image, ((0, 0), (r, r)), mode="edge")
    out = sum(k[i] * out[:, i : i + image.shape[1]] for i in range(2 * r + 1))
    out = np.pad(out, ((r, r), (0, 0)), mode="edge")
    return sum(k[i] * out[i : i + image.shape[0]] for i in range(2 * r + 1)).astype(np.float32)


def _box_mean(a: np.ndarray, bh: int, bw: int) -> np.ndarray:
    """Mean of `a` over every bh x bw box (valid positions only), via an integral image."""
    s = np.pad(a.astype(np.float64), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    return (s[bh:, bw:] - s[:-bh, bw:] - s[bh:, :-bw] + s[:-bh, :-bw]) / (bh * bw)


def box_size(width: int, height: int) -> tuple[int, int]:
    """The sample box: big enough for a few cells, small enough to find a flat area."""
    return max(4 * CELL_SIZE, round(width * 0.15)), max(4 * CELL_SIZE, round(height * 0.22))


def find_sample_box(
    degrained: list[np.ndarray], masks: list[np.ndarray], frames: list[int], *, stride: int = 16
) -> tuple[tuple[int, int, int, int], int, float]:
    """The flattest sample box, away from the changes: ((x0, y0, x1, y1), frame, detail score).

    Detail is the mean gradient of log brightness, so it doesn't favour dark areas; boxes that are
    very dark or bright for the frame, or touch the change mask, are skipped."""
    best = None
    for d, m, frame in zip(degrained, masks, frames, strict=True):
        h, w = d.shape[:2]
        bw, bh = box_size(w, h)
        if bw >= w or bh >= h:
            raise RegrainError(f"The plate ({w}x{h}) is too small for a {bw}x{bh} grain sample box.")
        luma = np.log2(np.maximum(d[..., :3] @ np.array([0.2126, 0.7152, 0.0722], np.float32), LOG_FLOOR))
        gy, gx = np.gradient(gaussian(luma, 1.5))
        detail = _box_mean(np.hypot(gx, gy), bh, bw)
        level = _box_mean(luma, bh, bw)
        touch = _box_mean((m > 0.01).astype(np.float32), bh, bw)  # noqa: PLR2004
        lo, hi = np.percentile(luma, [15, 95])
        bad = (touch > 0) | (level < lo) | (level > hi)
        detail = np.where(bad, np.inf, detail)[::stride, ::stride]
        iy, ix = np.unravel_index(np.argmin(detail), detail.shape)
        score = float(detail[iy, ix])
        if np.isfinite(score) and (best is None or score < best[2]):
            x0, y0 = int(ix * stride), int(iy * stride)
            best = ((x0, y0, x0 + bw, y0 + bh), frame, score)
    if best is None:
        raise RegrainError("No clean area for the grain sample box (the changes cover too much of the frame).")
    return best


def scatter(
    sample: np.ndarray,
    box: tuple[int, int, int, int],
    shape: tuple[int, int],
    seed: int,
    cell: int = CELL_SIZE,
) -> np.ndarray:
    """Fill a (H, W) frame with Voronoi cells of grain copied from `sample` inside `box`.

    Each cell takes the grain around a random point in the box, so the grain keeps its look but
    none of the plate's structure; `seed` (e.g. the frame number) changes the cells every frame."""
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    h, w = shape
    rng = np.random.default_rng(seed)
    gh, gw = h // cell + 3, w // cell + 3
    site_x = (np.arange(gw)[None, :] - 1 + rng.random((gh, gw))) * cell
    site_y = (np.arange(gh)[:, None] - 1 + rng.random((gh, gw))) * cell
    src_x = x0 + rng.random((gh, gw)) * bw
    src_y = y0 + rng.random((gh, gw)) * bh
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cy, cx = (yy // cell).astype(np.int32) + 1, (xx // cell).astype(np.int32) + 1
    best_d = np.full((h, w), np.inf, np.float32)
    best_j = np.zeros((h, w), np.int32)
    best_i = np.zeros((h, w), np.int32)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            j, i = np.clip(cy + dy, 0, gh - 1), np.clip(cx + dx, 0, gw - 1)
            d = (site_x[j, i] - xx) ** 2 + (site_y[j, i] - yy) ** 2
            closer = d < best_d
            best_d = np.where(closer, d, best_d)
            best_j = np.where(closer, j, best_j)
            best_i = np.where(closer, i, best_i)
    sx = src_x[best_j, best_i] + (xx - site_x[best_j, best_i])
    sy = src_y[best_j, best_i] + (yy - site_y[best_j, best_i])
    sx = ((sx - x0) % bw + x0).astype(np.int32)
    sy = ((sy - y0) % bh + y0).astype(np.int32)
    return sample[sy, sx]


@dataclass
class Frame:
    image: np.ndarray  # the regrained comp (H, W, 3)
    grain: np.ndarray  # the grain that was added
    mask: np.ndarray  # where scattered grain was used (H, W)


def regrain_frame(  # noqa: PLR0913
    comp: np.ndarray,
    plate: np.ndarray,
    degrained: np.ndarray,
    response: Response,
    sample_grain: np.ndarray,
    box: tuple[int, int, int, int],
    seed: int,
    *,
    mask: np.ndarray | None = None,
    cell: int = CELL_SIZE,
    keep_plate: bool = True,
) -> Frame:
    """Regrain one frame. `sample_grain` is the normalised grain of the sample frame (`normalise`)."""
    comp, plate, degrained = (np.asarray(a[..., :3], np.float32) for a in (comp, plate, degrained))
    _check(comp, plate, degrained)
    m = change_mask(comp, degrained) if mask is None else np.clip(mask, 0.0, 1.0).astype(np.float32)
    norm = normalise(plate - degrained, degrained, response)
    if m.any():
        sc = scatter(sample_grain, box, m.shape, seed, cell)
        norm = norm + (sc - norm) * m[..., None]
    grain = norm * (response(comp) / TARGET)
    out = comp + grain
    if keep_plate:
        out = np.where((m > 0)[..., None], out, plate)
    return Frame(out.astype(np.float32), grain.astype(np.float32), m)


def normalise(grain: np.ndarray, degrained: np.ndarray, response: Response) -> np.ndarray:
    """Grain scaled to the same strength everywhere (TARGET mean |grain|)."""
    return (grain * (TARGET / response(degrained))).astype(np.float32)


def sample_frames(count: int, n: int = 10) -> list[int]:
    """Indices of up to n frames spread over a clip of `count` frames (as DasGrain's Analyze)."""
    if count <= n:
        return list(range(count))
    step = count / n
    return sorted({int(step / 2 + k * step) for k in range(n)})


# --- DasGrain's analysis, for the Nuke script ----------------------------------------------------

# ACES2065-1 (AP0) -> ACEScg (AP1): what a Read set to ACES2065-1 does in an ACEScg working space.
AP0_TO_AP1 = np.array(
    [
        [1.4514393161, -0.2365107469, -0.2149285693],
        [-0.0765537734, 1.1762296998, -0.0996759264],
        [0.0083161484, -0.0060324498, 0.9977163014],
    ],
    np.float32,
)


def logc3(x: np.ndarray) -> np.ndarray:
    """ARRI LogC (v3, EI 800): Nuke's Colorspace node 'AlexaV3LogC', which DasGrain bins in."""
    cut, a, b, c, d, e, f = 0.010591, 5.555556, 0.052272, 0.247190, 0.385537, 5.367655, 0.092809
    return np.where(x > cut, c * np.log10(np.maximum(a * x + b, 1e-10)) + d, e * x + f)


def dasgrain_curves(
    plates: list[np.ndarray], degrained: list[np.ndarray], to_working: np.ndarray | None = None, samples: int = 20
) -> list[list[tuple[float, float]]]:
    """What DasGrain's Analyze button puts in its response curves, from the same frames: per channel,
    the degrained range (in LogC) is cut into `samples` equal bins and each bin with at least 10
    pixels a frame gives a point (mean degrained value, mean |plate - degrained|). `to_working` is the
    3x3 matrix from the files' colourspace to Nuke's working space (None: the same).
    Matches a real Analyze on sh_0020 to within about 1%."""
    if not plates or len(plates) != len(degrained):
        raise RegrainError("dasgrain_curves needs matching lists of plate and degrained frames.")
    curves = []
    for c in range(3):
        xs, gs, ls = [], [], []
        for p, d in zip(plates, degrained, strict=True):
            if to_working is not None:
                p = p @ to_working.T  # noqa: PLW2901
                d = d @ to_working.T  # noqa: PLW2901
            dc, g = d[..., c].ravel(), np.abs(p[..., c] - d[..., c]).ravel()
            keep = np.isfinite(dc) & np.isfinite(g) & (g != 0)
            xs.append(dc[keep])
            gs.append(g[keep])
            ls.append(np.maximum(logc3(dc[keep]), 0.0))
        x, g, lc = np.concatenate(xs), np.concatenate(gs), np.concatenate(ls)
        if not lc.size:
            curves.append([])
            continue
        lo, hi = float(lc.min()), float(lc.max())
        r = (hi - lo) / samples / 2
        pts = []
        for k in range(samples):
            s = k / samples * (hi - lo) + lo + r
            m = (lc >= s - r) & (lc <= s + r)
            if m.sum() / len(plates) >= 10:  # noqa: PLR2004
                pts.append((float(x[m].mean()), float(g[m].mean())))
        pts.sort()
        curves.append([pt for k, pt in enumerate(pts) if k == 0 or pt[0] > pts[k - 1][0]])
    return curves
