"""Find what a brief refers to, ask for what isn't there, and fix the delivery size.

The planner (Qwen) says what the brief points at; nothing it says about files is trusted. Here every
mention ("shot 20", "sh_0020", "the clean plate", a path) is looked up in the show's own shots (the CSV
rows) and the shot's elements, and only counts as found when the files exist. What can't be found
becomes a `missing_inputs` entry, which the review card shows as a text box. The coordinator types a
path, another shot or a note; a path is checked and copied into the show like any other element.

Delivery size is the plate's unless the brief names one. Model limits (LTX's 1920x1080) are steps on
the way, so the planner's questions about resizing are dropped.

Stdlib only.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from ob_tools.core.kickoff import shots as ks
from ob_tools.core.kickoff.workdir import Workdir, WorkdirError, publish_copy

DELIVERY_RULE = (
    "Deliver at the delivery size (the plate's resolution unless the brief names another). A model's size "
    "limit is only a processing step: scale down for the model, scale the result back up and comp it over "
    "the full-resolution plate. Never deliver at the model's size and never ask to confirm the resize."
)

_NOT_A_SHOT = r"(?!\d)(?!\s*(?:frames?|fr\b|fps|times|takes|days?|seconds?|secs?|mm\b|x\s*\d|%))"
_SHOT = re.compile(
    r"(?i)(?<![a-z0-9])(?:(?:sc|scene|sq|seq)[\s_\-]?(?P<scene>\d{1,3})[\s_\-,]*)?"
    r"(?:shots?|shs?)[\s_\-#]*(?:no\.?\s*)?(?P<shot>\d{1,4})" + _NOT_A_SHOT
)
_SHOT_LIST = re.compile(r"(?i)(?<![a-z0-9])shots\s+\d{1,4}(?P<more>(?:\s*(?:,|and|&)\s*\d{1,4}(?!\d))+)")
_FULL = re.compile(r"(?i)(?<![a-z0-9])[a-z][a-z0-9]*_(?P<scene>\d{2,3})_(?P<shot>\d{3,4})(?!\d)")
_BARE = re.compile(r"(?<![\w./])(0\d{3})(?![\w./]*\w)")
_PATH = re.compile(r"(?<![\w.])(~?/[^\s'\"<>|,;]+)")
_SUPPLY = re.compile(
    r"(?i)\b(?:not|n't|isn't|wasn't|no)\b[^.?!]{0,30}\b(?:suppl|provid|attach|includ|given|availab|found)"
    r"|\b(?:suppl(?:y|ied)|provid|attach|upload|missing|path|locat|where|which (?:file|shot|frames?))"
)
_RESIZE = re.compile(r"(?i)resiz|down-?(?:scal|res)|up-?(?:scal|res)|re-?scal|1920\s*[x×]\s*1080|\b1080p?\b|resolution")
_DELIVER_WORDS = re.compile(r"(?i)deliver|output|final|render|export|resolution|finish|master")
_WXH = re.compile(r"(?<!\d)(\d{3,5})\s*[x×]\s*(\d{3,5})(?!\d)")
_NAMED = ((re.compile(r"(?i)\b(?:uhd|2160p)\b"), (3840, 2160)), (re.compile(r"(?i)\b1080p?\b|\bfull\s*hd\b"), (1920, 1080)),
          (re.compile(r"(?i)\b720p\b"), (1280, 720)))
_VAGUE = re.compile(r"(?i)\b([2468]k)\b")
_STOP = {"the", "a", "an", "of", "for", "from", "this", "that", "our", "your", "supplied", "provided", "attached",
         "file", "files", "image", "element", "elements", "reference", "ref", "folder", "use", "with", "and", "as"}


# --------------------------------------------------------------------------- shots


def _nums(shot: str) -> tuple[int | None, int | None]:
    """(scene, shot) numbers of a shot name: demo_001_0020 -> (1, 20)."""
    m = re.search(r"(?:_(\d{2,3}))?_?(\d{2,4})$", shot or "")
    return (int(m.group(1)) if m and m.group(1) else None, int(m.group(2)) if m else None)


def shot_mentions(text: str, known: set[int] | None = None) -> list[tuple[str, int | None, int]]:
    """Every shot a text names, as (words used, scene or None, shot number), in order, once each.
    A bare four-digit number ("0020") only counts when it is a `known` shot number."""
    hits: list[tuple[int, str, int | None, int]] = []
    taken: list[tuple[int, int]] = []
    for rx in (_FULL, _SHOT):
        for m in rx.finditer(text or ""):
            if any(a <= m.start() < b for a, b in taken):
                continue
            taken.append(m.span())
            scene = m.group("scene")
            hits.append((m.start(), m.group(0).strip(), int(scene) if scene else None, int(m.group("shot"))))
    for m in _SHOT_LIST.finditer(text or ""):
        for n in re.finditer(r"\d+", m.group("more")):
            hits.append((m.start("more") + n.start(), f"shot {n.group(0)}", None, int(n.group(0))))
    for m in _BARE.finditer(text or ""):
        if int(m.group(1)) in (known or set()) and not any(a <= m.start() < b for a, b in taken):
            hits.append((m.start(), m.group(1), None, int(m.group(1))))
    out, seen = [], set()
    for _, words, scene, num in sorted(hits):
        if (scene, num) not in seen:
            seen.add((scene, num))
            out.append((words, scene, num))
    return out


def find_shot(scene: int | None, num: int, shots: list[dict[str, Any]], own: str = "") -> tuple[dict[str, Any] | None, str]:
    """The show's shot with that number (the same scene first). Returns (record, '') or (None, why not)."""
    hits = [s for s in shots if _nums(s.get("shot", ""))[1] == num and (scene is None or _nums(s["shot"])[0] == scene)]
    if len(hits) > 1:
        hits = [s for s in hits if _nums(s["shot"])[0] == _nums(own)[0]] or hits
    if len(hits) == 1:
        rec = hits[0]
        for key in ("plate", "source_plate"):
            if rec.get(key) and ks.plate_exists(str(rec[key])):
                return rec, ""
        return None, f"{rec['shot']} is in the CSV but its plate isn't on disk"
    if hits:
        return None, f"more than one shot {num}: {', '.join(s['shot'] for s in hits)}"
    return None, f"there is no shot {num} in this show's CSV"


