"""Results are made locally and copied to the share with checks; nothing empty counts as done."""

from __future__ import annotations

import errno
import json
import shutil
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import run_batch as rb  # noqa: E402
import stage  # noqa: E402

EXR = stage.EXR_MAGIC + b"x" * 300


def test_a_busy_share_is_tried_again_and_a_dead_one_keeps_the_local_file(tmp_path, monkeypatch):
    src, real, calls = tmp_path / "a.exr", shutil.copyfile, []
    src.write_bytes(EXR)

    def busy(a, b):
        calls.append(a)
        if len(calls) < 3:
            raise OSError(errno.EBUSY, "Resource busy")
        return real(a, b)

    monkeypatch.setattr(shutil, "copyfile", busy)
    stage.copy_file(src, tmp_path / "share" / "a.exr", wait=0)
    assert (tmp_path / "share" / "a.exr").read_bytes() == EXR and len(calls) == 3
    monkeypatch.setattr(shutil, "copyfile", lambda a, b: (_ for _ in ()).throw(OSError(errno.EBUSY, "Resource busy")))
    with pytest.raises(stage.StageError, match="finished files are in"):
        stage.copy_file(src, tmp_path / "share" / "b.exr", wait=0)
    assert src.is_file() and not (tmp_path / "share" / "b.exr").exists()


def test_a_short_copy_is_noticed(tmp_path, monkeypatch):
    src = tmp_path / "a.exr"
    src.write_bytes(EXR)
    monkeypatch.setattr(shutil, "copyfile", lambda a, b: b.write_bytes(b""))
    with pytest.raises(stage.StageError):
        stage.copy_file(src, tmp_path / "share" / "a.exr", wait=0)


def test_scripts_name_the_final_folder(tmp_path):
    local, final = tmp_path / "l", tmp_path / "f"
    local.mkdir()
    (local / "a.nk").write_text(f'Read {{\n file "{local}/a.0001.exr"\n}}\n')
    stage.deliver(local, final, wait=0)
    assert (final / "a.nk").read_text() == 'Read {\n file "a.0001.exr"\n}\n'


def _task(tmp_path, monkeypatch, frames, entry=None):
    """Run a fake engine that writes `frames` to the output it was given."""
    share = tmp_path / "share"
    wf = share / "work" / "w.py"
    wf.parent.mkdir(parents=True)
    wf.write_text("# the workflow")
    monkeypatch.setenv("CSSTUDIO_STAGE", str(tmp_path / "stage"))
    harness = tmp_path / "h.py"
    harness.write_text(f"""import json, sys, pathlib
j = json.load(open(sys.argv[1])); out = j['inputs']['S']['o']
assert 'stage' in out and 'stage' in j['workflow'], j
for i, b in enumerate({frames!r}):
    p = pathlib.Path(out.replace('####', f'{{1001 + i:04d}}')); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b)
json.dump({{'ok': True, 'output': {{'E': {{'p': out}}}}}}, open(j['result'], 'w'))
""")
    monkeypatch.setattr(rb, "HARNESS", harness)
    run = tmp_path / "run"
    (run / "logs").mkdir(parents=True)
    (run / "jobs").mkdir()
    out = str(share / "work" / "v001" / "s.####.exr")
    task = rb.Task("look", "Look", wf, inputs={"S": {"o": "{output}"}}, publish={"exr": "E.p"}, **(entry or {}))
    return rb.run_task(task, {"shot": "s", "output": out, "output_dir": str(share / "work" / "v001")}, sys.executable, run, None, None), out


def test_a_run_writes_locally_and_ends_on_the_share(tmp_path, monkeypatch):
    r, out = _task(tmp_path, monkeypatch, [EXR, EXR])
    assert r.status == "ok" and r.output == out, r.message
    assert len(stage.files_of(out)) == 2


