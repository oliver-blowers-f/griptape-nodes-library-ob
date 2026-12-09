"""Scene-locked mattes on a synthetic shot: a textured surface seen by a moving camera (known
homographies), with an object that moves over it."""

from __future__ import annotations

import numpy as np
import pytest

from ob_tools.core.cleanup import stabilise as st

W, H, N = 400, 240, 12


def _texture(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    big = rng.random((H * 2, W * 2)).astype(np.float32)
    t = st._blur(big, 1.2) * 4 + st._blur(big, 6.0) * 6
    return (t - t.mean()) / t.std()


def _cam(i: int, moving: bool) -> np.ndarray:
    """Reference-frame (frame N//2) points -> frame i points, in crop pixels."""
    if not moving:
        return np.eye(3)
    t = (i - N // 2) / N
    s = 1 + 0.25 * t  # dolly in
    c = np.array([W / 2, H / 2])
    hm = np.array([[s, 0.02 * t, c[0] - s * c[0] + 30 * t], [0, s, c[1] - s * c[1] + 12 * t], [0, 2e-4 * t, 1]])
    return hm / hm[2, 2]


def _shot(moving: bool, object_moves: bool):
    """Frames (uint8), per-frame wobbly mattes and the true footprint mattes."""
    tex = _texture()
    frames, mattes, truth = [], [], []
    ys, xs = np.mgrid[0:H, 0:W]
    rng = np.random.default_rng(1)
    for i in range(N):
        hm = _cam(i, moving)
        # frame i pixel q shows texture at ref point H^-1 q (texture is offset so the ref frame is its centre)
        inv = np.linalg.inv(hm)
        img, _ = st.sample(tex, np.array([[1, 0, W / 2], [0, 1, H / 2], [0, 0, 1]]) @ inv, (H, W))
        rgb = np.clip(np.repeat(img[..., None] * 40 + 128, 3, 2), 0, 255).astype(np.uint8)
        # the object, in reference coords: a disc that walks right (or stays put), with a wobbly edge
        cx = 150 + (8 * i if object_moves else 0)
        q = inv @ np.stack([xs.ravel() + 0.5, ys.ravel() + 0.5, np.ones(xs.size)])
        rx, ry = (q[0] / q[2]).reshape(H, W), (q[1] / q[2]).reshape(H, W)
        wobble = rng.uniform(-3, 3)
        mattes.append((rx - cx) ** 2 + (ry - 120) ** 2 < (25 + wobble) ** 2)
        path = np.zeros((H, W), bool)
        for j in range(N):
            cj = 150 + (8 * j if object_moves else 0)
            path |= (rx - cj) ** 2 + (ry - 120) ** 2 < 25**2
        truth.append(path)
        rgb[mattes[-1]] = (200, 30, 30)
        frames.append(rgb)
    return frames, mattes, truth


@pytest.mark.parametrize(("moving", "object_moves"), [(False, True), (True, False), (True, True)])
def test_scene_lock_follows_the_surface(moving: bool, object_moves: bool):
    frames, mattes, truth = _shot(moving, object_moves)
    keep_out = [st_grow(m) for m in mattes]
    res = st.scene_lock(mattes, frames, keep_out)
    assert res.used, res.note
    if moving:
        for i in range(N):  # the track recovers the camera to within a pixel or so
            corners = np.array([[0, 0, 1], [W, 0, 1], [0, H, 1], [W, H, 1]], float).T
            a, b = res.track.homographies[i] @ corners, _cam(i, True) @ corners
            assert np.abs(a[:2] / a[2] - b[:2] / b[2]).max() < 1.5
    for got, want in zip(res.mattes, truth, strict=True):
        inside = want[5:-5, 5:-5]
        g = got[5:-5, 5:-5]
        assert (g & inside).sum() / inside.sum() > 0.97  # covers the whole footprint
        assert (g & ~st_grow(want, 6)[5:-5, 5:-5]).sum() < 0.02 * inside.sum()  # and no more
    assert "scene-locked matte" in res.note and res.slide_before > 0.3
    assert st.slide(res.mattes, res.track) < 0.15  # its edges hold still against the background


def test_untrackable_background_keeps_the_mattes():
    rng = np.random.default_rng(3)
    frames = [rng.integers(0, 255, (H, W, 3), dtype=np.uint8) for _ in range(N)]  # nothing to track
    mattes = [np.zeros((H, W), bool) for _ in range(N)]
    for m in mattes:
        m[100:140, 100:140] = True
    res = st.scene_lock(mattes, frames, [st_grow(m) for m in mattes])
    assert not res.used and "couldn't be tracked" in res.note and res.mattes is mattes


def st_grow(m: np.ndarray, r: int = 10) -> np.ndarray:
    out = m.copy()
    for dy in range(-r, r + 1, 2):
        for dx in range(-r, r + 1, 2):
            if dx * dx + dy * dy <= r * r:
                out |= np.roll(np.roll(m, dy, 0), dx, 1)
    return out


def test_tracks_the_surface_under_the_object_not_the_far_background():
    """Parallax: the top of the frame (far away) slides the other way from the ground the object
    sits on. The matte must follow the ground."""
    tex_near, tex_far = _texture(0), _texture(5)
    frames, mattes = [], []
    ys, xs = np.mgrid[0:H, 0:W]
    for i in range(N):
        near_h = np.array([[1, 0, 6.0 * (i - N // 2)], [0, 1, 0], [0, 0, 1]])  # ground slides right
        far_h = np.array([[1, 0, -4.0 * (i - N // 2)], [0, 1, 0], [0, 0, 1]])  # far plane slides left
        centre = np.array([[1, 0, W / 2], [0, 1, H / 2], [0, 0, 1]])
        near, _ = st.sample(tex_near, centre @ np.linalg.inv(near_h), (H, W))
        far, _ = st.sample(tex_far, centre @ np.linalg.inv(far_h), (H, W))
        img = np.where(ys < 120, far, near)
        rgb = np.clip(np.repeat(img[..., None] * 40 + 128, 3, 2), 0, 255).astype(np.uint8)
        m = (xs - (200 + 6.0 * (i - N // 2))) ** 2 + (ys - 150) ** 2 < 30**2  # a static object on the ground
        rgb[m] = (200, 30, 30)
        frames.append(rgb)
        mattes.append(m)
    res = st.scene_lock(mattes, frames, [st_grow(m) for m in mattes])
    assert res.used, res.note
    for i in range(N):  # the track is the ground's: 6px a frame to the right
        assert res.track.homographies[i][0, 2] == pytest.approx(6.0 * (i - N // 2), abs=1.0)
    assert np.mean([m.sum() for m in res.mattes]) < 1.2 * np.mean([m.sum() for m in mattes])


def test_register_puts_a_drifting_patch_back_on_the_plate():
    tex = _texture(3)
    rgb = lambda a: np.repeat(((np.clip(a * 0.15 + 0.5, 0, 1)) * 255).astype(np.uint8)[..., None], 3, -1)  # noqa: E731
    sources, edits, objects = [], [], []
    drift = {4: (3.0, 2.0), 5: (-4.0, 0.0)}  # frames the edit model shifted (like LTX round its keyframe)
    for i in range(6):
        src = tex[20 + i : 20 + i + H, 30 : 30 + W]
        obj = np.zeros((H, W), bool)
        obj[100:140, 150:250] = True
        dx, dy = drift.get(i, (0.0, 0.0))
        edit_tex = tex[20 + i - int(dy) : 20 + i - int(dy) + H, 30 - int(dx) : 30 - int(dx) + W].copy()
        edit_tex[obj] = 0.0  # the object, removed
        sources.append(rgb(src))
        edits.append(rgb(edit_tex))
        objects.append(obj)
    reg = st.register(edits, sources, objects)
    for i in range(6):
        bg = ~objects[i]
        bg[:8], bg[-8:], bg[:, :8], bg[:, -8:] = False, False, False, False
        err = np.abs(reg.frames[i].astype(np.float32) - sources[i])[bg].mean()
        assert err < 3.0, (i, err)
    assert reg.moves[4] > 2 and reg.moves[5] > 3 and reg.moves[0] < 0.5
    assert "lined up with the plate on 2 frame(s)" in reg.note


def test_register_leaves_frames_it_cannot_fit():
    flat = np.full((H, W, 3), 128, np.uint8)
    obj = np.zeros((H, W), bool)
    reg = st.register([flat, flat], [flat, flat], [obj, obj])
    assert all((f == flat).all() for f in reg.frames) and reg.moves == [0.0, 0.0]