def shot_list(shots: list[dict[str, Any]], sizes: dict[str, tuple[int, int]] | None = None) -> str:
    """The show's shots for the planner's prompt, one per line."""
    lines = []
    for s in shots:
        w, h = (sizes or {}).get(s.get("shot", ""), (0, 0))
        size = f", {w}x{h}" if w and h else ""
        lines.append(f"- {s.get('shot')}: CSV row {s.get('row', '?')}, plate {Path(str(s.get('source_plate') or s.get('plate') or '')).name}, "
                     f"frames {s.get('first_frame')}-{s.get('last_frame')}{size}. Brief: {str(s.get('brief') or '(none)')[:120]}")
    return "\n".join(lines) or "(only this shot)"


# --------------------------------------------------------------------------- elements and paths


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP]


def find_element(mention: str, elements: list[str]) -> tuple[str, str]:
    """The supplied element a mention means: (path, '') or ('', why not)."""
    words = _words(mention)
    if not words or not elements:
        return "", "no elements were supplied with this shot" if not elements else "not among the shot's elements"
    hits = [e for e in elements if all(w in re.sub(r"[^a-z0-9]", "", Path(e).name.lower()) for w in words)]
    if len(hits) == 1:
        return (hits[0], "") if ks.plate_exists(hits[0]) else ("", f"{Path(hits[0]).name} isn't on disk")
    return "", (f"several elements match: {', '.join(Path(h).name for h in hits)}" if hits
                else "not among the shot's elements")


