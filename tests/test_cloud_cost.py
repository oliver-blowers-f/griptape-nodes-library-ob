"""List prices for generations that come back without a cost, read from the job's own log."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "batch"))

import cloud_cost as cc  # noqa: E402

from ob_tools.agents import draft  # noqa: E402


def _request(model: str, gid: str, payload: str = "", call: str = ":image-to-video") -> str:
    return (f"INFO Submitting generation request to https://cloud.griptape.ai/api/proxy/v2/models/{model}{call}\n"
            f"INFO Request payload:\n{payload}\n"
            f'INFO HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/{model}{call} "HTTP/1.1 201 Created"\n'
            f"INFO Submitted. generation_id={gid}\n")


def _cost(tmp_path: Path, text: str) -> cc.JobCost:
    log = tmp_path / "job.log"
    log.write_text(text)
    return cc.job_cost(log, key="k", fetch=lambda *a, **k: None)


def _ltx(duration: object, resolution: str) -> str:
    return '{\n  "prompt": "x",\n  "duration": %s,\n  "resolution": "%s",\n  "fps": 25\n}' % (duration, resolution)


@pytest.mark.parametrize("model,duration,size,usd", [
    ("ltx-2-3-pro", 8, "2560x1440", 1.28), ("ltx-2-3-fast", 6, "1920x1080", 0.36),
    ("ltx-2-5-pro", 6, "1920x1080", 1.02), ("ltx-2-5-fast", 10, "2160x3840", 3.0),
])
def test_ltx_video_is_priced_from_its_request(tmp_path, model, duration, size, usd):
    cost = _cost(tmp_path, _request(model, "aaaaaaaa-1", _ltx(duration, size)))
    assert cost.usd == pytest.approx(usd) and cost.unknown == 0 and "list price" in cost.summary()


def test_each_generation_uses_its_own_request(tmp_path):
    text = (_request("gemini-3-pro-image", "aaaaaaaa-1", call=":generate") + _request("ltx-2-3-pro", "bbbbbbbb-2", _ltx(8, "2560x1440"))
            + _request("ltx-2-3-pro", "cccccccc-3", _ltx(6, "1920x1080")))
    assert [g.estimate_usd for g in _cost(tmp_path, text).generations] == [0.134, 1.28, 0.48]


@pytest.mark.parametrize("payload", ["", _ltx('"auto"', "2560x1440"), _ltx(8, "999x111")])
def test_a_request_that_cant_be_read_stays_unknown(tmp_path, payload):
    # the second generation has nothing of its own to go by: the first one's size must not be used for it
    text = _request("ltx-2-3-pro", "aaaaaaaa-1", _ltx(8, "2560x1440")) + _request("ltx-2-3-pro", "bbbbbbbb-2", payload)
    cost = _cost(tmp_path, text)
    assert cost.unknown == 1 and cost.usd == pytest.approx(1.28)


def test_the_estimate_before_and_the_report_after_agree():
    n = draft.Node("V", "LTXImageToVideoGeneration", values={"model": "ltx-2-3-pro", "resolution": "2560x1440", "duration": 8})
    assert draft.price(n) == cc.ltx_price("ltx-2-3-pro", 8, "2560x1440") == 1.28


def test_hdr_is_priced_by_the_second_the_size_and_the_date():
    assert cc.hdr_price(8.4, 2560, 1440, "2026-12-15") == pytest.approx(3.36)
    assert cc.hdr_price(8.4, 1920, 1080, "2026-12-31") == pytest.approx(1.68)
    assert cc.hdr_price(8.4, 2560, 1440, "2027-01-01") == pytest.approx(6.72)
    assert cc.hdr_price(8.4, 8000, 4000, "2026-12-15") is None


def test_hdr_runs_are_priced_from_the_log(tmp_path):
    log = tmp_path / "l"
    log.write_text("clip_seconds=4.2\nclip_seconds=4.2\nclip_size=2560x1440\n" + "".join(
        f'HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/ltx-hdr-2:video-to-video-hdr "HTTP/1.1 201 Created"\nSubmitted. generation_id={g * 8}\n' for g in "ab"))
    got = cc.job_cost(log, key="k", fetch=lambda *a, **k: None, today="2026-12-15")
    assert got.usd == pytest.approx(3.36) and got.unknown == 0