def test_the_workflow_is_saved_beside_the_frames(tmp_path, monkeypatch):
    """Oliver, 16 Dec 2026: save the workflow.py when publishing. The publish copy takes the whole version folder."""
    r, out = _task(tmp_path, monkeypatch, [EXR])
    saved = Path(out).with_name("s_workflow.py")
    assert r.status == "ok" and saved.read_text() == "# the workflow" and f"workflow={saved}" in r.files


def test_a_run_is_ok_when_its_workflow_cannot_be_saved(tmp_path, monkeypatch):
    real = Path.write_bytes

    def full(self, data):
        if self.name.endswith("_workflow.py"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", full)
    r, out = _task(tmp_path, monkeypatch, [EXR])
    assert r.status == "ok" and r.output == out and "workflow wasn't saved" in r.message and "workflow=" not in r.files


def test_empty_frames_are_never_ok(tmp_path, monkeypatch):
    r, _ = _task(tmp_path, monkeypatch, [EXR, b""])
    assert r.status == "failed" and "empty" in r.message


def test_extra_frames_are_trimmed_to_the_edit(tmp_path, monkeypatch):
    r, out = _task(tmp_path, monkeypatch, [EXR] * 9, {"frames": 4})
    assert r.status == "ok" and [p.name[-8:-4] for p in stage.files_of(out)] == ["1001", "1002", "1003", "1004"]


def test_a_clip_that_is_too_short_fails(tmp_path, monkeypatch):
    r, _ = _task(tmp_path, monkeypatch, [EXR] * 3, {"frames": 4})
    assert r.status == "failed" and "3 frames" in r.message


def test_paid_results_of_a_failed_node_are_downloaded_again(tmp_path):
    import asyncio
    from types import SimpleNamespace as N

    import gtn_run_workflow as gw

    class Node:
        parameter_output_values = {"was_successful": False, "generation_id": "g1"}
        parameter_values: dict = {}

        async def _hosted_artifacts(self, gen):
            return [N(index=0, kind="archive", url="u")]

        def _artifact_request(self, a):
            return None, False

        async def _download_into_place(self, url, target, *, headers, follow_redirects):
            target.write_bytes(b"zip")

    class Fine(Node):
        parameter_output_values = {"was_successful": True, "generation_id": "g2"}

    class Broken(Node):
        async def _hosted_artifacts(self, gen):
            raise OSError("gone")

    got = asyncio.run(gw.salvage([Node(), Fine(), Broken(), object()], tmp_path / "s"))
    assert got == [str(tmp_path / "s" / "g1_0.zip")]


def test_a_workflow_from_the_share_is_copied_without_its_mac_flags(tmp_path, monkeypatch):
    """The share marks files 'archived'; macOS lets only root set that flag, so copying it stopped the job (test03_001_0050)."""
    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(rb.shutil, "copystat", refuse)
    res, out = _task(tmp_path, monkeypatch, [EXR])
    assert res.status == "ok", res.message


def test_a_job_that_cannot_start_says_why(tmp_path, monkeypatch):
    (tmp_path / "w.py").write_text("")
    (tmp_path / "p.1001.exr").write_text("x")
    (tmp_path / "t.json").write_text(json.dumps({"tasks": {"fix": {"label": "Fix", "workflow": str(tmp_path / "w.py")}}}))
    (tmp_path / "s.csv").write_text(f"shot,plate_path,tasks,fix_output\ns,{tmp_path}/p.####.exr,fix,{tmp_path}/o/v###/s.####.exr\n")

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted", "w.py")

    monkeypatch.setattr(rb, "run_task", refuse)
    monkeypatch.setattr(rb, "find_python", lambda p: sys.executable)
    assert rb.main([str(tmp_path / "s.csv"), "--tasks-file", str(tmp_path / "t.json"), "--runs-dir", str(tmp_path / "runs")]) == 1
    (row,) = json.loads(next((tmp_path / "runs").glob("*/results.json")).read_text())
    assert row["status"] == "failed" and "Operation not permitted" in row["message"]
