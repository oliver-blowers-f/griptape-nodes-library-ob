"""Regrain on synthetic plates whose grain strength is known (it grows with brightness)."""

from __future__ import annotations

import numpy as np
import pytest

from ob_tools.core import regrain as rg

H, W = 360, 640


def _scene(seed: int, k: float = 0.05) -> tuple[np.ndarray, np.ndarray]:
    """(plate, degrained): a smooth gradient plus a flat area; grain mean |g| = k * sqrt(value)."""
    rng = np.random.default_rng(seed)
    x = np.linspace(0.02, 1.5, W, dtype=np.float32)
    clean = np.repeat(np.repeat(x[None, :, None], H, 0), 3, 2)
    clean[:, :, 1] *= 0.9
    clean[176:, 32:368] = 0.4  # a flat area for the sample box
    sigma = k * np.sqrt(clean) / np.sqrt(2 / np.pi)  # mean |N(0, s)| = s * sqrt(2/pi)
    return (clean + rng.normal(size=clean.shape).astype(np.float32) * sigma).astype(np.float32), clean


def test_analyse_recovers_the_grain_response():
    plates, degr = zip(*[_scene(s) for s in range(3)], strict=True)
    resp = rg.analyse(list(plates), list(degr))
    for v in (0.1, 0.4, 1.0):
        got = resp(np.full((1, 1, 3), v, np.float32))[0, 0]
        assert got[0] == pytest.approx(0.05 * np.sqrt(v), rel=0.12)
    assert all(np.all(np.diff(y) >= 0) for y in resp.y)
    assert "grain response" in resp.describe()


def test_unchanged_comp_gives_the_plate_back_and_changes_get_matching_grain():
    plate, degr = _scene(7)
    resp = rg.analyse([plate], [degr])
    comp = degr.copy()
    comp[40:140, 400:520] = 0.8  # something painted in, on the clean plate
    mask = rg.change_mask(comp, degr)
    assert mask[90, 460] == 1.0 and mask[300, 100] == 0.0
    box, frame, _ = rg.find_sample_box([degr], [mask], [1001])
    assert frame == 1001
    x0, y0, x1, y1 = box
    assert 176 <= y0 and 32 <= x0 and x1 <= 368  # found the flat area
    sample = rg.normalise(plate - degr, degr, resp)
    out = rg.regrain_frame(comp, plate, degr, resp, sample, box, seed=1001, mask=mask)
    untouched = mask == 0
    assert np.array_equal(out.image[untouched], plate[untouched])
    patch = out.image[50:130, 410:510] - comp[50:130, 410:510]
    assert np.abs(patch).mean() == pytest.approx(0.05 * np.sqrt(0.8), rel=0.15)  # grain as strong as the plate's there
    # and it is new grain, not the plate's
    assert abs(np.corrcoef(patch[..., 0].ravel(), (plate - degr)[50:130, 410:510, 0].ravel())[0, 1]) < 0.1
    # a different frame gets different cells
    again = rg.regrain_frame(comp, plate, degr, resp, sample, box, seed=1002, mask=mask)
    assert not np.array_equal(again.image[50:130, 410:510], out.image[50:130, 410:510])


def test_scatter_copies_from_inside_the_box_only():
    sample = np.zeros((H, W, 3), np.float32)
    sample[100:200, 100:300] = 1.0
    out = rg.scatter(sample, (100, 100, 300, 200), (H, W), seed=3)
    assert out.min() == 1.0


def test_errors():
    plate, degr = _scene(1)
    with pytest.raises(rg.RegrainError, match="no grain"):
        rg.analyse([degr], [degr])
    with pytest.raises(rg.RegrainError, match="same size"):
        rg.change_mask(plate, degr[:10])
    full = np.ones((H, W), np.float32)
    with pytest.raises(rg.RegrainError, match="No clean area"):
        rg.find_sample_box([degr], [full], [1])
    assert rg.sample_frames(5) == [0, 1, 2, 3, 4]
    assert len(rg.sample_frames(145)) == 10
