"""Chained edits for overlapping Object Replacement objects (ob_tools.core.cleanup.chain)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import OpenEXR
import pytest

from ob_tools.core.cleanup import chain
from ob_tools.core.cleanup import combine as cb


def _job(tmp_path: Path, masks: dict[str, np.ndarray], changes: dict[str, str]):
    objects = []
    for name, m in masks.items():
        d = tmp_path / name
        d.mkdir()
        np.savez(d / "masks.npz", masks=np.packbits(m, axis=-1), shape=np.array(m.shape))
        objects.append({"name": name, "text": f"{name}: thing | {changes[name]}", "change": changes[name]})
    return SimpleNamespace(objects=objects, object_dir=lambda n: tmp_path / n)


def _plan(monkeypatch, tmp_path, masks, changes):
    job = _job(tmp_path, masks, changes)
    monkeypatch.setattr(chain.lk, "read_look", lambda _: {"job": "x", "objects": dict.fromkeys(masks, {})})
    monkeypatch.setattr(chain.cj, "load_job", lambda _: job)
    return chain.plan("look")


def _box(y0, y1, x0, x1, n=4, shape=(60, 100)):
    m = np.zeros((n, *shape), bool)
    m[:, y0:y1, x0:x1] = True
    return m


def test_plan_puts_overlapping_objects_in_later_stages_removals_first(monkeypatch, tmp_path):
    masks = {"stain": _box(10, 40, 10, 50), "bug": _box(30, 45, 40, 60), "sign": _box(50, 58, 80, 95)}
    changes = {"stain": "make it smaller", "bug": "remove the bug", "sign": "change the sign to blue"}
    p = _plan(monkeypatch, tmp_path, masks, changes)
    assert p["stages"] == [["bug", "sign"], ["stain"]]
    assert p["overlaps"] == [["bug", "stain", 4]]
    assert p["lines"]["stain"] == "stain: thing | make it smaller"


def test_plan_one_stage_when_nothing_overlaps(monkeypatch, tmp_path):
    masks = {"a": _box(0, 10, 0, 10), "b": _box(40, 50, 60, 80)}
    p = _plan(monkeypatch, tmp_path, masks, {"a": "remove it", "b": "remove it"})
    assert p["stages"] == [["a", "b"]]
    assert p["overlaps"] == []


def _stage(path: Path, plate: np.ndarray, elements: dict[str, np.ndarray], described: str) -> str:
    pattern = str(path / "shot_replace.####.exr")
    for n in (1001, 1002):
        cb.write_frame(
            Path(pattern.replace("####", str(n))), plate, elements,
            header={"prepbuddy/cleanupObjects": described},
        )  # fmt: skip
    return pattern


def test_combine_keeps_first_plate_and_stacks_later_stages_on_top(tmp_path):
    h, w = 8, 12
    plate = np.full((h, w, 3), 0.2, np.float32)
    stain = np.zeros((h, w, 4), np.float32)
    stain[:, :6] = [0.5, 0.5, 0.5, 1]
    s1 = _stage(tmp_path / "s1", plate, {"stain": stain}, "stain: red stain | remove the palm")
    comp1 = np.where(stain[..., 3:] > 0, stain[..., :3], plate)
    bug = np.zeros((h, w, 4), np.float32)
    bug[:, 4:8] = [0.9, 0.9, 0.9, 1]
    s2 = _stage(tmp_path / "s2", comp1, {"bug": bug}, "bug: black beetle | remove the beetle")
    out = str(tmp_path / "out" / "shot_replace.####.exr")
    result = chain.combine([s1, s2], out, shot="sh_0030")

    assert result["replace_elements"] == "stain,bug"
    assert Path(result["replace_nuke_script"]).is_file()
    f = OpenEXR.File(out.replace("####", "1002"), separate_channels=True)
    ch = {k: np.asarray(v.pixels, np.float32) for k, v in f.channels().items()}
    assert np.allclose(ch["PLATE.R"], 0.2, atol=1e-3)  # the original plate, not stage 2's
    assert np.allclose(ch["R"][0, :4], 0.5, atol=1e-3)
    assert np.allclose(ch["R"][0, 4:8], 0.9, atol=1e-3)  # the later stage wins in the overlap
    assert np.allclose(ch["R"][0, 8:], 0.2, atol=1e-3)
    hdr = f.header()
    assert hdr[cb.ELEMENTS_ATTR] == "stain,bug"
    assert hdr[chain.CHAIN_ATTR] == "stain > bug"
    assert "bug: black beetle" in hdr["prepbuddy/cleanupObjects"]


def test_combine_needs_frames(tmp_path):
    with pytest.raises(ValueError, match="No frames"):
        chain.combine([str(tmp_path / "none.####.exr")], str(tmp_path / "o.####.exr"))
