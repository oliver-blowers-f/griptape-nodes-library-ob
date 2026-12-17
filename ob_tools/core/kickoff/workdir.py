"""The Kickoff working directory: where a project's files live, and the publish / work split.

    <work_dir>/
      project.json                    name, code, fps, colourspace, Flow ids, caps, shots
      memory/                         show memory (Markdown, served over MCP)
      plans/<shot>.plan.json          the planner's output
      publish/<shot>/plate/v001/      copied plate, read-only
      publish/<shot>/elements/v001/   copied elements, read-only
      publish/<shot>/<task>/v###/     anything sent to Flow, copied and made read-only
      work/<shot>/<task>/v###/        task outputs, writable
      runs/                           batch run logs, cost ledger

Publish is read-only on disk (files 0444, folders 0555): nothing downstream can change an input
that was published. Copies are real copies, verified by size. Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

PROJECT_FILE = "project.json"
FILE_RO = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH  # 0444
DIR_RO = FILE_RO | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH  # 0555
SEQ = re.compile(r"(#+|%0?(\d*)d|@+)")


class WorkdirError(RuntimeError):
    pass


@dataclass
class Workdir:
    root: Path

    @classmethod
    def at(cls, path: str | os.PathLike[str]) -> "Workdir":
        return cls(Path(os.path.expanduser(str(path))).resolve())

    # ---- layout
    @property
    def project_file(self) -> Path:
        return self.root / PROJECT_FILE

    @property
    def memory(self) -> Path:
        return self.root / "memory"

    @property
    def plans(self) -> Path:
        return self.root / "plans"

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    def plan_file(self, shot: str) -> Path:
        return self.plans / f"{shot}.plan.json"

    def publish_dir(self, shot: str, kind: str, version: int = 1) -> Path:
        return self.root / "publish" / shot / kind / f"v{version:03d}"

    def work_dir(self, shot: str, task: str, version: int = 1) -> Path:
        return self.root / "work" / shot / task / f"v{version:03d}"

    def next_version(self, folder: Path) -> int:
        """Next free v### under a <shot>/<kind>/ folder."""
        nums = [int(m.group(1)) for p in folder.glob("v*") if (m := re.fullmatch(r"v(\d{3,})", p.name))]
        return max(nums, default=0) + 1

    def create(self) -> None:
        for d in (self.root, self.memory / "rules", self.memory / "observations", self.plans, self.runs,
                  self.root / "publish", self.root / "work"):
            d.mkdir(parents=True, exist_ok=True)

    # ---- project.json
    def read_project(self) -> dict[str, Any]:
        if not self.project_file.is_file():
            return {}
        return json.loads(self.project_file.read_text())

    def write_project(self, data: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.project_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
        tmp.replace(self.project_file)

    def update_project(self, **changes: Any) -> dict[str, Any]:
        data = self.read_project()
        data.update(changes)
        data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.write_project(data)
        return data


# --------------------------------------------------------------------------- shows

SHOWS_FILE = "shows.json"  # beside the studio memory folder: show name -> its working folder


def _show_key(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def registered_show(registry: Path, name: str) -> str:
    """The working folder a show was kicked off in before ('' if new)."""
    try:
        data = json.loads(Path(registry).read_text())
    except (OSError, ValueError):
        return ""
    return str(data.get(_show_key(name), {}).get("working_dir", ""))


def register_show(registry: Path, name: str, working_dir: Path) -> None:
    """Remember where a show lives, so entering its name again adds to it."""
    registry = Path(registry)
    try:
        data = json.loads(registry.read_text())
    except (OSError, ValueError):
        data = {}
    data[_show_key(name)] = {"name": name, "working_dir": str(working_dir)}
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps(data, indent=2) + "\n")


# --------------------------------------------------------------------------- sequences

def sequence_files(pattern: str) -> list[Path]:
    """The files of a frame pattern (####, %04d, @@@@) or a single file, sorted by frame."""
    if not SEQ.search(Path(pattern).name):
        p = Path(pattern)
        return [p] if p.is_file() else []
    folder = Path(pattern).parent
    name = Path(pattern).name
    m = SEQ.search(name)
    assert m
    head, tail = re.escape(name[: m.start()]), re.escape(name[m.end():])
    rx = re.compile(rf"^{head}(-?\d+){tail}$")
    hits = []
    for f in folder.iterdir() if folder.is_dir() else []:
        mm = rx.match(f.name)
        if mm and f.is_file():
            hits.append((int(mm.group(1)), f))
    return [f for _, f in sorted(hits)]


def renamed_pattern(pattern: str, new_stem: str | None) -> str:
    """Keep a pattern's padding and extension, optionally with a new name in front of the frames."""
    name = Path(pattern).name
    if new_stem is None:
        return name
    m = SEQ.search(name)
    if not m:
        return new_stem + Path(name).suffix
    sep = name[m.start() - 1] if m.start() and name[m.start() - 1] in "._" else "."
    return f"{new_stem}{sep}{name[m.start():]}"


# --------------------------------------------------------------------------- publish

def make_read_only(path: Path) -> None:
    """Files 0444, folders 0555, from the bottom up."""
    if path.is_file():
        path.chmod(FILE_RO)
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), FILE_RO)
        os.chmod(dirpath, DIR_RO)


