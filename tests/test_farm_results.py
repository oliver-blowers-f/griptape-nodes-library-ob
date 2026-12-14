"""Farm results coming back to the submitter: meta, results serialisation, watcher matching and delivery."""

import json
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from ob_tools.publishers import farm, farm_results as fr


# ------------------------------------------------------------------ meta
def test_submitter_host():
    assert fr.submitter_host({"CSSTUDIO_HOST": "x"}) == "x"
    assert fr.submitter_host({}, platform="darwin") == "mac"
    assert fr.submitter_host({"HOSTNAME": "artist.local"}, platform="linux") == "artist"


def test_job_meta_has_everything():
    m = fr.job_meta("wf", "/mnt/studio/work/super/griptape/wf.py", "super")
    assert m["submitter_host"] == "super" and m["workflow_file"].endswith("wf.py")
    assert m["workflow_name"] == "wf" and len(m["submit_id"]) == 12
    assert fr.job_meta("a", "b", "c")["submit_id"] != m["submit_id"]


def test_publisher_records_meta(tmp_path):
    (tmp_path / "queue" / "pending").mkdir(parents=True)
    seen = {}

    def submit_workflow(wf, **kw):
        seen.update(kw)
        return {"id": "J", "name": kw["name"], "pool": kw["pool"]}

    farm.submit("hello", "/mnt/studio/work/artist/griptape/hello.py", {},
                env={"FARM_ROOT": str(tmp_path), "CSSTUDIO_HOST": "artist"},
                farmq=types.SimpleNamespace(submit_workflow=submit_workflow))
    assert seen["meta"]["submitter_host"] == "artist"
    assert seen["meta"]["workflow_file"] == "/mnt/studio/work/artist/griptape/hello.py"
    assert seen["meta"]["submit_id"]


def test_saved_copy_path():
    assert fr.saved_copy_path("/mnt/studio/work/super/griptape/sub/a.py", "J1", "super") == \
        "/mnt/studio/work/super/griptape/sub/a_farm_J1.py"
    assert fr.saved_copy_path("/mnt/studio/publish/a.py", "J1", "artist") == \
        "/mnt/studio/work/artist/griptape/a_farm_J1.py"
    assert fr.saved_copy_path("/x/a.py", "J1", None) == "/x/a_farm_J1.py"


# ------------------------------------------------------------------ results serialisation
def _encode(v):
    if isinstance(v, set):
        return False, "set has no plain-data form"
    return True, {"$type": "x:Y", "v": v} if isinstance(v, tuple) else v


def test_serialise_nodes_skips_control_and_notes_unencodable():
    nodes = [{"name": "Gen", "type": "Gen", "state": "RESOLVED",
              "outputs": {"image": (("a",), "ImageUrlArtifact"), "exec_out": ("x", "parameter_controlflow"),
                          "bad": ({1}, "any"), "none": (None, "str"), "n": (3, "int")}}]
    doc = fr.serialise_nodes(nodes, _encode, repr)
    out = doc["Gen"]["outputs"]
    assert set(out) == {"image", "bad", "n"}
    assert out["image"]["value"] == {"$type": "x:Y", "v": ("a",)} and out["n"]["value"] == 3
    assert "skipped" in out["bad"] and "value" not in out["bad"]
    assert doc["Gen"]["state"] == "RESOLVED"
    json.dumps(fr.results_doc("J", {"submit_id": "s"}, "/w.py", {"Gen": {"outputs": {"n": out["n"]}}}))


def test_results_doc_and_write(tmp_path):
    doc = fr.results_doc("J", {"submitter_host": "super", "submit_id": "s", "workflow_name": "w"}, "/w.py", {},
                         saved_copy="/c.py", copy_error=None)
    assert doc["version"] == 1 and doc["submitter_host"] == "super" and doc["saved_copy"] == "/c.py"
    p = tmp_path / "results" / "J.json"
    fr.write_json(p, doc)
    assert json.loads(p.read_text())["job_id"] == "J"


