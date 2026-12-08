"""Mask coverage check (ob_tools.core.cleanup.coverage)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from ob_tools.core.cleanup import coverage


def _run(task: Path, version: str, masks: dict[str, tuple[str, float]]) -> str:
    """A version folder with a work folder holding one masks.npz per object, `fraction` of it on."""
    work = task / version / "_work_shot_task"
    objects = []
    for name, (prompt, fraction) in masks.items():
        m = np.zeros((2, 10, 10), bool)
        m.reshape(2, -1)[:, : int(round(fraction * 100))] = True
        (work / name).mkdir(parents=True)
        np.savez(work / name / "masks.npz", masks=np.packbits(m, axis=-1), shape=np.array(m.shape))
        objects.append({"name": name, "prompt": prompt})
    (work / "job.json").write_text(json.dumps({"objects": objects}))
    return str(task / version / "shot_task.####.exr")


def test_measure_reads_each_object_and_the_whole_mask(tmp_path):
    out = _run(tmp_path, "v001", {"a": ("railway track", 0.3), "b": ("wooden plank", 0.1)})
    got = coverage.measure(out)
    assert got["objects"]["a"] == {"prompt": "railway track", "coverage": 0.3}
    assert got["total"] == 0.3  # b's mask is inside a's


def test_record_flags_a_drop_against_the_best_earlier_run(tmp_path):
    coverage.record(_run(tmp_path, "v001", {"track": ("railway track + steel rail", 0.4)}))
    coverage.record(_run(tmp_path, "v002", {"track": ("steel rail", 0.14)}))
    third = coverage.record(_run(tmp_path, "v003", {"track": ("steel rail + wooden sleeper", 0.14)}))
    assert third["baseline"] == "v001"  # nothing approved: the best earlier run, not the bad v002
    assert len(third["warnings"]) == 2
    assert "CHECK THE MASKS" in third["summary"] and "40.0% in v001" in third["summary"]


def test_an_approved_run_becomes_the_baseline(tmp_path):
    coverage.record(_run(tmp_path, "v001", {"a": ("big thing", 0.5)}))
    second = _run(tmp_path, "v002", {"a": ("thing", 0.2)})
    coverage.record(second)
    coverage.approve(second)
    third = coverage.record(_run(tmp_path, "v003", {"a": ("thing", 0.19)}))
    assert third["baseline"] == "v002" and third["warnings"] == []
    assert "v002: 20.0%" in third["summary"]


def test_earlier_versions_are_measured_once_and_tasks_without_masks_are_skipped(tmp_path):
    _run(tmp_path, "v001", {"a": ("thing", 0.5)})  # ran before the check existed
    got = coverage.record(_run(tmp_path, "v002", {"a": ("thing", 0.1)}))
    assert got["baseline"] == "v001" and got["warnings"]
    assert set(json.loads((tmp_path / "coverage.json").read_text())) == {"v001", "v002"}
    (tmp_path / "v003").mkdir()
    assert coverage.record(str(tmp_path / "v003" / "x.####.exr"))["summary"] == ""
