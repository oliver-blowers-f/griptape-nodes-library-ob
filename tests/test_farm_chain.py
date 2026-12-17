"""batch/farm_chain.py: task order, plate hand-off, stop on failure, comp elements (run_batch mocked)."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402


def _spec(tmp_path: Path, tasks: list[str]) -> dict:
    return {
        "shot": "sh010", "show_dir": str(tmp_path / "show"), "plate": "/plates/sh010.####.exr",
        "colourspace": "ACEScg", "first_frame": 1001, "last_frame": 1024, "pool": "cpu",
        "output_template": str(tmp_path / "show/work/{shot}/{task}/v###/{shot}_{task}.####.exr"),
        "tasks": [{"task": t, "description": f"do {t}"} for t in tasks], "brief": "b",
    }


class FakeBatch:
    """Stands in for run_batch: records each call's CSV row, answers ok (or failed for `fail`)."""

    def __init__(self, fail: str = ""):
        self.calls: list[tuple[str, dict, list]] = []
        self.fail = fail

    def __call__(self, csv_path, runs, tid, tasks_file, extra):
        with open(csv_path, newline="") as f:
            row = next(csv.DictReader(f))
        self.calls.append((tid, row, extra))
        status = "failed" if tid == self.fail else "ok"
        out = f"/out/{tid}.####.exr" if status == "ok" else ""
        return 0, [{"task": tid, "status": status, "output": out, "log": f"/logs/{tid}.log",
                    "message": "boom" if status == "failed" else ""}], Path(runs)


def test_order_and_plate_handoff(tmp_path):
    fake = FakeBatch()
    rep = fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "cleanup"]), runner=fake, cost=lambda log: None)
    assert [c[0] for c in fake.calls] == ["denoise", "lens_distortion", "cleanup"]
    assert fake.calls[0][1]["plate_path"] == "/plates/sh010.####.exr"
    assert fake.calls[1][1]["plate_path"] == "/out/denoise.####.exr"
    assert fake.calls[2][1]["plate_path"] == "/out/lens_distortion.####.exr"
    row = fake.calls[2][1]
    assert row["task_description"] == "do cleanup" and row["colourspace"] == "ACEScg"
    assert row["first_frame"] == "1001" and row["last_frame"] == "1024" and row["tasks"] == "cleanup"
    assert row["cleanup_output"].endswith("work/{shot}/{task}/v###/{shot}_{task}.####.exr")
    assert rep["ok"] is True
    saved = json.loads(Path(rep["report"]).read_text())
    assert [t["status"] for t in saved["tasks"]] == ["ok", "ok", "ok"]
    assert Path(rep["report"]).parent == tmp_path / "show/supervisor/chain"


def test_stops_at_first_failure(tmp_path):
    fake = FakeBatch(fail="lens_distortion")
    rep = fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "cleanup", "comp"]), runner=fake,
                       cost=lambda log: None)
    assert [c[0] for c in fake.calls] == ["denoise", "lens_distortion"]
    assert rep["ok"] is False and rep["stopped_at"] == "lens_distortion"
    assert rep["tasks"][1]["message"] == "boom" and [t["status"] for t in rep["tasks"][2:]] == ["blocked", "blocked"]


def test_what_does_not_need_the_failed_task_still_runs(tmp_path):
    fake = FakeBatch(fail="cleanup_look")
    rep = fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "cleanup_look", "cleanup_paint", "replace_look", "replace", "comp"]),
                       runner=fake, cost=lambda log: None)
    assert [c[0] for c in fake.calls] == ["denoise", "lens_distortion", "cleanup_look", "replace_look", "replace"]
    by = {t["task"]: t for t in rep["tasks"]}
    assert by["cleanup_paint"]["blocked_by"] == by["comp"]["blocked_by"] == "cleanup_look"
    assert rep["ok"] is False and rep["status"] == "stopped" and rep["stopped_at"] == "cleanup_look"


def test_an_agent_built_task_waits_for_every_failed_one_also_after_an_approval(tmp_path):
    spec = _spec(tmp_path, ["night_grade"])
    spec.update(failed=["cleanup_look"])
    spec["tasks"][0]["entry"] = {"workflow": "x.py"}
    fake = FakeBatch()
    assert fc.run_chain(spec, runner=fake, cost=lambda log: None)["tasks"][0]["status"] == "blocked" and not fake.calls