def _grounded(mention: str, brief: str) -> bool:
    """The planner may only ask for things the brief really names."""
    words = [w for w in _words(mention) if len(w) > 2 or w.isdigit()]  # noqa: PLR2004
    have = " ".join(_words(brief))
    return bool(words) and all(w in have for w in words)


# --------------------------------------------------------------------------- delivery


def brief_size(brief: str) -> tuple[tuple[int, int] | None, str]:
    """A delivery size the brief names, and a question when it names one loosely ("4K")."""
    for part in re.split(r"(?<=[.!?])\s+|\n", brief or ""):
        if not _DELIVER_WORDS.search(part):
            continue
        m = _WXH.search(part)
        if m:
            return (int(m.group(1)), int(m.group(2))), ""
        for rx, size in _NAMED:
            if rx.search(part):
                return size, ""
        v = _VAGUE.search(part)
        if v:
            return None, f"The brief asks for {v.group(1).upper()}: which exact size? Until then the plate's size is used."
    return None, ""


def delivery_text(delivery: dict[str, Any]) -> str:
    if not delivery:
        return ""
    why = "asked for in the brief" if delivery.get("source") == "brief" else "same as the plate"
    return f"{delivery['width']}x{delivery['height']} ({why})"


# --------------------------------------------------------------------------- answered questions


def _question_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3 or w.isdigit()}  # noqa: PLR2004


