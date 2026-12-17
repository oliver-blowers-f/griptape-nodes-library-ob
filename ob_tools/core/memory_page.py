"""The Memory page of the supervisor dashboard: what the studio, a show and each agent remember, one card per point.

The memory stays what it was, Markdown files the agents read (ob_tools.agents.memory, ob_tools.core.kickoff.memory):

    <studio>/memory/rules/*.md               Studio column: a point is a bullet (or a paragraph) of a rules file
    <show>/memory/rules/*.md, observations/  Show column
    <studio>/memory/roles/<role>/notes.md    Planner, Supervisor and Artist columns: one dated, tagged line each, read by that agent only
    <studio>/memory/observations/inbox.md    suggestions from the agents; a person accepts or dismisses them

A rule's label says who reads it (kickoff.memory.label). <memory>/page/readers.json holds labels that were suggested for the rules
there are; they count once a person accepts them here.

A person may add, change and remove points. Nothing is thrown away: a removed point goes to <memory>/page/bin.json with its
place, and can be put back. <memory>/page/history.jsonl says what was changed here and when. Standard library only, so the
dashboard can use it (studio-sim/farmq/farmq.py).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ob_tools.core.kickoff import memory as km

MAX = 600
ROLES = km.READERS
TASKS = ("general", "cleanup", "replace", "roto", "key", "comp")
_FRONT = re.compile(r"\A---\n.*?\n---\n", re.S)
_NOTE = re.compile(r"^- (?P<date>\d{4}-\d{2}-\d{2})(?: \d\d:\d\d)? (?:\[(?P<tag>[^\]]*)\] )?(?P<text>.*?)(?: \(order (?P<order>[^)]*)\))?(?: \(proposed by (?P<by>[^)]*)\))?$")
_LOCK = threading.Lock()


class MemoryError_(ValueError):
    """Something the person can put right; the text is shown on the page."""


@dataclass
class Point:
    file: Path
    start: int  # line numbers in the file, end exclusive
    end: int
    raw: str
    id: str
    heading: str = ""


def points(file: Path, notes_only: bool = False) -> list[Point]:
    """The points in a memory file, in order. `notes_only`: just the '- ' lines, as the agents read notes."""
    if not file.is_file():
        return []
    text = file.read_text(errors="replace")
    front = _FRONT.match(text)
    lines = text.splitlines()
    i, heading, out, seen = (front[0].count("\n") if front else 0), "", [], {}
    while i < len(lines):
        ln = lines[i]
        if not ln.strip() or ln.startswith("#"):
            heading = ln.lstrip("# ").strip() if ln.startswith("#") else heading
            i += 1
            continue
        bullet, j = ln.startswith("- "), i + 1
        if not notes_only:
            while j < len(lines) and lines[j].strip() and not lines[j].startswith(("- ", "#")):
                j += 1
        if bullet or not notes_only:
            raw = "\n".join(lines[i:j])
            seen[raw] = seen.get(raw, 0) + 1
            key = hashlib.sha256(f"{file}\0{raw}\0{seen[raw]}".encode()).hexdigest()[:16]
            out.append(Point(file, i, j, raw, key, heading))
        i = j
    return out


def _flat(text: str) -> str:
    text = " ".join(str(text).split())
    return text[2:] if text.startswith("- ") else text


def _clean(text: Any) -> str:
    text = _flat(re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(text or "")))
    if not text:
        raise MemoryError_("Write something first.")
    if len(text) > MAX:
        raise MemoryError_(f"Keep a point under {MAX} characters. This one has {len(text)}.")
    return text


def _put(file: Path, lines: list[str], was: bytes | None) -> None:
    """Write the file in one go, keeping its protection; refuse if an agent wrote to it meanwhile."""
    mode = file.stat().st_mode & 0o777 if file.exists() else 0o644
    tmp = file.with_name(f".{file.name}.tmp")
    tmp.write_text("\n".join(lines).rstrip("\n") + "\n")
    tmp.chmod(mode)
    if (file.read_bytes() if file.exists() else None) != was:
        tmp.unlink()
        raise MemoryError_("The memory changed while you were working. It has been loaded again; please repeat that.")
    os.replace(tmp, file)


class Page:
    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.studio = self.root / "memory"

    # ------------------------------------------------------------ reading
    def shows(self) -> list[str]:
        base = self.root / "shows"
        return sorted(p.name for p in base.iterdir() if not p.name.startswith("_") and (p / "project.json").is_file()) if base.is_dir() else []

    def _show(self, show: str) -> Path | None:
        return self.root / "shows" / show / "memory" if show in self.shows() else None

    def _files(self, column: str, show: str = "") -> list[tuple[Path, bool]]:
        """(file, is it a notes file) of a column."""
        if column in ROLES:
            return [(self.studio / "roles" / column / "notes.md", True)]
        if column == "inbox":
            return [(self.studio / "observations" / "inbox.md", True)]
        base = self.studio if column == "studio" else self._show(show) if column == "show" else None
        if base is None:
            return []
        return ([(p, False) for p in sorted((base / "rules").glob("*.md"))]
                + [(p, True) for p in sorted((base / "observations").glob("*.md")) if p.name != "inbox.md"])

    def _home(self, column: str, show: str) -> Path:
        """The memory folder whose bin and history a column uses."""
        return (self._show(show) or self.studio) if column == "show" else self.studio

    def _history(self, home: Path) -> dict[str, dict[str, Any]]:
        file = home / "page" / "history.jsonl"
        out = {}
        for ln in file.read_text().splitlines() if file.is_file() else []:
            e = json.loads(ln)
            out[f"{e['file']}\0{e['text']}"] = e
        return out

    def _shot(self, order: str) -> str:
        if not re.fullmatch(r"[\w.-]+", order or ""):
            return ""
        for p in (self.root / "_agents" / "inbox").glob(f"*/*/{order}.json"):
            try:
                return str(json.loads(p.read_text())["body"].get("shot") or "")
            except (OSError, ValueError, KeyError, AttributeError):
                return ""
        return ""

    def _card(self, p: Point, notes: bool, column: str, home: Path, history: dict[str, Any]) -> dict[str, Any]:
        out = {"id": p.id, "text": _flat(p.raw), "section": _title(p.file), "kind": "note" if notes else "rule", "when": "", "by": "", "tag": "", "shot": ""}
        m = _NOTE.match(p.raw) if notes else None
        if not notes:
            text, who, tags = km.label(p.raw)
            out.update(text=_flat(text), who=list(who), tags=list(tags))
        if m:
            out.update(text=m["text"], when=m["date"], tag=m["tag"] or "", shot=self._shot(m["order"] or ""),
                       by=m["by"] or (column if column in ROLES else ""))
        done = history.get(f"{p.file.relative_to(home)}\0{p.raw}")
        if done:
            out.update(when=done["when"][:10], by="you", changed=done["action"])
        return out

    def view(self, show: str = "") -> dict[str, Any]:
        shows = self.shows()
        show = show if show in shows else (shows[-1] if shows else "")
        out: dict[str, Any] = {"shows": shows, "show": show, "columns": {}, "sections": {}, "bin": [], "tags": []}
        tags = set(TASKS)
        for column in ("studio", "show", *ROLES, "inbox"):
            home = self._home(column, show)
            history = self._history(home)
            cards = [self._card(p, notes, column, home, history) for f, notes in self._files(column, show) for p in points(f, notes)]
            if column == "studio" and (wanted := self._wanted()):
                for c in cards:
                    if c["kind"] == "rule" and not c["who"] and not c["tags"] and wanted.get(c["text"]):
                        c["suggest"] = wanted[c["text"]]
            out["columns"][column] = cards
            tags |= {c["tag"] for c in cards if c["tag"]}
        for column in ("studio", "show"):
            out["sections"][column] = [_title(f) for f, notes in self._files(column, show) if not notes] or [_new_title(column)]
        for home, where in ((self.studio, ""), (self._show(show), show)):
            if home:
                out["bin"] += [{"id": e["id"], "text": e["shown"], "when": e["when"], "column": e["column"], "show": where} for e in self._bin(home)]
        out["bin"].sort(key=lambda e: e["when"], reverse=True)
        out["tags"] = ["general", *sorted(tags - {"general"})]
        out["words"] = km.WORDS
        return out

    def reads(self, who: str, show: str = "", tag: str = "") -> str:
        """The exact memory text an agent gets."""
        folder = self.root / "shows" / show if show in self.shows() else None
        if who == "planner":
            return km.read_memory(self.studio, folder / "memory" if folder else None)
        from ob_tools.agents import memory as am  # noqa: PLC0415

        return am.read_context(self.root, who if who in ROLES else "artist", tag or None, folder)

    # ------------------------------------------------------------ changing
    def _find(self, column: str, show: str, key: str) -> tuple[Point, bool, bytes]:
        for file, notes in self._files(column, show):
            was = file.read_bytes()
            for p in points(file, notes):
                if p.id == key:
                    return p, notes, was
        raise MemoryError_("That point isn't there any more. The page has been loaded again.")

    def _note(self, home: Path, action: str, file: Path, text: str) -> None:
        folder = home / "page"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "history.jsonl").open("a") as f:
            f.write(json.dumps({"when": time.strftime("%Y-%m-%d %H:%M"), "action": action, "file": str(file.relative_to(home)), "text": text}) + "\n")

    def _bin(self, home: Path) -> list[dict[str, Any]]:
        file = home / "page" / "bin.json"
        return json.loads(file.read_text()) if file.is_file() else []

    def _keep(self, home: Path, entries: list[dict[str, Any]]) -> None:
        file = home / "page" / "bin.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, indent=1))
        os.replace(tmp, file)

    def _wanted(self) -> dict[str, list[str]]:
        """Suggested readers, by the rule's text."""
        file = self.studio / "page" / "readers.json"
        return json.loads(file.read_text()) if file.is_file() else {}

    def suggest_readers(self, wanted: dict[str, list[str]]) -> None:
        file = self.studio / "page" / "readers.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(wanted, indent=1))
        os.replace(tmp, file)

    def use_suggested(self, key: str = "") -> None:
        """Give the rule `key`, or every rule, the readers that were suggested for it."""
        wanted = self._wanted()
        for c in [c for c in self.view()["columns"]["studio"] if "suggest" in c and key in ("", c["id"])]:
            self.edit("studio", c["id"], c["text"], who=c["suggest"])
            wanted.pop(c["text"], None)
        self.suggest_readers({} if not key else wanted)

    def add(self, column: str, text: Any, show: str = "", section: str = "", tag: str = "general", who: Any = None, tags: Any = None) -> str:
        text = _clean(km.label(str(text or ""))[0])
        if column in ROLES:
            file, raw = self._files(column)[0][0], f"- {time.strftime('%Y-%m-%d')} [{_tag(tag)}] {text}"
        elif column in ("studio", "show"):
            if column == "show" and not self._show(show):
                raise MemoryError_("There is no show to add this to yet. Run Kickoff first.")
            base = self._home(column, show)
            rules = {_title(f): f for f, notes in self._files(column, show) if not notes}
            file, raw = rules.get(section) or next(iter(rules.values()), None) or base / "rules" / f"{column}-rules.md", "- " + km.labelled(text, _who(who), _tags(tags))
        else:
            raise MemoryError_("Points can't be added there.")
        was = file.read_bytes() if file.exists() else None
        if was is None:
            file.parent.mkdir(parents=True, exist_ok=True)
        lines = file.read_text(errors="replace").splitlines() if was is not None else ([] if column in ROLES else [
            "---", f"title: {_new_title(column)}", "type: rules", "---", "", f"# {_new_title(column)}", ""])
        if any(p.raw == raw for p in points(file, column in ROLES)):
            raise MemoryError_("That point is already there.")
        _put(file, [*lines, raw], was)
        self._note(self._home(column, show), "added", file, raw)
        return raw

    def edit(self, column: str, key: str, text: Any, show: str = "", who: Any = None, tags: Any = None) -> None:
        """Change a point. `who` and `tags` left out: they stay as they are."""
        text = _clean(km.label(str(text or ""))[0])
        p, notes, was = self._find(column, show, key)
        m = _NOTE.match(p.raw) if notes else None
        if m:
            raw = p.raw[: m.start("text")] + text + p.raw[m.end("text") :]
        else:
            _, readers, tasks = km.label(p.raw)
            if not notes:
                text = km.labelled(text, readers if who is None else _who(who), tasks if tags is None else _tags(tags))
            raw = ("- " if p.raw.startswith("- ") else "") + text
        lines = p.file.read_text(errors="replace").splitlines()
        _put(p.file, [*lines[: p.start], raw, *lines[p.end :]], was)
        self._note(self._home(column, show), "changed", p.file, raw)

    def remove(self, column: str, key: str, show: str = "") -> str:
        p, notes, was = self._find(column, show, key)
        home = self._home(column, show)
        lines = p.file.read_text(errors="replace").splitlines()
        before = next((q.raw for q in reversed(points(p.file, notes)) if q.start < p.start), "")
        entry = {"id": hashlib.sha256(f"{time.time_ns()}{key}".encode()).hexdigest()[:16], "when": time.strftime("%Y-%m-%d %H:%M"), "column": column,
                 "file": str(p.file.relative_to(home)), "raw": p.raw, "after": before, "shown": self._card(p, notes, column, home, {})["text"]}
        self._keep(home, [*self._bin(home), entry])  # in the bin first: never in neither place
        try:
            _put(p.file, [*lines[: p.start], *lines[p.end :]], was)
        except (MemoryError_, OSError):
            self._keep(home, [e for e in self._bin(home) if e["id"] != entry["id"]])
            raise
        self._note(home, "removed", p.file, p.raw)
        return entry["id"]

    def _drop(self, column: str, key: str) -> None:
        """Take out a point that lives on as a rule: not to the bin, where it would look thrown away."""
        p, _, was = self._find(column, "", key)
        lines = p.file.read_text(errors="replace").splitlines()
        _put(p.file, [*lines[: p.start], *lines[p.end :]], was)
        self._note(self.studio, "accepted", p.file, p.raw)

    def restore(self, key: str, show: str = "") -> None:
        for home in filter(None, (self.studio, self._show(show))):
            entry = next((e for e in self._bin(home) if e["id"] == key), None)
            if not entry:
                continue
            file = home / entry["file"]
            was = file.read_bytes() if file.exists() else None
            lines = file.read_text(errors="replace").splitlines() if was is not None else []
            before = next((q for q in points(file, entry["column"] in (*ROLES, "inbox")) if entry["after"] and q.raw == entry["after"]), None)
            at = before.end if before else len(lines)
            file.parent.mkdir(parents=True, exist_ok=True)
            _put(file, [*lines[:at], *entry["raw"].splitlines(), *lines[at:]], was)
            self._keep(home, [e for e in self._bin(home) if e["id"] != key])
            return
        raise MemoryError_("That point isn't in the bin any more.")

    def accept(self, key: str, section: str = "", column: str = "inbox", who: Any = None) -> None:
        """A suggestion, or an agent's own note, becomes a studio rule."""
        if column not in ("inbox", *ROLES):
            raise MemoryError_("Only a suggestion or an agent's note can become a studio rule.")
        p, _, _ = self._find(column, "", key)
        m = _NOTE.match(p.raw)
        text = m["text"] if m else _flat(p.raw)
        if not any(c["text"] == _flat(text) for c in self.view()["columns"]["studio"]):
            self.add("studio", text, section=section, who=who)
        self._drop(column, key)

    def do(self, r: dict[str, Any]) -> dict[str, Any]:
        """One request of the page."""
        what, column, show, key = (str(r.get(k) or "") for k in ("action", "column", "show", "id"))
        with _LOCK:
            undo = ""
            if what == "add":
                self.add(column, r.get("text"), show, str(r.get("section") or ""), str(r.get("tag") or ""), r.get("who"), r.get("tags"))
            elif what == "edit":
                self.edit(column, key, r.get("text"), show, r.get("who"), r.get("tags"))
            elif what == "remove":
                undo = self.remove(column, key, show)
            elif what == "restore":
                self.restore(key, show)
            elif what == "accept":
                self.accept(key, str(r.get("section") or ""), column or "inbox", r.get("who"))
            elif what == "readers":
                self.use_suggested(key)
            elif what == "readers_no":
                self.suggest_readers({})
            else:
                raise MemoryError_("The page asked for something unknown. Please reload it.")
            return {**self.view(show), "undo": undo}


