import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "farmq"))
import farmq  # noqa: E402

PY = sys.executable


def states(root):
    return {j["id"]: j["state"] for j in farmq.all_jobs(root)}


def test_submit_and_run_ok(tmp_path):
    job = farmq.submit([PY, "-c", "print('hello farm')"], name="hello", root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"
    log = (tmp_path / "logs" / f"{job['id']}.log").read_text()
    assert "hello farm" in log


def test_failure_retries_once_then_fails(tmp_path):
    job = farmq.submit([PY, "-c", "import sys; sys.exit(3)"], root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"  # retry queued
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "failed"
    data = json.loads((tmp_path / "queue" / "failed" / f"{job['id']}.json").read_text())
    assert [h["rc"] for h in data["history"]] == [3, 3]


def test_pool_filter(tmp_path):
    job = farmq.submit([PY, "-c", "pass"], pool="gpu", root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"
    farmq.worker_loop("gpu", "mac", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"


def test_no_double_claim(tmp_path):
    ids = [farmq.submit([PY, "-c", "pass"], root=tmp_path)["id"] for _ in range(20)]
    got, lock = [], threading.Lock()

    def grab(name):
        while True:
            c = farmq.claim("cpu", name, tmp_path)
            if not c:
                return
            with lock:
                got.append(c[1]["id"])

    ts = [threading.Thread(target=grab, args=(f"w{i}",)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == sorted(ids)


def test_recover_and_requeue(tmp_path):
    job = farmq.submit([PY, "-c", "pass"], root=tmp_path)
    farmq.claim("cpu", "w1", tmp_path)
    assert farmq.recover("w1", tmp_path) == 1
    assert states(tmp_path)[job["id"]] == "pending"
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert farmq.requeue(job["id"], tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"


def test_page_renders(tmp_path):
    farmq.submit([PY, "-c", "pass"], name="<b>x</b>", meta={"flow_task": 5841}, root=tmp_path)
    page = farmq.render_page("Render farm", tmp_path)
    assert "&lt;b&gt;x&lt;/b&gt;" in page and "flow_task=5841" in page


def test_cli_submit_strips_separator(tmp_path, capsys):
    farmq.main(["--root", str(tmp_path), "submit", "--name", "cli", "--", PY, "-c", "pass"])
    jid = capsys.readouterr().out.strip()
    data = json.loads((tmp_path / "queue" / "pending" / f"{jid}.json").read_text())
    assert data["argv"][0] == PY