def test_a_step_that_never_started_still_reaches_flow(tmp_path):
    sent = []
    rep = fc.run_chain(_spec(tmp_path, ["denoise"]), runner=lambda *a: (1, [], None), cost=lambda log: None, flow_config=str(tmp_path / "none.json"),
                       reporter=lambda cfg, shot, entry, **k: sent.append(entry) or {"ok": True})
    assert json.loads((Path(sent[0]["run_dir"]) / "results.json").read_text())[0]["status"] == "failed" and rep["status"] == "stopped"


def test_comp_gets_elements_in_merge_order(tmp_path):
    fake = FakeBatch()
    fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "replace_look", "replace", "cleanup", "comp"]),
                 runner=fake, cost=lambda log: None)
    calls = {c[0]: c[1] for c in fake.calls}
    # element tasks don't become the next task's plate; replace takes replace_look's output
    assert calls["replace_look"]["plate_path"] == "/out/lens_distortion.####.exr"
    assert calls["replace"]["plate_path"] == "/out/replace_look.####.exr"
    assert calls["cleanup"]["plate_path"] == "/out/replace_look.####.exr"
    comp = calls["comp"]
    assert comp["upstream_outputs"] == "/out/cleanup.####.exr;/out/replace.####.exr"  # cleanup first, replace on top
    assert comp["plate_path"] == "/out/cleanup.####.exr"  # flow_bridge: plate = first element


def test_comp_without_elements_takes_previous_plate(tmp_path):
    fake = FakeBatch()
    fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "comp"]), runner=fake, cost=lambda log: None)
    comp = fake.calls[-1][1]
    assert comp["upstream_outputs"] == "" and comp["plate_path"] == "/out/lens_distortion.####.exr"


def test_runner_missing_results_counts_as_failure(tmp_path):
    rep = fc.run_chain(_spec(tmp_path, ["denoise", "comp"]), runner=lambda *a: (2, [], None), cost=lambda log: None)
    assert rep["ok"] is False and rep["stopped_at"] == "denoise"
    assert "exit 2" in rep["tasks"][0]["message"]


def test_cost_recorded_per_task(tmp_path):
    fake = FakeBatch()
    rep = fc.run_chain(_spec(tmp_path, ["denoise"]), runner=fake, cost=lambda log: {"usd": 0.5, "log": log})
    assert rep["tasks"][0]["cost"] == {"usd": 0.5, "log": "/logs/denoise.log"}


def test_cost_none_without_log(tmp_path):
    assert fc.task_cost("") is None
    log = tmp_path / "x.log"
    log.write_text("nothing paid here\n")
    assert fc.task_cost(str(log)) is None


def test_dry_run_plans_first_task_and_stops(tmp_path):
    seen = []

    def dry(csv_path, runs, tid, tasks_file, extra):
        seen.append((tid, extra))
        return 0, [], None  # run_batch --dry-run writes no results.json

    rep = fc.run_chain(_spec(tmp_path, ["denoise", "comp"]), extra=["--dry-run"], runner=dry, cost=lambda log: None)
    assert seen == [("denoise", ["--dry-run"])]
    assert rep["tasks"][0]["status"] == "planned" and rep["stopped_at"] == "denoise" and rep["ok"] is False


def test_spec_paths_mapped_on_worker(tmp_path, monkeypatch):
    share = tmp_path / "share"
    monkeypatch.setenv("FARM_PATH_MAP", f"/mnt/studio={share}")
    spec = _spec(tmp_path, ["denoise"])
    spec.update(show_dir="/mnt/studio/shows/s", plate="/mnt/studio/shows/s/publish/p.####.exr",
                output_template="/mnt/studio/shows/s/work/{shot}/{task}/v###/{shot}_{task}.####.exr")
    fake = FakeBatch()
    rep = fc.run_chain(spec, runner=fake, cost=lambda log: None)
    row = fake.calls[0][1]
    assert row["plate_path"] == f"{share}/shows/s/publish/p.####.exr"
    assert row["denoise_output"].startswith(f"{share}/shows/s/work/")
    assert rep["report"].startswith(f"{share}/shows/s/supervisor/chain/")


