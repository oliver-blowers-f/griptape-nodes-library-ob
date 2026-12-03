"""SAM 3 wrapper: prompt clean-up, instance filtering, mask video round trip (no model needed)."""

from __future__ import annotations

import shutil
from types import SimpleNamespace

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from ob_tools.core import sam3  # noqa: E402
from ob_tools.core.cleanup import job as cj  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def test_text_prompt_drops_dino_dot_and_spaces() -> None:
    assert sam3.text_prompt("  left orange   buoy. ") == "left orange buoy"
    assert sam3.text_prompt("") == ""


class _FakeSession:
    pass


class _FakeProc:
    def __init__(self, per_frame: list[list[tuple[int, float, np.ndarray]]]) -> None:
        self.per_frame = per_frame
        self.prompt = ""

    def init_video_session(self, **_: object) -> _FakeSession:
        return _FakeSession()

    def add_text_prompt(self, session: _FakeSession, text: str) -> _FakeSession:
        self.prompt = text
        return session

    def postprocess_outputs(self, _session: _FakeSession, out: SimpleNamespace) -> dict:
        objs = self.per_frame[out.frame_idx]
        h, w = 4, 6
        return {
            "object_ids": torch.tensor([o for o, _, _ in objs], dtype=torch.int64),
            "scores": torch.tensor([s for _, s, _ in objs], dtype=torch.float32),
            "masks": torch.tensor(np.stack([m for _, _, m in objs]) if objs else np.zeros((0, h, w), bool)),
        }


class _FakeModel:
    def __init__(self, n: int) -> None:
        self.n = n

    def propagate_in_video_iterator(self, **_: object):  # noqa: ANN201
        for i in range(self.n):
            yield SimpleNamespace(frame_idx=i)


def _mask(x0: int, x1: int) -> np.ndarray:
    m = np.zeros((4, 6), bool)
    m[1:3, x0:x1] = True
    return m


def test_segment_video_keeps_confident_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = np.zeros((3, 4, 6, 3), np.uint8)
    per_frame = [
        [(1, 0.9, _mask(0, 2)), (2, 0.3, _mask(4, 6))],  # 2 is below the threshold
        [(1, 0.8, _mask(1, 3)), (3, 0.6, _mask(4, 6))],
        [],
    ]
    proc = _FakeProc(per_frame)
    monkeypatch.setattr(sam3, "load", lambda *a, **k: (_FakeModel(3), proc, "cpu"))
    seg = sam3.segment_video(frames, "buoys.", score_threshold=0.5)
    assert proc.prompt == "buoys"
    assert seg.object_ids == [1, 3]
    assert seg.instances == [1, 2, 0]
    assert seg.empty_frames == [2]
    assert seg.masks[0, 1, 0] and not seg.masks[0, 1, 5]
    assert seg.masks[1, 1, 5]
    assert "2 instance(s), on 2/3 frames" in seg.summary()

    best_only = sam3.segment_video(frames, "buoys", score_threshold=0.5, max_instances=1)
    assert best_only.object_ids == [1]
    assert not best_only.masks[1, 1, 5]


def test_segment_video_needs_a_prompt() -> None:
    with pytest.raises(sam3.Sam3Error, match="No prompt"):
        sam3.segment_video(np.zeros((1, 4, 6, 3), np.uint8), " . ")


def test_overlay_tints_only_the_mask() -> None:
    frame = np.full((4, 6, 3), 100, np.uint8)
    out = sam3.overlay(frame, _mask(0, 2))
    assert (out[0, 5] == 100).all()
    assert out[1, 0, 0] > 100 and out[1, 0, 1] < 100


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_mask_video_reads_back_for_cleanup_crop(tmp_path) -> None:  # noqa: ANN001
    masks = np.zeros((5, 64, 96), bool)
    masks[:, 16:48, 20:60] = True
    path = sam3.write_mask_video(FFMPEG, tmp_path / "m.mp4", masks, 24)
    back = cj.load_sam_masks(FFMPEG, [str(path)], (96, 64), 5)
    assert back.shape == (5, 64, 96)
    assert (back == masks).mean() > 0.99


