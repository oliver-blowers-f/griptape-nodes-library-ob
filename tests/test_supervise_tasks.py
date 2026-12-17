"""supervise.run_tasks: the farm runs a plan's tasks the way Flow gets them from Kickoff."""

from __future__ import annotations

from ob_tools.agents import supervise


def _plan(**kw):
    base = {"shot": "sh010", "tasks": ["denoise", "lens_distortion", "cleanup", "comp"], "cleanup": [],
            "replace": [], "missing_workflows": [], "confidence": "high", "frame_count": 10}
    return {**base, **kw}


def test_cleanup_becomes_look_then_paint_with_object_lines():
    out = supervise.run_tasks(_plan(cleanup=["track: metal rails"]))
    assert [t["task"] for t in out] == ["denoise", "lens_distortion", "cleanup_look", "cleanup_paint", "comp"]
    look, paint = out[2], out[3]
    assert look["description"] == paint["description"]
    assert look["description"].startswith("track: metal rails | remove the metal rails")


def test_removals_fold_into_replace_pair():
    out = supervise.run_tasks(_plan(tasks=["denoise", "lens_distortion", "cleanup", "replace_look", "replace", "comp"],
                                    cleanup=["bin: a bin"], replace=["bug: dark beetle | green beetle"]))
    names = [t["task"] for t in out]
    assert "cleanup" not in names and "cleanup_look" not in names
    rep = next(t for t in out if t["task"] == "replace")
    assert rep["description"].splitlines() == ["bin: a bin | remove the a bin and fill in the background where it was",
                                               "bug: dark beetle | green beetle"]


def test_long_shot_keeps_legacy_flux_cleanup():
    out = supervise.run_tasks(_plan(cleanup=["track: rails"], frame_count=300))
    assert [t["task"] for t in out] == ["denoise", "lens_distortion", "cleanup", "comp"]
    assert out[2]["description"] == "track: rails"


def test_missing_workflows_not_in_farm_tasks():
    out = supervise.run_tasks(_plan(tasks=["denoise", "lens_distortion"],
                                    missing_workflows=[{"name": "static_conversion", "why": "x"}]))
    assert [t["task"] for t in out] == ["denoise", "lens_distortion"]


def test_a_whole_picture_says_what_comp_does_and_how_long_it_is(tmp_path):
    for f in range(1001, 1011):
        (tmp_path / f"p.{f}.exr").write_text("")
    rec = {"plate": str(tmp_path / "p.####.exr"), "first_frame": 1001, "last_frame": 1300}
    plan = _plan(tasks=["denoise", "lens_distortion"], delivery={"width": 2560, "height": 1440}, missing_workflows=[{"name": "genai_full_shot", "why": "x"}])
    got = supervise.whole_picture(plan, rec)
    assert got["frames"] == 10 and got["then_comp"]["kind"] == "generate" and "auto" not in got["then_comp"]
    assert "PROXY" in got["then_comp"]["note"] and "about $" in got["then_comp"]["note"]
    assert supervise.whole_picture(_plan(tasks=["denoise"], missing_workflows=[{"name": "genai", "frames": 48}]), rec)["frames"] == 48
    edit = supervise.whole_picture(_plan(tasks=["denoise", "lens_distortion"], missing_workflows=[{"name": "retime", "why": "x"}]), rec)
    assert edit["then_comp"]["kind"] == "edit" and "frames" not in edit  # a retime may change the length
    night = supervise.whole_picture(_plan(tasks=["denoise", "lens_distortion"], missing_workflows=[{"name": "night_grade", "why": "x"}]), rec)
    assert night["then_comp"]["kind"] == "edit" and night["frames"] == got["frames"]  # any other edit is as long as the plate
    assert supervise.whole_picture(_plan(cleanup=["a: b c"]), rec) == {}
