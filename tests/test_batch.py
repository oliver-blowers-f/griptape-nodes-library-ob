"""Batch runner checks that need no Griptape engine (CSV parsing, task planning, templating, sequences)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import gtn_run_workflow as harness  # noqa: E402
import run_batch as rb  # noqa: E402


@pytest.fixture()
def config() -> rb.Config:
    return rb.load_config(BATCH / "tasks.json")


@pytest.fixture()
def plate(tmp_path: Path) -> Path:
    d = tmp_path / "SH010"
    d.mkdir()
    for f in range(1001, 1006):
        (d / f"SH010_plate.{f}.exr").write_bytes(b"x")
    return d / "SH010_plate.####.exr"


def write_csv(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "shots.csv"
    p.write_text(text)
    return p


def test_tasks_json_workflows_exist(config: rb.Config) -> None:
    for task in config.tasks.values():
        assert task.workflow is None or task.workflow.exists(), task.workflow


def test_read_shots_aliases_and_tasks(tmp_path: Path, config: rb.Config, plate: Path) -> None:
    csv_path = write_csv(
        tmp_path,
        "Shot,Path to Frames,Colourspace,Task Names,Task Description\n"
        f'SH010,{plate},ACEScg,"Cleanup/Prep; Lens Distortion",remove the boom\n'
        ",,,,\n",
    )
    shots, problems = rb.read_shots(csv_path, config)
    assert problems == []
    assert len(shots) == 1
    s = shots[0]
    assert s.tasks == ["cleanup", "lens_distortion"]
    assert rb.plan_tasks(s, config, None) == ["denoise", "lens_distortion", "cleanup"]
    assert rb.plan_tasks(s, config, {"denoise"}) == ["denoise"]


def test_read_shots_problems(tmp_path: Path, config: rb.Config) -> None:
    csv_path = write_csv(
        tmp_path,
        "shot,plate_path,first_frame,last_frame,tasks\nSH010,/x/a.####.exr,1010,1001,teleport\nSH010,,,,\n",
    )
    _, problems = rb.read_shots(csv_path, config)
    text = "\n".join(problems)
    assert "unknown task 'teleport'" in text
    assert "before first_frame" in text
    assert "appears twice" in text
    assert "no plate path" in text


def test_missing_column(tmp_path: Path, config: rb.Config) -> None:
    with pytest.raises(rb.BatchError):
        rb.read_shots(write_csv(tmp_path, "shot,tasks\nSH010,denoise\n"), config)


def test_render_keeps_types() -> None:
    ctx = {"shot": "SH010", "first_frame": None, "plate": "/p/a.####.exr"}
    out = rb.render({"$sequence": "{plate}", "first": "{first_frame}", "name": "{shot}_denoise.exr"}, ctx)
    assert out == {"$sequence": "/p/a.####.exr", "first": None, "name": "SH010_denoise.exr"}
    with pytest.raises(rb.BatchError):
        rb.render("{nope}", ctx)


def test_plate_exists(plate: Path) -> None:
    assert rb.plate_exists(str(plate))
    assert rb.plate_exists(str(plate).replace("####", "1003"))
    assert rb.plate_exists(str(plate).replace("####", "%04d"))
    assert not rb.plate_exists(str(plate).replace("SH010_plate", "nope"))


def test_sequence_dict(plate: Path) -> None:
    seq = harness.sequence_dict(str(plate), 1002, 1004)
    assert [e["number"] for e in seq["entries"]] == [1002, 1003, 1004]
    assert seq["pattern"] == "SH010_plate.####.exr"
    assert seq["discovered_first"] == 1001 and seq["discovered_last"] == 1005
    assert harness.sequence_dict(str(plate).replace("####", "1001"))["first"] == 1001
    with pytest.raises(FileNotFoundError):
        harness.sequence_dict(str(plate), 2000, 2010)


def test_output_path_and_freshness(plate: Path) -> None:
    assert rb.output_path({"path": str(plate), "type": "Sequence"}) == str(plate)
    assert rb.output_path({"directory": "/d", "pattern": "a.####.exr"}) == "/d/a.####.exr"
    assert rb.lookup_output({"End Flow": {"denoised": "x"}}, "End Flow.denoised") == "x"
    assert rb.fresh_on_disk(str(plate), 0)
    assert not rb.fresh_on_disk(str(plate), 4_000_000_000)


def test_dry_run(tmp_path: Path, plate: Path, capsys: pytest.CaptureFixture[str]) -> None:
    csv_path = write_csv(tmp_path, f"shot,plate_path,tasks\nSH010,{plate},Roto\n")
    assert rb.main([str(csv_path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Denoise -> Roto (no workflow yet, will skip)" in out


def test_tasks_json_is_valid_json() -> None:
    json.loads((BATCH / "tasks.json").read_text())


# --- output paths --------------------------------------------------------------------------------


def _ctx(config: rb.Config, plate: Path, shot: str = "SH010") -> dict:
    s = rb.Shot(2, shot, str(plate), "", None, None, [], "", "", {})
    return rb.shot_context(s, config)


def test_output_columns_and_aliases(tmp_path: Path, config: rb.Config, plate: Path) -> None:
    csv_path = write_csv(
        tmp_path,
        "shot,plate_path,tasks,denoise_output,Lens distortion output,cleanup_output\n"
        f"SH010,{plate},Cleanup,../dn/{{shot}}.####.exr,,/abs/cl.####.exr\n",
    )
    shots, problems = rb.read_shots(csv_path, config)
    assert problems == []
    s = shots[0]
    assert s.outputs == {"denoise": "../dn/{shot}.####.exr", "lens_distortion": "", "cleanup": "/abs/cl.####.exr"}
    assert "denoise_output" not in s.extra
    out = rb.shot_outputs(s, rb.shot_context(s, config), config)
    root = plate.parent.parent
    assert out["denoise"] == str(root / "dn" / "SH010.####.exr")
    assert out["lens_distortion"] == str(root / "prep" / "lens_distortion" / "v001" / "SH010_lens_distortion.####.exr")
    assert out["cleanup"] == "/abs/cl.####.exr"


def test_default_output_versions_up(config: rb.Config, plate: Path) -> None:
    ctx = _ctx(config, plate)
    first = rb.resolve_output(config.default_output, ctx, "denoise")
    assert first == str(plate.parent.parent / "prep" / "denoise" / "v001" / "SH010_denoise.####.exr")
    (plate.parent.parent / "prep" / "denoise" / "v001").mkdir(parents=True)
    (plate.parent.parent / "prep" / "denoise" / "v007").mkdir()
    assert "/v008/" in rb.resolve_output(config.default_output, ctx, "denoise")


def test_output_tokens_folder_and_errors(config: rb.Config, plate: Path) -> None:
    ctx = _ctx(config, plate)
    assert rb.plate_name(str(plate)) == "SH010_plate"
    assert rb.plate_name("/p/SH010_plate.1001.exr") == "SH010_plate"
    assert rb.plate_name("/p/SH010.mov") == "SH010"
    out = rb.resolve_output("{plate_name}_{task}_v##.####.exr", ctx, "roto")
    assert out == str(plate.parent / "SH010_plate_roto_v01.####.exr")
    assert rb.resolve_output("~/x/", ctx, "key") == str(Path.home() / "x" / "SH010_key.####.exr")
    with pytest.raises(rb.BatchError):
        rb.resolve_output("../out/denoise.exr", ctx, "denoise")  # no frame token


def test_output_problem(tmp_path: Path) -> None:
    assert rb.output_problem(str(tmp_path / "new" / "deeper" / "a.####.exr")) is None
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert "not a folder" in rb.output_problem(str(blocker / "sub" / "a.####.exr"))


def test_dry_run_shows_outputs(tmp_path: Path, plate: Path, capsys: pytest.CaptureFixture[str]) -> None:
    csv_path = write_csv(tmp_path, f"shot,plate_path,tasks,roto_output\nSH010,{plate},Roto,mattes/\n")
    assert rb.main([str(csv_path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert str(plate.parent / "prep" / "denoise") not in out
    assert str(plate.parent.parent / "prep" / "denoise" / "v001" / "SH010_denoise.####.exr") in out
    assert str(plate.parent / "mattes" / "SH010_roto.####.exr") in out


def test_denoise_task_writes_to_output(config: rb.Config) -> None:
    assert config.tasks["denoise"].set["Denoise (NAFNet)"]["output_file"] == "{output}"


# --- lens distortion task ------------------------------------------------------------------------


def test_lens_task_runs_after_denoise_on_the_denoised_plate(config: rb.Config) -> None:
    lens_task = config.tasks["lens_distortion"]
    assert lens_task.workflow is not None and lens_task.workflow.name == "lens-undistort-workflow-v001.py"
    assert lens_task.after == ("denoise",)
    assert list(config.tasks).index("denoise") < list(config.tasks).index("lens_distortion")
    assert "lens_distortion" not in config.always_run  # on by default in the editor, not forced here
    assert lens_task.inputs["Start Flow"]["input"]["$sequence"] == "{plate}"  # denoise publishes `plate`
    node = lens_task.set["Lens Undistort (AnyCalib)"]
    assert node["output_file"] == "{output}"
    assert lens_task.publish["plate"] == "End Flow.undistorted"
    assert {"nuke_script", "undistort_stmap", "redistort_stmap", "lens_json"} <= set(lens_task.publish)


def test_lens_workflow_matches_tasks_json(config: rb.Config) -> None:
    text = config.tasks["lens_distortion"].workflow.read_text()
    assert "node_name='Lens Undistort (AnyCalib)'" in text
    assert "node_type='LensUndistort'" in text
    for ref in config.tasks["lens_distortion"].publish.values():
        node, _, param = ref.partition(".")
        assert node == "End Flow"
        assert f"parameter_name='{param}'" in text, param


def test_output_padding_follows_the_plate(config: rb.Config, tmp_path: Path) -> None:
    assert rb.plate_padding("/p/a.%06d.exr") == 6
    assert rb.plate_padding("/p/a.######.exr") == 6
    assert rb.plate_padding("/p/a.001001.exr") == 6
    assert rb.plate_padding("/p/a.####.exr") == 4
    assert rb.plate_padding("/p/a.mov") is None
    plate = tmp_path / "plate" / "a.%06d.exr"
    ctx = _ctx(config, plate)
    assert rb.resolve_output(config.default_output, ctx, "denoise").endswith("SH010_denoise.######.exr")
    assert rb.resolve_output("out/x.#####.exr", ctx, "denoise").endswith("x.#####.exr")  # asked for: kept
    assert rb.resolve_output("out/x.%04d.exr", ctx, "denoise").endswith("x.%04d.exr")


def test_dry_run_plans_denoise_then_lens(tmp_path: Path, plate: Path, capsys: pytest.CaptureFixture[str]) -> None:
    csv_path = write_csv(tmp_path, f"shot,plate_path,tasks\nSH010,{plate},Lens distortion\n")
    assert rb.main([str(csv_path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Denoise -> Lens distortion\n" in out
    assert str(plate.parent.parent / "prep" / "lens_distortion" / "v001" / "SH010_lens_distortion.####.exr") in out


def test_engine_env_enables_mps_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTORCH_ENABLE_MPS_FALLBACK", raising=False)
    assert rb.engine_env()["PYTORCH_ENABLE_MPS_FALLBACK"] == "1"


def test_engine_env_keeps_existing_mps_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTORCH_ENABLE_MPS_FALLBACK", "0")
    assert rb.engine_env()["PYTORCH_ENABLE_MPS_FALLBACK"] == "0"


def test_engine_env_takes_cloud_key_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key_file = tmp_path / "griptape_cloud_key"
    key_file.write_text("gt-test-not-a-real-key\n")
    monkeypatch.setattr(rb, "CLOUD_KEY_FILE", key_file)
    monkeypatch.delenv("GT_CLOUD_API_KEY", raising=False)
    assert rb.engine_env()["GT_CLOUD_API_KEY"] == "gt-test-not-a-real-key"
    monkeypatch.setenv("GT_CLOUD_API_KEY", "gt-from-env")
    assert rb.engine_env()["GT_CLOUD_API_KEY"] == "gt-from-env"  # an explicit environment variable wins


def test_engine_env_without_cloud_key_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rb, "CLOUD_KEY_FILE", tmp_path / "missing")
    monkeypatch.delenv("GT_CLOUD_API_KEY", raising=False)
    assert "GT_CLOUD_API_KEY" not in rb.engine_env()  # the engine falls back to its own .env as before


def test_harness_uses_system_certificates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    fake = type(sys)("truststore")
    fake.inject_into_ssl = lambda: calls.append(1)
    monkeypatch.setitem(sys.modules, "truststore", fake)
    monkeypatch.delenv("GTN_BATCH_NO_TRUSTSTORE", raising=False)
    assert harness.use_system_certificates() is True and calls == [1]
    monkeypatch.setenv("GTN_BATCH_NO_TRUSTSTORE", "1")
    assert harness.use_system_certificates() is False and calls == [1]
    monkeypatch.delenv("GTN_BATCH_NO_TRUSTSTORE")
    monkeypatch.setitem(sys.modules, "truststore", None)  # not installed
    assert harness.use_system_certificates() is False


def test_published_values_that_are_not_files(config: rb.Config, tmp_path: Path) -> None:
    """Cleanup publishes object names and a 'missing' list beside its files: only paths are checked on disk."""
    task = config.tasks["cleanup"]
    exr = tmp_path / "v004" / "SH_cleanup.####.exr"
    exr.parent.mkdir()
    (exr.parent / "SH_cleanup.1001.exr").write_bytes(b"x")
    nk = exr.parent / "SH_cleanup.nk"
    nk.write_text("Root {}")
    out = {
        "End Flow": {"output_path": str(exr), "nuke_script": str(nk), "elements": "buoy_left,buoy_right", "missing": ""}
    }
    status, message, pub = rb.collect_published(task, out, 0)
    assert (status, message) == ("ok", "")
    assert pub == {"cleanup_exr": str(exr), "cleanup_nuke_script": str(nk), "cleanup_elements": "buoy_left,buoy_right"}
    # a file path that wasn't written this run still fails
    status, message, _ = rb.collect_published(task, out, 4_000_000_000)
    assert status == "failed" and "no files were written" in message
    # the main output is still required
    out["End Flow"]["output_path"] = ""
    assert rb.collect_published(task, out, 0)[0] == "failed"


def test_failure_without_details_reports_the_node_error() -> None:
    import logging

    errors = harness._ErrorLog()
    log = logging.getLogger("griptape_nodes.test_harness")
    log.addHandler(errors)
    try:
        log.error("Cleanup Brief Check: The agent found nothing to remove in the notes.")
        log.warning("not an error")
    finally:
        log.removeHandler(errors)
    assert harness._details("[FAILED]\nNo details supplied by flow", errors) == (
        "Cleanup Brief Check: The agent found nothing to remove in the notes."
    )
    assert harness._details("[FAILED]\nMerge failed: disk full", errors) == "[FAILED]\nMerge failed: disk full"
    assert harness._details("", harness._ErrorLog()) == "failed"


def _fake_runs(monkeypatch, tmp_path, stages):
    calls: list[tuple[str, dict]] = []

    def tool(_lib, cmd, *args, log):
        calls.append((cmd, {"args": args}))
        if cmd == "plan":
            return {"stages": stages, "lines": {n: f"{n}: x | remove it" for s in stages for n in s}}
        if cmd == "stage-look":
            return {"look": str(tmp_path / "s1look.####.exr")}
        return {"replace_exr": args[0], "replace_nuke_script": "/x.nk", "replace_elements": "a,b"}

    def task_run(task, ctx, *_a):
        calls.append((task.id, {"plate": ctx["plate"], "output": ctx["output"], "notes": ctx.get("task_description")}))
        out = ctx["output"]
        if task.id.endswith("_look"):
            return rb.Result(ctx["shot"], task.id, "ok", output=out)
        ctx["replace_missing"] = "c" if task.id.endswith("stage2") else ""
        return rb.Result(ctx["shot"], task.id, "ok", output=out)

    monkeypatch.setattr(rb, "library_python", lambda: "/lib/python")
    monkeypatch.setattr(rb, "chain_tool", tool)
    monkeypatch.setattr(rb, "run_task", task_run)
    return calls


def test_chained_replace_runs_stages_then_combines(config, monkeypatch, tmp_path):
    calls = _fake_runs(monkeypatch, tmp_path, [["a"], ["b"]])
    out = str(tmp_path / "replace" / "v005" / "sh_replace.####.exr")
    ctx = {"shot": "sh", "plate": "/look/v007/look.####.exr", "output": out, "task_description": "notes"}
    (tmp_path / "logs").mkdir()
    res = rb.run_chained(config.tasks["replace"], ctx, config, "py", tmp_path, None, None)
    assert res.status == "ok"
    assert res.output == out
    saved = Path(out).with_name("sh_replace_workflow.py")
    assert saved.read_bytes() == config.tasks["replace"].workflow.read_bytes() and f"workflow={saved}" in res.files
    steps = [c[0] for c in calls]
    assert steps == ["plan", "stage-look", "replace_stage1", "replace_stage2_look", "replace_stage2", "combine"]
    look2 = calls[3][1]
    assert look2["plate"].endswith("_chain/stage1/sh_replace.####.exr")  # made on stage 1's result
    assert look2["notes"] == "b: x | remove it"
    assert calls[4][1]["plate"] == look2["output"]
    assert ctx["replace_missing"] == "c"
    assert calls[5][1]["args"][2:] == (calls[2][1]["output"], calls[4][1]["output"])


def test_replace_without_overlap_runs_once(config, monkeypatch, tmp_path):
    calls = _fake_runs(monkeypatch, tmp_path, [["a", "b"]])
    ctx = {"shot": "sh", "plate": "/look.####.exr", "output": str(tmp_path / "o.####.exr")}
    (tmp_path / "logs").mkdir()
    rb.run_chained(config.tasks["replace"], ctx, config, "py", tmp_path, None, None)
    assert [c[0] for c in calls] == ["plan", "replace"]