def test_cleanup_paint_takes_look_output_and_feeds_comp(tmp_path):
    fake = FakeBatch()
    fc.run_chain(_spec(tmp_path, ["denoise", "lens_distortion", "cleanup_look", "cleanup_paint", "comp"]),
                 runner=fake, cost=lambda log: None)
    calls = {c[0]: c[1] for c in fake.calls}
    assert calls["cleanup_look"]["plate_path"] == "/out/lens_distortion.####.exr"
    assert calls["cleanup_paint"]["plate_path"] == "/out/cleanup_look.####.exr"  # as replace_look -> replace
    assert calls["comp"]["upstream_outputs"] == "/out/cleanup_paint.####.exr"
    assert calls["comp"]["plate_path"] == "/out/cleanup_paint.####.exr"


def test_flow_reported_per_finished_task(tmp_path):
    fake = FakeBatch(fail="cleanup_paint")
    sent = []

    def reporter(cfg, shot, entry, flow_task="", remark=""):
        sent.append((cfg, shot, entry["task"], entry["status"], entry["run_dir"], entry["csv"]))
        return {"ok": True, "outcome": "done" if entry["status"] == "ok" else "failed"}

    spec = _spec(tmp_path, ["denoise", "cleanup_look", "cleanup_paint", "comp"])
    spec["flow"] = "/cfg/flow_config.json"
    rep = fc.run_chain(spec, runner=fake, cost=lambda log: None, reporter=reporter)
    assert [(s[2], s[3]) for s in sent] == [("denoise", "ok"), ("cleanup_look", "ok"), ("cleanup_paint", "failed")]
    assert all(s[0] == "/cfg/flow_config.json" and s[1] == "sh010" for s in sent)
    assert rep["tasks"][2]["flow"]["outcome"] == "failed" and rep["stopped_at"] == "cleanup_paint"


def test_flow_unreachable_does_not_stop_chain(tmp_path):
    fake = FakeBatch()
    spec = _spec(tmp_path, ["denoise", "comp"])
    rep = fc.run_chain(spec, runner=fake, cost=lambda log: None, flow_config="/cfg.json",
                       reporter=lambda *a, **k: {"ok": False, "error": "URLError: down"})
    assert rep["ok"] is True and [t["task"] for t in rep["tasks"]] == ["denoise", "comp"]
    assert rep["tasks"][0]["flow"]["error"] == "URLError: down"


def test_no_flow_without_config(tmp_path):
    called = []
    fc.run_chain(_spec(tmp_path, ["denoise"]), runner=FakeBatch(), cost=lambda log: None,
                 reporter=lambda *a, **k: called.append(a) or {"ok": True})
    assert called == []


def test_flow_report_skips_without_flow_python(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOW_PYTHON", str(tmp_path / "nope"))
    monkeypatch.setenv("HOME", str(tmp_path))
    out = fc.flow_report("/cfg.json", "sh010", {"task": "denoise", "run_dir": "/r", "csv": "/c"})
    assert out["ok"] is False and "no Flow Python" in out["skipped"]


def test_a_rerun_reads_its_own_result_not_an_older_folder_that_sorts_later(tmp_path, monkeypatch):
    runs = tmp_path / "runs"

    def folder(name, output):
        (runs / name).mkdir(parents=True)
        (runs / name / "results.json").write_text(json.dumps([{"task": "gen", "output": output}]))

    folder("03_gen_20260101_000000", "old")
    made = {"01_gen_20260102_000000": "new"}
    monkeypatch.setattr(fc.subprocess, "run", lambda cmd: ([folder(*m) for m in made.items()], type("P", (), {"returncode": 0}))[1])
    _, rows, run_dir = fc.run_batch(tmp_path / "01_gen.csv", runs, "gen", tmp_path / "t.json", [])
    assert rows[0]["output"] == "new" and run_dir.name.startswith("01_gen")
    made.clear()  # it crashed before writing anything: never the older result
    assert fc.run_batch(tmp_path / "01_gen.csv", runs, "gen", tmp_path / "t.json", [])[1:] == ([], None)
