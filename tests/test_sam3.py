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


class _PerPromptProc(_FakeProc):
    """A fake processor whose detections depend on the text prompt."""

    def __init__(self, by_prompt: dict[str, list[list[tuple[int, float, np.ndarray]]]]) -> None:
        super().__init__([])
        self.by_prompt = by_prompt
        self.asked: list[str] = []

    def add_text_prompt(self, session: _FakeSession, text: str) -> _FakeSession:
        self.asked.append(text)
        self.per_frame = self.by_prompt.get(text, [[]] * 2)
        return session


def test_segment_parts_adds_only_attached_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = np.zeros((2, 4, 6, 3), np.uint8)
    track = np.zeros((4, 6), bool)
    track[1:3, 1:3] = True
    block = np.zeros((4, 6), bool)
    block[1:3, 3] = True  # touches the track
    log = np.zeros((4, 6), bool)
    log[0, 5] = True  # a 'wooden block' match away from the track
    proc = _PerPromptProc({"track": [[(1, 0.9, track)]] * 2, "wooden block": [[(1, 0.9, block), (2, 0.9, log)]] * 2})
    monkeypatch.setattr(sam3, "load", lambda *a, **k: (_FakeModel(2), proc, "cpu"))

    seg = sam3.segment_parts(frames, "track + wooden block", near=1)
    assert proc.asked == ["track", "wooden block"]
    assert seg.masks[0, 1:3, 3].all() and not seg.masks[0, 0, 5]
    assert "'wooden block': added on 2/2 frames, left out 2 match(es)" in seg.summary()

    proc.asked.clear()
    single = sam3.segment_parts(frames, "track")  # one prompt: exactly segment_video
    assert proc.asked == ["track"]
    assert (single.masks == sam3.segment_video(frames, "track").masks).all()

    proc.asked.clear()
    lost = sam3.segment_parts(frames, "dolly + wooden block")  # main finds nothing: no mask at all
    assert proc.asked == ["dolly"] and not lost.object_ids and not lost.masks.any()
    assert sam3.prompt_parts(" metal track +  wooden block. + ") == ["metal track", "wooden block"]


def test_segment_parts_keeps_a_part_named_by_position_away_from_the_main(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = np.zeros((2, 4, 8, 3), np.uint8)
    left = np.zeros((4, 8), bool)
    left[:, 1] = True
    right = np.zeros((4, 8), bool)
    right[:, 6] = True  # the other rail: not touching the left one
    proc = _PerPromptProc({"rail": [[(1, 0.9, left), (2, 0.9, right)]] * 2})
    monkeypatch.setattr(sam3, "load", lambda *a, **k: (_FakeModel(2), proc, "cpu"))

    seg = sam3.segment_parts(frames, "rail left + rail right", near=1)
    assert seg.masks[:, :, 1].all() and seg.masks[:, :, 6].all()
    assert "'rail right': added on 2/2 frames" in seg.summary()
    assert "left out" not in seg.summary()


def test_refine_box_pads_and_skips_big_objects():
    m = np.zeros((3, 100, 200), bool)
    m[:, 40:50, 90:110] = True
    x0, y0, x1, y1 = sam3.refine_box(m, min_side=8)
    assert x0 <= 90 and x1 >= 110 and y0 <= 40 and y1 >= 50 and (x1 - x0) < 100
    big = np.zeros((3, 100, 200), bool)
    big[:, 10:90, 10:190] = True
    assert sam3.refine_box(big) is None
    assert sam3.refine_box(np.zeros((2, 10, 10), bool)) is None


def test_merge_refined_only_adds_what_touches_the_object():
    coarse = np.zeros((3, 20, 20), bool)
    coarse[:, 5:15, 5:15] = True
    box = (2, 2, 18, 18)
    fine = np.zeros((3, 16, 16), bool)
    fine[0, 4:12, 4:14] = True  # tighter on one side, one column further on the other: only that column is added
    fine[1] = False  # found nothing: as it was
    fine[2, 0:16, 0:16] = True  # 2.56x bigger: something else, left as it was
    fine[0, 0, 15] = True  # a speck away from the object: not added
    out, grown = sam3.merge_refined(coarse, fine, box, near=1)
    assert grown == 1
    assert out[0, 5:15, 5:15].all() and out[0, 6:14, 15].all() and out[0].sum() == 108
    assert not out[0, 2, 17]
    assert np.array_equal(out[1], coarse[1]) and np.array_equal(out[2], coarse[2])


def test_smooth_removes_one_frame_flicker_but_keeps_fast_motion():
    m = np.zeros((5, 10, 30), bool)
    m[:, 2:8, 2:8] = True
    m[2, 2:8, 20:24] = True  # extra bit on one frame
    m[3, 4, 4] = False  # one-frame hole
    out, changed = sam3.smooth(m, 1)
    assert not out[2, :, 20:24].any() and out[3, 4, 4]
    assert changed == 2
    fast = np.zeros((4, 10, 60), bool)
    for i in range(4):
        fast[i, 3:6, 10 * i : 10 * i + 4] = True  # moves further than its size every frame
    kept, changed = sam3.smooth(fast, 1)
    assert np.array_equal(kept, fast) and changed == 0
    assert sam3.smooth(m, 0)[1] == 0


def test_simpler_prompts_drop_describing_words_but_keep_position_and_parts():
    assert sam3.simpler_prompts("dark red bloody handprint") == [
        "red bloody handprint", "bloody handprint", "handprint",
    ]  # fmt: skip
    assert sam3.simpler_prompts("left orange buoy") == ["left buoy"]
    assert sam3.simpler_prompts("brown leather boot + boot sole") == ["leather boot + boot sole", "boot + boot sole"]
    assert sam3.simpler_prompts("buoy") == [] and sam3.simpler_prompts("left buoy") == []
