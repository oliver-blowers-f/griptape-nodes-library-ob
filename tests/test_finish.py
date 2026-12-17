"""HDR in one or two parts joined without a seam, and film grain (ob_tools/core/finish.py)."""

from __future__ import annotations

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import finish
from ob_tools.core.recomp import read_exr, rgb


def _write(path, image, **header):
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File({"type": OpenEXR.scanlineimage, **header}, {"RGB": image.astype(np.float16)}).write(str(path))


def _scene(i, w=96, h=54):
    """Moves a pixel per frame and has a highlight."""
    x = np.linspace(0.05, 0.6, w, dtype=np.float32)
    img = np.repeat(np.roll(x, i)[None, :, None], h, 0) * np.array([1.0, 0.9, 1.1], np.float32)
    return img


@pytest.mark.parametrize(("n", "limit", "want"), [
    (201, 193, [(0, 105), (96, 201)]), (193, 193, [(0, 193)]), (100, 193, [(0, 100)]), (370, 193, [(0, 193), (177, 370)])])
def test_parts_fit_the_limit_and_overlap(n, limit, want):
    got = finish.parts(n, limit)
    assert got == want and all(b - a <= limit for a, b in got)
    if len(got) == 2:
        assert got[0][1] - got[1][0] >= finish.OVERLAP


def test_a_shot_too_long_for_two_parts_is_refused():
    with pytest.raises(finish.FinishError):
        finish.parts(400, 193)


def _shot(tmp_path, n=41):
    window = {"displayWindow": ((0, 0), (95, 53)), "dataWindow": ((-2, -1), (97, 54))}
    for i in range(n):
        _write(tmp_path / f"src/s.{1001 + i}.exr", np.pad(_scene(i), ((1, 1), (2, 2), (0, 0)), "edge"), **window)
    return tmp_path / "src/s.####.exr"


def test_two_parts_at_different_levels_join_without_a_seam(tmp_path):
    src = _shot(tmp_path)
    ranges = finish.parts(41, 33)
    for k, (a, b) in enumerate(ranges):
        for j, i in enumerate(range(a, b)):
            _write(tmp_path / f"p{k}/h.{j + 1:04d}.exr", np.pad(_scene(i), ((1, 1), (2, 2), (0, 0)), "edge") * (2.0, 3.0)[k])
    res = finish.run(str(src), [str(tmp_path / f"p{k}/h.####.exr") for k in range(2)], str(tmp_path / "out/o.####.exr"), "none", limit=33)
    assert res.frames == 41
    means = []
    for i in range(41):
        h, ch, origin = read_exr(str(tmp_path / f"out/o.{1001 + i}.exr"))
        want = rgb(read_exr(str(tmp_path / f"src/s.{1001 + i}.exr"))[1])
        assert origin == (-2, -1) and rgb(ch).shape == want.shape  # overscan and frame numbers kept
        means.append(rgb(ch).mean() / want.mean())
    assert np.ptp(means) < 0.02 and np.mean(means) == pytest.approx(1, abs=0.03)


def test_highlights_above_the_source_are_kept(tmp_path):
    src = _shot(tmp_path, 9)
    for i in range(9):
        img = _scene(i)
        img[:6] = 12.0
        _write(tmp_path / f"p/h.{i + 1:04d}.exr", img)
    finish.run(str(src), [str(tmp_path / "p/h.####.exr")], str(tmp_path / "out/o.####.exr"), "none")
    assert rgb(read_exr(str(tmp_path / "out/o.1001.exr"))[1]).max() > 8


def test_a_part_with_missing_frames_is_refused(tmp_path):
    src = _shot(tmp_path, 9)
    _write(tmp_path / "p/h.0001.exr", _scene(0))
    with pytest.raises(finish.FinishError, match="9"):
        finish.run(str(src), [str(tmp_path / "p/h.####.exr")], str(tmp_path / "out/o.####.exr"), "none")


def test_grain_is_light_changes_every_frame_and_keeps_the_level():
    img = np.full((200, 300, 3), 0.18, np.float32)
    a, b = finish.grain(img, 1001, "light"), finish.grain(img, 1002, "light")
    assert not np.allclose(a, b) and np.array_equal(a, finish.grain(img, 1001, "light"))
    assert a.mean() == pytest.approx(0.18, rel=0.01)
    sizes = [np.std(finish.grain(img, 1001, g)) for g in ("none", "light", "medium", "heavy")]
    assert sizes[0] < 1e-6 and sizes == sorted(sizes) and 0.01 < sizes[1] / 0.18 < 0.08


def test_grain_only_needs_no_parts(tmp_path):
    src = _shot(tmp_path, 3)
    assert finish.run(str(src), [], str(tmp_path / "out/o.####.exr"), "light").frames == 3