def make_writable(path: Path) -> None:
    """Undo make_read_only (to re-publish or delete a test project)."""
    if path.is_file():
        path.chmod(0o644)
        return
    for dirpath, dirnames, filenames in os.walk(path):
        os.chmod(dirpath, 0o755)
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), 0o644)


def _copy_file(src: Path, dest: Path) -> int:
    """Copy one file unless an identical-size copy is already there. Returns bytes copied."""
    if dest.exists() and dest.stat().st_size == src.stat().st_size:
        return 0
    if dest.exists():
        dest.chmod(0o644)
    shutil.copy2(src, dest)
    if dest.stat().st_size != src.stat().st_size:
        raise WorkdirError(f"copy of {src} is incomplete ({dest.stat().st_size} of {src.stat().st_size} bytes)")
    return src.stat().st_size


def frame_of(path: Path, pattern: str) -> int | None:
    """The frame number of one file of a pattern."""
    m = SEQ.search(Path(pattern).name)
    if not m:
        return None
    name = Path(pattern).name
    prefix, suffix = name[: m.start()], name[m.end():]
    core = path.name[len(prefix): len(path.name) - len(suffix) if suffix else None]
    return int(core) if re.fullmatch(r"-?\d+", core) else None


def limit_frames(files: list[Path], pattern: str, first: int | None, last: int | None,
                 max_frames: int | None) -> list[Path]:
    """Keep the frames from `first` to `last`, then at most `max_frames` of them (test runs)."""
    kept = [f for f in files
            if (first is None or (frame_of(f, pattern) or 0) >= first)
            and (last is None or (frame_of(f, pattern) or 0) <= last)]
    return kept[:max_frames] if max_frames else kept


def publish_copy(sources: list[str], dest_dir: Path, rename: str | None = None,
                 progress: Callable[[int, int], None] | None = None,
                 first: int | None = None, last: int | None = None,
                 max_frames: int | None = None) -> list[str]:
    """Copy media (files or frame patterns) into dest_dir and make it read-only.

    Returns the published paths, as patterns where the source was one. Re-running with the same
    sources only copies what is missing. `rename` gives a single source a new name in front of its
    frame numbers (the plate becomes <shot>_plate.####.exr). For frame patterns, `first`/`last`
    trim the range and `max_frames` keeps only that many frames from the start (Kickoff's
    "test frames" setting: 10 while testing).
    """
    jobs: list[tuple[Path, Path]] = []
    published: list[str] = []
    for src in sources:
        files = sequence_files(src)
        if SEQ.search(Path(src).name):
            files = limit_frames(files, src, first, last, max_frames)
        if not files:
            raise WorkdirError(f"nothing to publish at {src}")
        new_name = renamed_pattern(src, rename if len(sources) == 1 else None)
        published.append(str(dest_dir / new_name))
        if SEQ.search(Path(src).name):
            m = SEQ.search(Path(src).name)
            assert m
            prefix, suffix = Path(src).name[: m.start()], Path(src).name[m.end():]
            nm = SEQ.search(new_name)
            assert nm
            nprefix, nsuffix = new_name[: nm.start()], new_name[nm.end():]
            for f in files:
                frame = f.name[len(prefix): len(f.name) - len(suffix) if suffix else None]
                jobs.append((f, dest_dir / f"{nprefix}{frame}{nsuffix}"))
        else:
            jobs.append((files[0], dest_dir / new_name))
    if dest_dir.exists():
        make_writable(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        for i, (s, d) in enumerate(jobs, start=1):
            _copy_file(s, d)
            if progress:
                progress(i, len(jobs))
    finally:
        make_read_only(dest_dir)
    return published


def publish_version(work_version_dir: Path, publish_dir: Path) -> Path:
    """Copy a finished work/<shot>/<task>/v### folder to publish and lock it. Returns the publish folder."""
    if not work_version_dir.is_dir():
        raise WorkdirError(f"not a folder: {work_version_dir}")
    if publish_dir.exists():
        make_writable(publish_dir)
    publish_dir.mkdir(parents=True, exist_ok=True)
    try:
        for f in sorted(work_version_dir.rglob("*")):
            rel = f.relative_to(work_version_dir)
            if f.is_dir():
                (publish_dir / rel).mkdir(parents=True, exist_ok=True)
            elif f.is_file():
                (publish_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                _copy_file(f, publish_dir / rel)
                if f.suffix == ".nk":  # its files are named relative to its folder, and that is another one now
                    from ob_tools.core import nukescript  # noqa: PLC0415

                    nukescript.save(publish_dir / rel, f.read_text(errors="surrogateescape"), was=f)
    finally:
        make_read_only(publish_dir)
    return publish_dir


def frame_range(pattern: str) -> tuple[int | None, int | None, int]:
    """(first, last, count) of a frame pattern on disk; (None, None, n) for a single file."""
    files = sequence_files(pattern)
    if not SEQ.search(Path(pattern).name):
        return None, None, len(files)
    frames = [f for f in (frame_of(p, pattern) for p in files) if f is not None]
    if not frames:
        return None, None, 0
    return min(frames), max(frames), len(frames)
