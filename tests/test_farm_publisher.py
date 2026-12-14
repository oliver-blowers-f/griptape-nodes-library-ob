"""CS Studio Farm publish target: pure logic, no engine needed."""

import types

import pytest

from ob_tools.publishers import farm


def _farm_root(tmp_path):
    (tmp_path / "queue" / "pending").mkdir(parents=True)
    return tmp_path


def test_find_farm_root_env(tmp_path):
    root = _farm_root(tmp_path)
    assert farm.find_farm_root({"FARM_ROOT": str(root)}) in (root, farm.Path("/mnt/studio/_farm"))


def test_find_farm_root_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(farm, "STUDIO_ROOT", str(tmp_path / "nope"))
    monkeypatch.setattr(farm, "MAC_SHARE", str(tmp_path / "nope2"))
    assert farm.find_farm_root({"FARM_ROOT": str(tmp_path / "missing")}) is None


def test_studio_path():
    assert farm.studio_path("/mnt/studio/work/artist/griptape/a.py") == "/mnt/studio/work/artist/griptape/a.py"
    assert farm.studio_path("/Users/me/CSStudio/share/work/x.py", home="/Users/me") == "/mnt/studio/work/x.py"
    assert farm.studio_path("/Users/me/Documents/x.py", home="/Users/me") is None
    assert farm.studio_path("/mnt/studiox/a.py") is None


def test_options_defaults():
    f = {x["name"]: x for x in farm.options("my_wf")}
    assert f[farm.FIELD_POOL]["default_value"] == "cpu"
    assert f[farm.FIELD_POOL]["choices"] == ["cpu", "gpu"]
    assert f[farm.FIELD_NAME]["default_value"] == "my_wf"
    f = {x["name"]: x for x in farm.options("my_wf", {farm.FIELD_POOL: "gpu", farm.FIELD_NAME: "n"})}
    assert f[farm.FIELD_POOL]["default_value"] == "gpu" and f[farm.FIELD_NAME]["default_value"] == "n"


def test_submit_queues(tmp_path):
    root = _farm_root(tmp_path)
    calls = {}

    def submit_workflow(wf, **kw):
        calls.update(wf=wf, **kw)
        return {"id": "J1", "name": kw["name"], "pool": kw["pool"]}

    fq = types.SimpleNamespace(submit_workflow=submit_workflow)
    job = farm.submit("hello", "/mnt/studio/work/artist/griptape/hello.py",
                      {farm.FIELD_POOL: "gpu", farm.FIELD_NAME: " shot10 "}, env={"FARM_ROOT": str(root)}, farmq=fq)
    assert calls["wf"] == "/mnt/studio/work/artist/griptape/hello.py"
    assert calls["pool"] == "gpu" and calls["name"] == "shot10"
    assert "J1" in farm.success_message(job) and farm.WATCH_URL in farm.success_message(job)


def test_submit_defaults_and_real_farmq(tmp_path):
    root = _farm_root(tmp_path)
    if farm.find_farmq() is None:
        pytest.skip("farmq.py not present")
    job = farm.submit("hello", "/mnt/studio/w/hello.py", None, env={"FARM_ROOT": str(root)})
    assert job["pool"] == "cpu" and job["name"] == "hello"
    assert job["gtn_job"]["workflow"] == "/mnt/studio/w/hello.py"


def test_submit_rejects_local_path(tmp_path):
    root = _farm_root(tmp_path)
    with pytest.raises(ValueError, match="/mnt/studio/work/artist/griptape"):
        farm.submit("x", "/home/abc/x.py", {}, env={"FARM_ROOT": str(root), "HOSTNAME": "artist"},
                    farmq=object(), home="/home/abc")


def test_submit_rejects_bad_pool(tmp_path):
    with pytest.raises(ValueError, match="pool"):
        farm.submit("x", "/mnt/studio/x.py", {farm.FIELD_POOL: "tpu"}, env={"FARM_ROOT": str(tmp_path)},
                    farmq=object())