def answer_to(question: str, answers: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The saved answer to this question, also when the planner has only reworded it."""
    q = _question_words(question)
    for a in answers or []:
        if a.get("question") == question:
            return a
    for a in answers or []:
        w = _question_words(str(a.get("question", "")))
        if q and w and len(q & w) / len(q | w) >= 0.6:  # noqa: PLR2004
            return a
    return None


def open_questions(questions: list[str], answers: list[dict[str, Any]]) -> list[str]:
    return [q for q in questions or [] if not answer_to(q, answers)]


def answers_text(answers: list[dict[str, Any]]) -> str:
    return "\n".join(f"- Q: {a['question']}\n  A: {a['answer']}" for a in answers or [])


def apply_replies(plan: Any, replies: dict[str, str], when: str) -> bool:
    """Save the card's replies into plan.answers; an emptied reply takes the answer back. True if changed."""
    before = [dict(a) for a in plan.answers]
    for question, text in replies.items():
        text = str(text or "").strip()
        old = next((a for a in plan.answers if a["question"] == question), None)
        if old and not text:
            plan.answers.remove(old)
            if question not in plan.questions:
                plan.questions.append(question)
        elif old and old["answer"] != text:
            old.update(answer=text, when=when)
        elif not old and text:
            plan.answers.append({"question": question, "answer": text, "when": when})
    return plan.answers != before


# --------------------------------------------------------------------------- completing a plan


def unresolved(plan: Any) -> list[dict[str, Any]]:
    """Required inputs nobody has supplied yet."""
    return [m for m in plan.missing_inputs if m.get("required", True) and m.get("status") not in ("found", "note")]


def _shot_ref(mention: str, rec: dict[str, Any], use: str) -> dict[str, Any]:
    path = rec["plate"] if ks.plate_exists(str(rec.get("plate") or "")) else rec["source_plate"]
    return {"mention": mention, "kind": "plate", "shot": rec["shot"], "path": path, "source_plate": rec.get("source_plate", ""),
            "first_frame": rec.get("first_frame"), "last_frame": rec.get("last_frame"), "use": use, "found": True}


def complete(plan: Any, rec: dict[str, Any], shots: list[dict[str, Any]], size: tuple[int, int] = (0, 0),
             asked: list[dict[str, Any]] | None = None) -> Any:
    """Fill plan.references, missing_inputs and delivery, and drop the questions those answer.

    `asked` = the planner's own "references" list; a plan already completed passes what it holds, so
    running this again picks up shots added to the CSV since and keeps the coordinator's answers.
    """
    brief = str(rec.get("brief") or "")
    own = plan.shot
    given = [r for r in plan.references if r.get("source") == "coordinator"]
    answered = {m["mention"].lower(): m for m in plan.missing_inputs if m.get("answer")}
    old_missing = {m["mention"].lower(): m for m in plan.missing_inputs}
    raw = [r for r in (asked or []) if isinstance(r, dict)]
    raw += [r for r in plan.references if r.get("source") != "coordinator"] + list(plan.missing_inputs)
    known = {n for s in shots if (n := _nums(s.get("shot", ""))[1]) is not None}

    refs: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []

    def lost(mention: str, kind: str, why: str, required: bool = True) -> None:
        key = mention.lower()
        if any(m["mention"].lower() == key for m in missing):
            return
        if key in answered:
            missing.append(answered[key])
            return
        missing.append({"mention": mention, "kind": kind, "why": why, "required": required, "answer": "", "status": "",
                        **({"use": old_missing[key]["use"]} if old_missing.get(key, {}).get("use") else {})})

    def use_for(num: int) -> str:
        for r in raw:
            if r.get("use") and any(n == num for _, _, n in shot_mentions(f"{r.get('mention', '')} {r.get('shot') or ''}", known)):
                return str(r["use"])
        return ""

    for words, scene, num in shot_mentions(brief, known):
        hit, why = find_shot(scene, num, shots, own)
        if hit is None:
            if num != _nums(own)[1]:
                lost(words, "plate", why)
        elif hit["shot"] != own and not any(r.get("shot") == hit["shot"] for r in refs):
            refs.append(_shot_ref(words, hit, use_for(num)))
    for path in _PATH.findall(brief):
        path = path.rstrip(".)")
        if ks.plate_exists(os.path.expanduser(path)):
            refs.append({"mention": path, "kind": "element", "shot": None, "path": os.path.expanduser(path), "use": "", "found": True})
        elif Path(path).suffix or path.count("/") > 1:
            lost(path, "element", "nothing is on disk at this path")
    for r in raw:
        mention = str(r.get("mention") or "").strip()
        if not mention or not _grounded(mention, brief) or shot_mentions(mention, known) or _PATH.search(mention):
            continue  # shots and paths are read from the brief itself above
        if any(x["mention"].lower() == mention.lower() for x in refs):
            continue
        path, why = find_element(mention, [str(e) for e in rec.get("elements") or []])
        if path:
            refs.append({"mention": mention, "kind": "element", "shot": None, "path": path, "use": str(r.get("use") or ""), "found": True})
        else:
            kind = str(r.get("kind") or "element").lower()
            lost(mention, kind, why, required=kind != "style")
    plan.references = refs + given
    plan.missing_inputs = missing

    agreed, ask = brief_size(brief)
    told = answer_to(ask, plan.answers) if ask else None
    if told:  # "4K" was asked about; the reply may hold the exact size
        agreed, _ = brief_size(f"deliver at {told['answer']}")
    w, h = size
    if w and h or agreed:
        dw, dh = agreed or (w, h)
        plan.delivery = {"width": dw, "height": dh, "source": "brief" if agreed else "plate", "plate": [w, h]}
        if agreed and w and h and agreed != (w, h):
            note = (f"The brief asks for {dw}x{dh}. The farm's Compositing delivers at plate size ({w}x{h}); "
                    "scaling to another size has no step yet.")
            if note not in plan.warnings:
                plan.warnings.append(note)
    plan.questions = [q for q in plan.questions if not _answered(q, plan, known, brief)]
    if ask and ask not in plan.questions:
        plan.questions.append(ask)
    return plan


def _answered(question: str, plan: Any, known: set[int], brief: str) -> bool:
    """A question that a found reference, a text box or the delivery rule already deals with."""
    if _RESIZE.search(question) and not _RESIZE.search(brief) and not _VAGUE.search(brief):
        return True
    if not _SUPPLY.search(question):
        return False
    asked = {n for _, _, n in shot_mentions(question, known)}
    for item in [*plan.references, *plan.missing_inputs]:
        nums = {n for _, _, n in shot_mentions(f"{item['mention']} {item.get('shot') or ''}", known)}
        if nums & asked:
            return True
        if not nums and item["mention"].lower() in question.lower():
            return True
    return False


# --------------------------------------------------------------------------- the coordinator's answers


def _is_path(text: str) -> bool:
    return text.startswith(("/", "~", "\\")) or bool(re.match(r"^[\w.\-]+(/[\w.\-#%@ ]+)+$", text))


def _clean(text: str) -> str:
    text = str(text or "").strip()
    return text[1:-1].strip() if len(text) > 1 and text[0] == text[-1] and text[0] in "'\"" else text


def apply_answers(wd: Workdir, plan: Any, answers: dict[str, str], shots: list[dict[str, Any]],
                  test_frames: int | None = None) -> list[str]:
    """Take the text boxes' values. A path must exist (it is copied into the show's elements, where the
    agents can read it), "shot 30" is looked up, anything else is kept as a note. Returns notes."""
    notes = []
    for item in plan.missing_inputs:
        mention = item["mention"]
        answer = _clean(answers.get(mention, item.get("answer", "")))
        if answer == item.get("answer", "") and item.get("status") != "not_found":
            continue
        plan.references = [r for r in plan.references if not (r.get("source") == "coordinator" and r["mention"] == mention)]
        item.update(answer=answer, status="", detail="")
        item.pop("path", None)
        if not answer:
            continue
        ref = {"mention": mention, "kind": item.get("kind", "element"), "use": item.get("use", ""), "found": True,
               "source": "coordinator"}
        named = shot_mentions(answer, {n for s in shots if (n := _nums(s.get("shot", ""))[1]) is not None})
        if _is_path(answer):
            try:
                ref.update(shot=None, path=_take_file(wd, plan.shot, answer, test_frames), source_path=answer)
            except (WorkdirError, OSError) as e:
                item.update(status="not_found", detail=str(e))
        elif named and len(re.sub(r"[\W_]", "", answer)) <= len(re.sub(r"[\W_]", "", named[0][0])):
            hit, why = find_shot(named[0][1], named[0][2], shots, plan.shot)
            if hit:
                ref.update({**_shot_ref(mention, hit, ref["use"]), "source": "coordinator"})
            else:
                item.update(status="not_found", detail=why)
        else:
            item.update(status="note", detail="kept as a note for the artist")
            notes.append(f"{plan.shot}: note for '{mention}' saved")
            continue
        if item["status"] == "not_found":
            notes.append(f"{plan.shot}: '{mention}' still missing: {item['detail']}")
            continue
        item.update(status="found", path=ref["path"], detail=Path(ref["path"]).name)
        plan.references.append(ref)
        notes.append(f"{plan.shot}: '{mention}' found: {ref['path']}")
    return notes


def _take_file(wd: Workdir, shot: str, answer: str, test_frames: int | None) -> str:
    src = os.path.expanduser(answer)
    if os.path.isdir(src):
        media = ks._media_files(Path(src))  # noqa: SLF001
        if len(media) != 1:
            raise WorkdirError(f"that folder holds {len(media)} files or sequences; give the path of one")
        src = media[0]
    if not ks.plate_exists(src):
        raise WorkdirError(f"nothing is on disk at {answer}")
    if Path(src).resolve().is_relative_to(wd.root):
        return src
    folder = wd.root / "publish" / shot / "elements"
    return publish_copy([src], wd.publish_dir(shot, "elements", wd.next_version(folder)), max_frames=test_frames or None)[0]
