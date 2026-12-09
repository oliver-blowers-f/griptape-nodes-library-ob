"""Scene-locked mattes: a matte whose edges move with the background, not with each frame's mask.

A cleanup matte made from each frame's mask on its own has edges that wander: SAM's mask and the
'what changed' extension come out a little different every frame, and a moving object (a beetle on
bark) drags the edge across a static surface. The patch edge then crawls and the eye picks it up.

Here the background around the object is tracked through the shot (a homography per frame, fitted
to the crop clip with the objects left out, so locally planar surfaces such as the ground or a tree
trunk are followed, parallax and all, as long as they're roughly flat over the crop). Every frame's
matte is carried into one reference frame and combined (the object's whole footprint on the scene),
then carried back to every frame. On a locked-off shot this is the union of all the mattes; with a
moving camera the footprint rides with the surface it is on, so its edge never slides against it.

Pure numpy: an image-alignment (Lucas-Kanade) fit, coarse to fine, with robust weights so water,
smoke and the like don't pull it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ob_tools.core.cleanup import masks

ALIGN_SIZE = 480  # long side of the images the background is tracked on
MAX_RESIDUAL = 0.35  # fit residual (fraction of the image's contrast) above which a frame doesn't track
MIN_SUPPORT = 0.2  # least fraction of the crop that has to be background to track on
MIN_TEXTURE = 0.004  # band-passed luma std (0-1 luma) below which there's nothing to track
NEAR_REACH = 0.12  # how far round the object (fraction of the crop's diagonal) the surface is tracked
MAX_FAILED = 0.1  # fraction of frames allowed to fit poorly
MAX_STEP = 0.15  # largest frame-to-frame move (fraction of the crop) taken as real


@dataclass
class Track:
    """Per frame, the homography taking reference-frame points to that frame (crop pixel coords)."""

    size: tuple[int, int]  # crop (w, h)
    ref: int
    homographies: list[np.ndarray]
    residuals: list[float]
    failed: list[int] = field(default_factory=list)
    broken: list[int] = field(default_factory=list)  # frames whose fit is degenerate (folds, flies off)

    @property
    def ok(self) -> bool:
        """Good enough to use: at most MAX_FAILED of the frames fit poorly (blur, smoke going past)."""
        return not self.broken and len(self.failed) <= MAX_FAILED * len(self.homographies)

    def motion(self) -> float:
        """How far the background moved over the shot: the largest corner displacement, in pixels."""
        w, h = self.size
        corners = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]], np.float64).T
        most = 0.0
        for hm in self.homographies:
            q = hm @ corners
            most = max(most, float(np.abs(q[:2] / q[2] - corners[:2]).max()))
        return most


# ------------------------------------------------------------------------------------- images


def _blur(a: np.ndarray, sigma: float) -> np.ndarray:
    r = max(1, int(3 * sigma))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    out = np.pad(a, ((0, 0), (r, r)), mode="edge")
    out = sum(k[i] * out[:, i : i + a.shape[1]] for i in range(2 * r + 1))
    out = np.pad(out, ((r, r), (0, 0)), mode="edge")
    return sum(k[i] * out[i : i + a.shape[0]] for i in range(2 * r + 1)).astype(np.float32)


def _shrink(a: np.ndarray, f: int) -> np.ndarray:
    if f <= 1:
        return a.astype(np.float32)
    h, w = (a.shape[0] // f) * f, (a.shape[1] // f) * f
    return a[:h, :w].reshape(h // f, f, w // f, f).mean(axis=(1, 3)).astype(np.float32)


def _luma(frame: np.ndarray) -> np.ndarray:
    """Luma 0-1 of a crop-clip frame: uint8, or float 0-1 as media.read_frames gives."""
    scale = 1 / 255.0 if frame.dtype == np.uint8 else 1.0
    return frame[..., :3].astype(np.float32) @ (np.array([0.299, 0.587, 0.114], np.float32) * scale)


def prepare(frame: np.ndarray, factor: int) -> np.ndarray:
    """A crop-clip frame (RGB, uint8 or float 0-1) as the band-passed luma the tracker fits."""
    luma = _luma(frame)
    small = _shrink(luma, factor)
    band = small - _blur(small, 12.0)  # texture, not lighting (the pyramid does the low-pass)
    return band / (float(band.std()) + 1e-6)


def texture(frame: np.ndarray, factor: int) -> float:
    luma = _luma(frame)
    small = _shrink(luma, factor)
    return float((small - _blur(small, 12.0)).std())


def factor_for(size: tuple[int, int]) -> int:
    return max(1, round(max(size) / ALIGN_SIZE))


# ------------------------------------------------------------------------------------- warping


def _norm(w: int, h: int) -> np.ndarray:
    """Pixel coords (corner origin) -> [-1, 1]; homographies are fitted in these so they don't
    depend on the image size (the same one works at every pyramid level and at full size)."""
    return np.array([[2.0 / w, 0, -1], [0, 2.0 / h, -1], [0, 0, 1]], np.float64)


def to_pixels(hn: np.ndarray, w: int, h: int) -> np.ndarray:
    t = _norm(w, h)
    return np.linalg.inv(t) @ hn @ t


def sample(img: np.ndarray, hm: np.ndarray, out_shape: tuple[int, int], offset: tuple[float, float] = (0, 0)):
    """Bilinear: out[y, x] = img at hm @ (x + 0.5 - offset_x, y + 0.5 - offset_y, 1) (pixel centres).
    Returns (out, valid)."""
    oh, ow = out_shape
    ys, xs = np.mgrid[0:oh, 0:ow].astype(np.float64)
    px, py = xs + 0.5 - offset[0], ys + 0.5 - offset[1]
    d = hm[2, 0] * px + hm[2, 1] * py + hm[2, 2]
    sx = (hm[0, 0] * px + hm[0, 1] * py + hm[0, 2]) / d - 0.5
    sy = (hm[1, 0] * px + hm[1, 1] * py + hm[1, 2]) / d - 0.5
    h, w = img.shape[:2]
    valid = (sx >= 0) & (sy >= 0) & (sx <= w - 1) & (sy <= h - 1)
    x0 = np.clip(np.floor(sx).astype(np.int64), 0, w - 2)
    y0 = np.clip(np.floor(sy).astype(np.int64), 0, h - 2)
    fx = np.clip(sx - x0, 0, 1).astype(np.float32)
    fy = np.clip(sy - y0, 0, 1).astype(np.float32)
    a = img.astype(np.float32)
    if a.ndim == 3:  # noqa: PLR2004 - colour: one weight per pixel for every channel
        fx, fy = fx[..., None], fy[..., None]
    out = (a[y0, x0] * (1 - fx) + a[y0, x0 + 1] * fx) * (1 - fy) + (
        a[y0 + 1, x0] * (1 - fx) + a[y0 + 1, x0 + 1] * fx
    ) * fy
    keep = valid[..., None] if a.ndim == 3 else valid  # noqa: PLR2004
    return np.where(keep, out, 0.0).astype(np.float32), valid


# ------------------------------------------------------------------------------------- fitting


def align(
    ref: np.ndarray, img: np.ndarray, weight: np.ndarray, init: np.ndarray, *, levels: int = 3, iters: int = 30
) -> tuple[np.ndarray, float]:
    """The homography (normalised coords) with img(H p) ~ ref(p) where `weight` > 0, and the robust
    residual (fraction of the images' contrast). Gauss-Newton, coarse to fine, Huber weights."""
    hn = init.copy()
    resid = 1.0
    for lv in range(levels - 1, -1, -1):
        f = 2**lv
        r, im, wt = _shrink(ref, f), _shrink(img, f), _shrink(weight.astype(np.float32), f)
        if min(r.shape) < 16:  # noqa: PLR2004
            continue
        h, w = r.shape
        t = _norm(w, h)
        ti = np.linalg.inv(t)
        gy, gx = np.gradient(im)
        ys, xs = np.mgrid[0:h, 0:w].astype(np.float64)
        pn = t @ np.stack([xs.ravel() + 0.5, ys.ravel() + 0.5, np.ones(xs.size)])  # ref points, normalised
        for _ in range(iters):
            hp = ti @ hn @ t
            warped, valid = sample(im, hp, (h, w))
            wgx, _ = sample(gx, hp, (h, w))
            wgy, _ = sample(gy, hp, (h, w))
            e = (warped - r).ravel()
            use = (valid.ravel()) & (wt.ravel() > 0.5)
            if use.sum() < 50:  # noqa: PLR2004
                break
            q = hn @ pn
            u, v, d = q[0] / q[2], q[1] / q[2], q[2]
            x, y = pn[0], pn[1]
            # d(pixel)/d(norm) = w/2, h/2
            gxn, gyn = wgx.ravel() * (w / 2.0), wgy.ravel() * (h / 2.0)
            jac = np.stack(
                [gxn * x / d, gxn * y / d, gxn / d, gyn * x / d, gyn * y / d, gyn / d,
                 -(gxn * u + gyn * v) * x / d, -(gxn * u + gyn * v) * y / d],
                axis=1,
            )[use]  # fmt: skip
            eu = e[use]
            k = 1.345 * max(1e-3, float(np.median(np.abs(eu))) / 0.6745)
            rw = np.where(np.abs(eu) <= k, 1.0, k / np.maximum(np.abs(eu), 1e-9))
            a = jac.T @ (jac * rw[:, None])
            b = jac.T @ (rw * eu)
            try:
                delta = -np.linalg.solve(a + 1e-6 * np.trace(a) / 8 * np.eye(8), b)
            except np.linalg.LinAlgError:
                break
            hn = hn + np.append(delta, 0.0).reshape(3, 3)
            hn /= hn[2, 2]
            resid = float(np.sqrt(np.sum(rw * eu**2) / max(1.0, rw.sum())) / max(1e-6, float(np.std(r[valid]))))
            if np.abs(delta).max() < 1e-5:  # noqa: PLR2004
                break
    return hn, resid


def track(
    frames: list[np.ndarray],
    keep_out: list[np.ndarray],
    *,
    near: list[np.ndarray] | None = None,
    ref: int | None = None,
) -> Track:
    """Track the background through the crop clip. `frames` are crop-clip frames (RGB),
    `keep_out` per-frame bool masks (crop size) of what isn't background (the objects, grown).

    With `near` (the object's mattes), the fit only uses the background within NEAR_REACH of the
    object: the surface it sits on, not a distant background that moves differently (parallax,
    e.g. boots on the ground in front of a rock face)."""
    n = len(frames)
    h, w = frames[0].shape[:2]
    f = factor_for((w, h))
    imgs = [prepare(fr, f) for fr in frames]
    flat = texture(frames[len(frames) // 2], f) < MIN_TEXTURE
    bg = [~(_shrink(k.astype(np.float32), f) > 0.01) for k in keep_out]  # noqa: PLR2004
    if near is not None:
        reach = max(4, round(NEAR_REACH * float(np.hypot(*bg[0].shape))))
        local = []
        for b, m in zip(bg, near, strict=True):
            obj = _shrink(m.astype(np.float32), f) > 0.5  # noqa: PLR2004
            ring = b & masks.dilate_round(obj, reach)
            ys = np.nonzero(obj.any(axis=1))[0]
            if ys.size:  # the surface it rests on: level with its lower half, and below it
                ring[: (ys[0] + ys[-1]) // 2] = False
            local.append(ring if ring.sum() >= 0.02 * ring.size else b)
        fit_bg = local
    else:
        fit_bg = bg
    ref = n // 2 if ref is None else ref
    eye = np.eye(3)
    hs: list[np.ndarray] = [eye] * n
    res = [0.0] * n
    failed: list[int] = []
    broken: list[int] = []
    for order in (range(ref + 1, n), range(ref - 1, -1, -1)):
        prev_h = eye
        prev = ref
        for i in order:
            # frame to frame first (they overlap most), then refined straight against the reference
            step, r1 = align(imgs[prev], imgs[i], fit_bg[prev] & bg[i], eye)
            chained = step @ prev_h
            direct, r2 = align(imgs[ref], imgs[i], fit_bg[ref] & _visible(bg[i], chained), chained)
            if r2 <= r1 * 1.2 and np.isfinite(direct).all():
                hn, r = direct, r2
            else:
                hn, r = chained, r1
            support = float((bg[ref] & bg[i]).mean())
            jump = _corner_move(step)  # normalised coords: 2 = the crop's size
            if _degenerate(hn):
                broken.append(i)
            if flat or r > MAX_RESIDUAL or support < MIN_SUPPORT or jump > 2 * MAX_STEP or not np.isfinite(hn).all():
                failed.append(i)
            hs[i] = hn
            res[i] = r
            prev_h, prev = hn, i
    return Track((w, h), ref, [to_pixels(hn, w, h) for hn in hs], res, sorted(failed), sorted(broken))


def _degenerate(hn: np.ndarray) -> bool:
    """A fit no camera move gives: the crop's corners land behind the camera, squashed or stretched
    more than 4x, or more than two crops away (normalised coords)."""
    if not np.isfinite(hn).all():
        return True
    c = np.array([[-1, -1, 1], [1, -1, 1], [-1, 1, 1], [1, 1, 1]], np.float64).T
    q = hn @ c
    if (q[2] <= 0.25).any() or (q[2] >= 4).any():  # noqa: PLR2004
        return True
    p = q[:2] / q[2]
    return bool(np.abs(p - c[:2]).max() > 4)  # noqa: PLR2004


def _corner_move(hn: np.ndarray) -> float:
    c = np.array([[-1, -1, 1], [1, -1, 1], [-1, 1, 1], [1, 1, 1]], np.float64).T
    q = hn @ c
    return float(np.abs(q[:2] / q[2] - c[:2]).max())


def _visible(bg_i: np.ndarray, hn: np.ndarray) -> np.ndarray:
    """Frame i's background mask, as seen from the reference grid through hn (for the fit's weights)."""
    h, w = bg_i.shape
    m, valid = sample(bg_i.astype(np.float32), to_pixels(hn, w, h), (h, w))
    return (m > 0.5) & valid


# ------------------------------------------------------------------------------------- mattes


@dataclass
class Canvas:
    """Where the footprint is drawn: canvas pixel (cx, cy) is reference-frame point (cx - x, cy - y)."""

    x: int
    y: int
    width: int
    height: int


def canvas_for(mattes: list[np.ndarray], tr: Track, margin: int = 32) -> Canvas:
    """The smallest canvas holding every frame's matte once carried into the reference frame
    (at most three crops wide and high, centred on the reference crop)."""
    w, h = tr.size
    x0, y0, x1, y1 = 0.0, 0.0, float(w), float(h)
    for m, hm in zip(mattes, tr.homographies, strict=True):
        ys, xs = np.nonzero(m)
        if ys.size == 0:
            continue
        c = np.array([[xs.min(), ys.min(), 1], [xs.max() + 1, ys.min(), 1], [xs.min(), ys.max() + 1, 1],
                      [xs.max() + 1, ys.max() + 1, 1]], np.float64).T  # fmt: skip
        q = np.linalg.inv(hm) @ c
        px, py = q[0] / q[2], q[1] / q[2]
        x0, y0 = min(x0, px.min()), min(y0, py.min())
        x1, y1 = max(x1, px.max()), max(y1, py.max())
    x0, y0 = max(-w, int(np.floor(x0)) - margin), max(-h, int(np.floor(y0)) - margin)
    x1, y1 = min(2 * w, int(np.ceil(x1)) + margin), min(2 * h, int(np.ceil(y1)) + margin)
    return Canvas(-x0, -y0, x1 - x0, y1 - y0)


def footprint(
    cores: list[np.ndarray], extensions: list[np.ndarray] | None, tr: Track, canvas: Canvas, *, min_frames: float = 0.05
) -> np.ndarray:
    """Every frame's matte carried into the reference frame and combined, on `canvas` (the part of
    the reference frame's plane the mattes land on, which may reach outside the reference crop).

    The cores (the object's own mask: where it is, every frame) are all kept, so a moving object's
    whole path is covered. The extensions (what the edit also changed next to it: shadows,
    reflections, plus some of the edit model's noise) are kept where at least `min_frames` of the
    frames that see that spot (and 3 at least) had them, which drops the one-off blobs. The result is
    smoothed and its small holes filled, since its edge is what the eye will follow."""
    w, h = tr.size
    shape = (canvas.height, canvas.width)
    off = (canvas.x, canvas.y)
    core = np.zeros(shape, np.float32)
    count = np.zeros(shape, np.float32)
    seen = np.zeros(shape, np.float32)
    for i, hm in enumerate(tr.homographies):
        warped, valid = sample(cores[i].astype(np.float32), hm, shape, offset=off)
        np.maximum(core, warped, out=core)
        if extensions is not None:
            ext, _ = sample(extensions[i].astype(np.float32), hm, shape, offset=off)
            count += ext > 0.5  # noqa: PLR2004
            seen += valid
    fp = core > 0.5  # noqa: PLR2004
    if extensions is not None:
        fp |= (count >= np.maximum(3.0, min_frames * seen)) & (seen > 0)
    return _tidy(fp, max(1.0, 0.003 * float(np.hypot(w, h))))


def _tidy(fp: np.ndarray, sigma: float) -> np.ndarray:
    """Round off the footprint's jagged edge and fill the small holes in it."""
    if not fp.any():
        return fp
    smooth = _blur(fp.astype(np.float32), sigma) > 0.5  # noqa: PLR2004
    f = max(1, round(max(fp.shape) / 400))
    small = _shrink(smooth.astype(np.float32), f) > 0.5  # noqa: PLR2004
    area = float(small.sum())
    holes = np.zeros(small.shape, bool)
    for comp in masks.components(~small):
        touches = comp[0].any() or comp[-1].any() or comp[:, 0].any() or comp[:, -1].any()
        if not touches and comp.sum() < 0.05 * area:
            holes |= comp
    if holes.any():
        big = np.kron(holes, np.ones((f, f), bool))
        filled = np.zeros(fp.shape, bool)
        filled[: big.shape[0], : big.shape[1]] = big
        smooth |= filled
    return smooth


def back(fp: np.ndarray, tr: Track, canvas: Canvas) -> list[np.ndarray]:
    """The footprint as each frame sees it (crop-size bool mattes)."""
    w, h = tr.size
    shift = np.array([[1, 0, canvas.x], [0, 1, canvas.y], [0, 0, 1]], np.float64)
    src = fp.astype(np.float32)
    return [sample(src, shift @ np.linalg.inv(hm), (h, w))[0] > 0.5 for hm in tr.homographies]  # noqa: PLR2004


def slide(mattes: list[np.ndarray], tr: Track) -> float:
    """How far the matte's edge moves against the background, frame to frame: the mean of
    |m_i xor m_i+1| / edge length, both seen from the reference frame (pixels per frame)."""
    w, h = tr.size
    moved = []
    seen = [sample(m.astype(np.float32), hm, (h, w))[0] > 0.5 for m, hm in zip(mattes, tr.homographies, strict=True)]  # noqa: PLR2004
    for a, b in zip(seen, seen[1:], strict=False):
        edge = (a ^ np.roll(a, 1, 0)).sum() + (a ^ np.roll(a, 1, 1)).sum()
        if edge:
            moved.append(float((a ^ b).sum()) / float(edge))
    return float(np.mean(moved)) if moved else 0.0


@dataclass
class Result:
    mattes: list[np.ndarray]
    note: str
    used: bool
    track: Track | None = None
    slide_before: float = 0.0


def scene_lock(
    mattes: list[np.ndarray],
    frames: list[np.ndarray],
    keep_out: list[np.ndarray],
    *,
    cores: list[np.ndarray] | None = None,
    max_growth: float = 8.0,
) -> Result:
    """Scene-locked mattes for one object, or the mattes unchanged (with the reason) when the
    background can't be tracked or the footprint would be far bigger than the object.

    `mattes` are the per-frame hard mattes; `cores`, if given, the part of each that is the object
    itself (the rest is extension, kept only where it holds over several frames; see footprint)."""
    n = len(mattes)
    if n < 2 or len(frames) != n:  # noqa: PLR2004
        return Result(mattes, "", False)
    tr = track(frames, keep_out, near=mattes)
    if not tr.ok:
        bad = sorted(set(tr.failed) | set(tr.broken))
        frames_txt = f"{len(bad)} of {n} frames"
        return Result(
            mattes,
            f"scene-locked matte not used: the background around it couldn't be tracked on {frames_txt}",
            False,
            tr,
        )
    before = slide(mattes, tr)
    w, h = tr.size
    canvas = canvas_for(mattes, tr)
    if cores is None:
        fp = footprint(mattes, None, tr, canvas)
    else:
        fp = footprint(cores, [m & ~c for m, c in zip(mattes, cores, strict=True)], tr, canvas)
    locked = back(fp, tr, canvas)
    mean_area = float(np.mean([m.sum() for m in mattes])) or 1.0
    growth = float(np.mean([m.sum() for m in locked])) / mean_area
    if growth > max_growth:
        return Result(
            mattes,
            f"scene-locked matte not used: the object's path covers {growth:.0f}x its size (more than {max_growth:g}x)",
            False, tr, before,
        )  # fmt: skip
    if tr.failed:
        note_failed = f"; the track fitted less well on {len(tr.failed)} frame(s)"
    else:
        note_failed = ""
    how = "locked-off camera" if tr.motion() < 2.0 else f"background moves up to {tr.motion():.0f}px"  # noqa: PLR2004
    note = (
        f"scene-locked matte ({how}): edges held to the background (they moved {before:.1f}px/frame against it "
        f"before), {growth:.1f}x the per-frame matte's area"
    )
    return Result(locked, note + note_failed, True, tr, before)


# ------------------------------------------------------------------------------------- patch


MAX_REGISTER = 0.03  # largest correction (fraction of the crop's size) taken as the patch drifting


def _mismatch(ref: np.ndarray, img: np.ndarray, hn: np.ndarray, weight: np.ndarray) -> float:
    """Median absolute difference of img warped by hn and ref, where weight is set."""
    h, w = ref.shape
    warped, valid = sample(img, to_pixels(hn, w, h), (h, w))
    use = valid & weight
    return float(np.median(np.abs(warped - ref)[use])) if use.sum() > 50 else np.inf  # noqa: PLR2004


@dataclass
class Registration:
    frames: list[np.ndarray]
    moves: list[float]  # per frame, how far the patch was moved (pixels, largest corner move)
    note: str


def register(
    edits: list[np.ndarray], sources: list[np.ndarray], objects: list[np.ndarray], *, margin: int = 24
) -> Registration:
    """Each edited frame lined up with the clip it was made from, on the background around the
    objects: video edit models (LTX most of all) let the frame drift a few pixels, and around their
    keyframe they run a frame early or late (PINE_0040: frames 1015-1017 a frame behind, 1018-1025 a
    frame ahead), so the patch jumps against the plate. A homography fitted to the unchanged
    surroundings moves the whole edited frame back into place; the object itself is left out of the
    fit (it is what changed). A frame whose fit is poor, or that would move more than MAX_REGISTER of
    the crop, is kept as it was."""
    n = len(edits)
    if n == 0 or len(sources) != n or len(objects) != n:
        return Registration(list(edits), [0.0] * n, "")
    h, w = edits[0].shape[:2]
    f = factor_for((w, h))
    limit = MAX_REGISTER * 2  # normalised coords: 2 = the crop's size
    out, moves, kept = [], [], 0
    for i in range(n):
        bg = ~masks.dilate_round(objects[i], margin)
        weight = _shrink(bg.astype(np.float32), f) > 0.5
        ref, img = prepare(sources[i], f), prepare(edits[i], f)
        if weight.mean() < MIN_SUPPORT or texture(sources[i], f) < MIN_TEXTURE:
            out.append(edits[i])
            moves.append(0.0)
            continue
        hn, _ = align(ref, img, weight, np.eye(3))
        before, after = _mismatch(ref, img, np.eye(3), weight), _mismatch(ref, img, hn, weight)
        move = _corner_move(hn)
        bad = not np.isfinite(hn).all() or _degenerate(hn) or move > limit
        if bad or after >= 0.97 * before:  # no reliable fit, or already in place
            out.append(edits[i])
            moves.append(0.0)
            kept += bad
            continue
        hp = to_pixels(hn, w, h)
        warped, valid = sample(np.asarray(edits[i], np.float32), hp, (h, w))
        frame = np.where(valid[..., None], warped, edits[i]).astype(edits[i].dtype)
        out.append(frame)
        moves.append(move * max(w, h) / 2)
    big = [i for i, m in enumerate(moves) if m >= 1.0]
    note = ""
    if big:
        note = (
            f"patch lined up with the plate on {len(big)} frame(s) (moved up to {max(moves):.1f}px, "
            f"median {float(np.median([moves[i] for i in big])):.1f}px)"
        )
    if kept:
        note += ("; " if note else "") + f"{kept} frame(s) left as made (no reliable fit)"
    return Registration(out, moves, note)
