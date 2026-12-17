"""The farm worker keeps going when the shared drive doesn't answer for a moment."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("farmq", Path(__file__).resolve().parents[1] / "studio-sim" / "farmq" / "farmq.py")
farmq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(farmq)


def test_a_drive_hiccup_does_not_stop_the_worker(tmp_path, monkeypatch, capsys):
    answers = [BlockingIOError(35, "Resource temporarily unavailable"), ("p", {"id": "j", "name": "n"})]

    def claim(*a):
        x = answers.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    monkeypatch.setattr(farmq, "claim", claim)
    monkeypatch.setattr(farmq, "run_job", lambda *a: "done")
    farmq.worker_loop("gpu", "w", once=True, poll=0, root=tmp_path)
    assert "j -> done" in capsys.readouterr().out and not answers


def test_a_restarted_worker_never_repeats_a_job_that_used_its_attempts(tmp_path):
    for attempts in (1, 2):
        farmq.submit(["true"], pool="gpu", name=f"max{attempts}", attempts=attempts, root=tmp_path)
        farmq.claim("gpu", "mac", tmp_path)
    assert farmq.recover("mac", tmp_path) == 1
    where = {j["name"]: j["state"] for j in farmq.all_jobs(tmp_path)}
    assert where == {"max1": "failed", "max2": "pending"}