# ------------------------------------------------------------------ watcher matching / state
def _job(root, state, jid, host="super", sid=None, ended=None, **extra):
    d = root / "queue" / state
    d.mkdir(parents=True, exist_ok=True)
    ended = ended or datetime.now(timezone.utc).isoformat(timespec="seconds")
    job = {"id": jid, "name": jid, "ended": ended, "created": ended,
           "meta": {"submitter_host": host, "submit_id": sid or f"s{jid}",
                    "workflow_file": "/mnt/studio/work/super/griptape/w.py"}, **extra}
    (d / f"{jid}.json").write_text(json.dumps(job))
    return job


def test_pending_deliveries_filters(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    _job(tmp_path, "done", "A")
    _job(tmp_path, "failed", "B")
    _job(tmp_path, "done", "C", host="artist")
    _job(tmp_path, "done", "D", ended=old)
    _job(tmp_path, "running", "E")
    _job(tmp_path, "done", "F", sid="seen")
    (tmp_path / "queue" / "done" / "G.json").write_text(json.dumps({"id": "G", "meta": {}}))  # pre-feature job
    got = fr.pending_deliveries(tmp_path, "super", {"seen": {}})
    assert sorted(j["id"] for _, j in got) == ["A", "B"]
    assert dict((j["id"], s) for s, j in got) == {"A": "done", "B": "failed"}


def test_delivery_state_roundtrip(tmp_path):
    p = tmp_path / "s" / "d.json"
    st = fr.DeliveryState(p)
    assert "x" not in st
    st.mark("x", "J", "applied")
    assert "x" in fr.DeliveryState(p) and fr.DeliveryState(p).data["x"]["status"] == "applied"
    (tmp_path / "bad.json").write_text("{nope")
    assert fr.DeliveryState(tmp_path / "bad.json").data == {}


def test_same_workflow_and_local_path(monkeypatch, tmp_path):
    assert fr.same_workflow("/mnt/studio/work/super/griptape/w.py", "/mnt/studio/work/super/griptape/w.py")
    assert not fr.same_workflow("/mnt/studio/work/super/griptape/x.py", "/mnt/studio/work/super/griptape/w.py")
    assert fr.same_workflow("/Users/me/CSStudio/share/work/mac/griptape/w.py",
                            "/mnt/studio/work/mac/griptape/w.py", home="/Users/me")
    assert not fr.same_workflow(None, "/a")
    monkeypatch.setattr(farm, "STUDIO_ROOT", str(tmp_path / "no-studio"))
    assert fr.local_path(f"{tmp_path}/no-studio/x/y.json", home="/Users/me") == "/Users/me/CSStudio/share/x/y.json"


def test_plan_values():
    results = {"nodes": {"A": {"outputs": {"o": {"value": 1}, "s": {"skipped": "x"}}},
                         "B": {"outputs": {"o": {"value": 2}}},
                         "C": {"outputs": {"s": {"skipped": "x"}}}}}
    plan, missing = fr.plan_values(results, lambda n: n == "A")
    assert plan == {"A": {"o": 1}} and missing == ["B"]


def test_notify_argv():
    have = lambda name: f"/usr/bin/{name}"  # noqa: E731
    a = fr.notify_argv("T", "B", "Open saved copy", platform="linux", which=have)
    assert a[0] == "notify-send" and "open=Open saved copy" in a and "-w" in a
    assert fr.action_chosen(a, 0, "open\n", "Open saved copy")
    assert not fr.action_chosen(a, 0, "", "Open saved copy")
    z = fr.notify_argv("T", "B", "Open", platform="linux", which=lambda n: "/usr/bin/zenity" if n == "zenity" else None)
    assert z[0] == "zenity" and fr.action_chosen(z, 0, "", "Open") and not fr.action_chosen(z, 1, "", "Open")
    m = fr.notify_argv('T"x', "B", "Open", platform="darwin")
    assert m[0] == "osascript" and '\\"' in m[2] and fr.action_chosen(m, 0, "Open\n", "Open")
    assert fr.notify_argv("T", "B", None, platform="linux", which=lambda n: None) is None


# ------------------------------------------------------------------ watcher delivery (engine faked)
@pytest.fixture
def watcher(tmp_path, monkeypatch):
    from ob_tools import farm_watcher as fw

    w = fw.FarmWatcher(tmp_path, "super", loop=None, state_path=str(tmp_path / "state.json"))
    w.notes = []
    monkeypatch.setattr(w, "notify", lambda title, body, copy=None: w.notes.append((title, body, copy)))
    w.engine_calls = []

    def run_on_engine(coro, timeout=60):
        name = coro.__qualname__
        coro.close()
        w.engine_calls.append(name)
        if name == "apply_results":
            return w.apply_outcome
        return None

    monkeypatch.setattr(w, "run_on_engine", run_on_engine)
    w.apply_outcome = {"status": "applied", "nodes": 2, "workflow": "/w.py"}
    return w


def _results(root, jid):
    fr.write_json(root / "results" / f"{jid}.json",
                  {"nodes": {"A": {"outputs": {"o": {"value": 1}}}}, "saved_copy": "/mnt/studio/c.py"})


def test_watcher_applies_into_open_graph(watcher, tmp_path):
    _job(tmp_path, "done", "J1")
    _results(tmp_path, "J1")
    watcher.tick()
    assert "apply_results" in watcher.engine_calls
    assert watcher.state.data["sJ1"]["status"] == "applied"
    assert watcher.notes and "open graph" in watcher.notes[0][1] and watcher.notes[0][2] is None
    watcher.tick()  # delivered once
    assert len(watcher.notes) == 1


def test_watcher_notifies_with_copy_when_not_open(watcher, tmp_path):
    watcher.apply_outcome = {"status": "not_open"}
    _job(tmp_path, "done", "J2", saved_copy="/mnt/studio/work/super/griptape/w_farm_J2.py")
    _results(tmp_path, "J2")
    watcher.tick()
    assert watcher.state.data["sJ2"]["status"] == "notified"
    assert watcher.notes[0][2].endswith("w_farm_J2.py") and "isn't open" in watcher.notes[0][1]


def test_watcher_failed_job(watcher, tmp_path):
    _job(tmp_path, "failed", "J3", error="boom")
    watcher.tick()
    assert watcher.state.data["sJ3"]["status"] == "failed-notified"
    assert "failed" in watcher.notes[0][0] and "J3.log" in watcher.notes[0][1]
    assert watcher.engine_calls == []


def test_watcher_waits_for_results_then_gives_up(watcher, tmp_path):
    _job(tmp_path, "done", "J4")
    watcher.tick()
    assert "sJ4" not in watcher.state and not watcher.notes  # grace period: try again later
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    _job(tmp_path, "done", "J4", ended=old)
    watcher.tick()
    assert watcher.state.data["sJ4"]["status"] == "no-results"


def test_watcher_engine_error_falls_back_to_notification(watcher, tmp_path, monkeypatch):
    def boom(coro, timeout=60):
        coro.close()
        raise RuntimeError("engine event loop not running")

    monkeypatch.setattr(watcher, "run_on_engine", boom)
    _job(tmp_path, "done", "J5", saved_copy="/mnt/studio/c.py")
    _results(tmp_path, "J5")
    watcher.tick()
    assert watcher.state.data["sJ5"]["status"] == "notified" and watcher.notes[0][2].endswith("/c.py")


def test_start_needs_a_farm(tmp_path, monkeypatch):
    from ob_tools import farm_watcher as fw

    monkeypatch.setattr(fw, "_started", None)
    monkeypatch.setattr(farm, "STUDIO_ROOT", str(tmp_path / "x"))
    monkeypatch.setattr(farm, "MAC_SHARE", str(tmp_path / "y"))
    assert fw.start(env={"FARM_ROOT": str(tmp_path / "missing")}) is None
    assert fw.start(env={"OB_FARM_WATCHER": "0", "FARM_ROOT": str(tmp_path)}) is None
    assert fw._started is None