def test_position_word_keeps_the_instance_on_that_side(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = np.zeros((2, 4, 6, 3), np.uint8)
    per_frame = [[(1, 0.9, _mask(0, 2)), (2, 0.85, _mask(4, 6))]] * 2
    proc = _FakeProc(per_frame)
    monkeypatch.setattr(sam3, "load", lambda *a, **k: (_FakeModel(2), proc, "cpu"))
    right = sam3.segment_video(frames, "right orange buoy")
    assert proc.prompt == "orange buoy"  # SAM 3 gets the plain concept; the position picks
    assert right.object_ids == [2]
    assert "kept the rightmost one" in right.summary()
    sam3.segment_video(frames, "right orange buoy", by_position=False)
    assert proc.prompt == "right orange buoy"
    assert sam3.without_position("Right rope") == "rope"
    assert sam3.without_position("left") == "left"
    left = sam3.segment_video(frames, "left orange buoy")
    assert left.object_ids == [1]
    both = sam3.segment_video(frames, "orange buoys")
    assert both.object_ids == [1, 2]
    assert sam3.position_word("thin rope tied to the left buoy") == "left"
    assert sam3.position_word("white marker") == ""


def test_low_scores_fall_back_to_the_second_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = np.zeros((2, 4, 6, 3), np.uint8)
    per_frame = [[(1, 0.4, _mask(0, 2))], [(1, 0.2, _mask(0, 2))]]
    monkeypatch.setattr(sam3, "load", lambda *a, **k: (_FakeModel(2), _FakeProc(per_frame), "cpu"))
    seg = sam3.segment_video(frames, "rope", score_threshold=0.5, fallback_threshold=0.3)
    assert seg.object_ids == [1]
    assert seg.instances == [1, 0]  # frame 1 scored under the fallback too
    assert "nothing scored 0.50" in seg.summary()
    none = sam3.segment_video(frames, "rope", score_threshold=0.5, fallback_threshold=0.5)
    assert none.object_ids == []


def _blob(m: np.ndarray, y: int, x: int, size: int = 2) -> None:
    m[y : y + size, x : x + size] = True


def test_despeckle_drops_flickering_specks_but_keeps_thin_and_tracked_parts() -> None:
    n, h, w = 9, 60, 80
    masks = np.zeros((n, h, w), bool)
    masks[:, 20:40, 30:50] = True  # the object
    masks[:, 30, 52:70] = True  # a 1 px rope, 2 px from the object: an open would erase it
    _blob(masks[4], 5, 5)  # a speck on one frame only, far away
    masks[2:7, 10:14, 70:74] = True  # small but tracked steadily over 5 frames
    masks[3:5, 40:50, 0:2] = True  # a sliver at the left edge for 2 frames
    masks[0:4, 56:60, 30:50] = True  # a part leaving at the bottom edge: deep for 2 frames,
    masks[0:2, 50:56, 30:50] = True  # then a sliver in the edge band on frames 2-3

    out, removed = sam3.despeckle(masks, keep_within=4, persist=1, edge=4)
    assert not out[4, 5:7, 5:7].any()  # the one-frame speck is gone
    assert not out[3:5, 40:50, 0:2].any()  # the edge sliver is gone
    assert removed == 3
    assert out[:, 30, 52:70].all()  # the rope stays
    assert out[2:7, 10:14, 70:74].all()  # the tracked part stays
    assert out[0:4, 56:60, 30:50].all()  # the part leaving the frame stays
    assert (out[:, 20:40, 30:50]).all()
    same, none = sam3.despeckle(np.zeros((2, 8, 8), bool))
    assert none == 0 and not same.any()