def _tag(tag: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", str(tag).lower()) or "general"


def _who(who: Any) -> list[str]:
    """The readers a person picked. None: everybody."""
    if who is None:
        return []
    picked = [r for r in ROLES if isinstance(who, list) and r in who]
    if not picked:
        raise MemoryError_("Choose at least one agent to read it.")
    return picked


def _tags(tags: Any) -> list[str]:
    parts = tags if isinstance(tags, list) else str(tags or "").split(",")
    return list(dict.fromkeys(t for t in (re.sub(r"[^a-z0-9_-]", "", str(p).strip().lower().replace(" ", "_")) for p in parts) if t and t != "general"))


def _new_title(column: str) -> str:
    return "Show rules" if column == "show" else "Studio rules"


def _title(file: Path) -> str:
    m = re.search(r"^title: (.+)$", file.read_text(errors="replace")[:400], re.M) if file.is_file() else None
    return m[1].strip() if m else file.stem.replace("-", " ").capitalize()


# --------------------------------------------------------------- web
def hosts() -> set[str]:
    """The names this page is opened by. Anything else is another site pointing at it."""
    extra = os.environ.get("CSSTUDIO_PAGE_HOSTS", "").split(",")
    return {"localhost", "127.0.0.1", "[::1]", "super", *(h.strip() for h in extra if h.strip())}


def _name(host: str) -> str:
    return re.sub(r":\d+$", "", host or "").lower()


def refused(headers: Any, change: bool) -> str:
    """Why a request isn't answered: only the page itself may read or change the memory, not another website in the same browser."""
    if _name(headers.get("Host", "")) not in hosts():
        return "Open this page as localhost:8080, or super:8080 in the supervisor machine."
    if change:
        origin = headers.get("Origin") or ""
        if origin and _name(origin.partition("://")[2]) not in hosts():
            return "Changes are only possible from the Memory page."
        if headers.get("X-CSStudio") != "memory" or "json" not in (headers.get("Content-Type") or ""):
            return "Changes are only possible from the Memory page."
    return ""


def answer(page: Page, path: str, query: dict[str, str], headers: Any, body: bytes | None = None) -> tuple[int, str, str]:
    """(status, type, text) for a request under /memory."""
    text, js = "text/plain; charset=utf-8", "application/json"
    if why := refused(headers, body is not None):
        return 403, text, why
    try:
        if body is not None:
            return 200, js, json.dumps(page.do(json.loads(body)))
        if path == "/memory/data":
            return 200, js, json.dumps(page.view(query.get("show", "")))
        if path == "/memory/reads":
            return 200, text, page.reads(query.get("who", "artist"), query.get("show", ""), query.get("tag", "")) or "Nothing yet."
        return 200, "text/html; charset=utf-8", HTML
    except (MemoryError_, json.JSONDecodeError) as e:
        return 409, text, str(e)
    except OSError as e:
        return 500, text, f"The memory couldn't be saved: {e.strerror or e}"


HTML = (Path(__file__).with_name("memory_page.html")).read_text() if Path(__file__).with_name("memory_page.html").is_file() else ""
