"""Black borders that a video model drew: found, pushed out, and never mistaken for the picture."""

from __future__ import annotations

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import borders
from ob_tools.core.recomp import read_exr

H, W = 360, 640


def _shot(folder, make, n=6):
    rng = np.random.default_rng(1)
    for i in range(n):
        image = np.repeat(make(i, rng)[..., None], 3, 2).astype(np.float16)
        with OpenEXR.File({"type": OpenEXR.scanlineimage}, {"RGB": image}) as f:
            f.write(str(folder / f"a.{1001 + i}.exr"))
    return str(folder / "a.####.exr")


def _sea(i, rng):
    return 0.3 + 0.1 * rng.random((H, W))


def _film(i, rng, r=10, top=2):
    """Rounded corners of radius r and a dark line on top (test03_001_0010 v003)."""
    a = _sea(i, rng)
    y, x = np.mgrid[:H, :W] + 0.5
    dx, dy = np.maximum(r - np.minimum(x, W - x), 0), np.maximum(r - np.minimum(y, H - y), 0)
    a[np.hypot(dx, dy) > r] = 0.0005
    a[:top] = 0.0005
    return a


def test_rounded_corners_and_a_dark_line_are_pushed_out(tmp_path):
    shot = _shot(tmp_path, _film)
    got = borders.clean(shot)
    assert 0.005 < got["found"] < 0.02 and got["left"] == 0 and "enlarged" in got["said"]
    for n in range(1001, 1007):
        ch = read_exr(str(tmp_path / f"a.{n}.exr"))[1]
        assert ch["R"].shape == (H, W) and ch["R"].min() > 0.2
    assert not list(tmp_path.glob(".*")) and len(list(tmp_path.iterdir())) == 6


def _trunk(i, rng):
    return np.where(np.arange(W)[None] < 60, 0.0005, _sea(i, rng))


@pytest.mark.parametrize("make", [
    _sea,
    lambda i, rng: np.full((H, W), 0.0005),  # black
    lambda i, rng: np.where(np.mgrid[:H, :W][0] > 200, 0.001, 0.002) * 1.0,  # night
    _trunk,  # something dark and wide at the edge
    lambda i, rng: np.where((np.mgrid[:H, :W][0] < 12) & (np.mgrid[:H, :W][1] < 12), 0.0005, _sea(i, rng)),  # one dark corner
    lambda i, rng: 0.3 * np.clip(1.1 - np.hypot(*(np.mgrid[:H, :W] / np.array([H, W])[:, None, None] - 0.5)), 0, 1),  # a vignette
])
def test_the_picture_itself_is_left_alone(tmp_path, make):
    shot = _shot(tmp_path, make)
    before = (tmp_path / "a.1001.exr").read_bytes()
    assert borders.clean(shot) == {"found": 0.0, "said": ""} and (tmp_path / "a.1001.exr").read_bytes() == before


def test_a_deep_border_is_only_told(tmp_path):
    shot = _shot(tmp_path, lambda i, rng: _film(i, rng, r=4, top=13))
    before = (tmp_path / "a.1001.exr").read_bytes()
    assert "CHECK THE EDGES" in borders.clean(shot)["said"] and (tmp_path / "a.1001.exr").read_bytes() == before


def test_the_farm_checks_generated_shots_only_and_says_so(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "batch"))
    import farm_chain as fc
    import run_batch as rb

    monkeypatch.setattr(rb, "library_python", lambda: sys.executable)
    (tmp_path / "v001").mkdir()
    shot = _shot(tmp_path / "v001", _film)
    task = rb.Task(id="t", label="T", workflow=None, borders=True)
    status, said, _ = rb.deliver(task, {"x": shot}, None, "")
    assert status == "ok" and "enlarged" in said
    assert rb.deliver(task, {"x": shot}, None, "")[1] == ""  # clean now

    asked = {}
    monkeypatch.setattr(fc, "draft_tasks_file", lambda path, base, tid, entry: asked.update({tid: entry.get("borders", False)}) or path)
    for kind in ("generate", "edit"):
        spec = {"shot": "s", "show_dir": str(tmp_path / "show"), "plate": "/p.####.exr", "output_template": "x",
                "tasks": [{"task": kind, "entry": {"workflow": "w"}, "then_comp": {"kind": kind}}]}
        fc.run_chain(spec, runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok", "output": "o"}], Path(r)), cost=lambda log: None)
    assert asked == {"generate": True, "edit": False}


def test_a_check_that_breaks_never_fails_the_run(monkeypatch):
    import run_batch as rb

    monkeypatch.setattr(rb, "library_python", lambda: "")
    assert "didn't run" in rb.check_borders("/nowhere/x.####.exr")
