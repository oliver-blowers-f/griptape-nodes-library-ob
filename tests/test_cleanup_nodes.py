"""Cleanup nodes run end to end without the engine: Prep -> (fake SAM) Crop -> (fake edit) Element -> Merge."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_cleanup_job import FFMPEG, FFPROBE, _fake_edit, _fake_sam, plate  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _run(node) -> dict:
    with patch("ob_tools.nodes.cleanup._ffmpeg", return_value=(FFMPEG, FFPROBE)):
        asyncio.run(node.aprocess())
    return node.parameter_output_values


def test_cleanup_nodes_end_to_end(tmp_path: Path, plate: str):  # noqa: F811
    from ob_tools.core.cleanup import job as cj
    from ob_tools.nodes.cleanup import CleanupCrop, CleanupElement, CleanupMerge, CleanupPrep

    prep = CleanupPrep("prep")
    prep.set_parameter_value("plate", plate)
    prep.set_parameter_value("task_description", "boom: boom mic\nmarker: tracking marker")
    prep.set_parameter_value("proxy_width", 160)
    prep.set_parameter_value("output_file", str(tmp_path / "out" / "sh010_cleanup.####.exr"))
    out = _run(prep)
    assert out["was_successful"], out.get("result_details")
    assert out["object_count"] == 2 and out["proxy_video"].value.endswith("proxy.mp4")
    job_path = out["job"]
    job = cj.load_job(job_path)

    for item in out["objects"]:
        crop = CleanupCrop("crop")
        crop.set_parameter_value("job", job_path)
        crop.set_parameter_value("item", item)
        crop.set_parameter_value("masks", [_fake_sam(job, item["name"], tmp_path / f"m_{item['name']}.mp4")])
        c = _run(crop)
        assert c["was_successful"], c.get("result_details")
        assert c["name"] == item["name"] and "Remove" in c["edit_prompt"]

        crop_info = cj._load_crop(job, item["name"])[0]
        el = CleanupElement("element")
        el.set_parameter_value("job", job_path)
        el.set_parameter_value("item", c["name"])
        el.set_parameter_value("edited_video", _fake_edit(job, crop_info, tmp_path / f"e_{item['name']}.mp4"))
        e = _run(el)
        assert e["was_successful"], e.get("result_details")

    merge = CleanupMerge("merge")
    merge.set_parameter_value("job", job_path)
    m = _run(merge)
    assert m["was_successful"], m.get("result_details")
    assert m["elements"] == "boom,marker" and m["missing"] == ""
    assert Path(m["nuke_script"]).is_file()


def test_prep_reports_bad_description(tmp_path: Path, plate: str):  # noqa: F811
    from ob_tools.nodes.cleanup import CleanupPrep

    prep = CleanupPrep("prep")
    prep.set_parameter_value("plate", plate)
    prep.set_parameter_value("task_description", " ; ")
    out = _run(prep)
    assert not out["was_successful"] and "lists nothing to remove" in out["result_details"]
