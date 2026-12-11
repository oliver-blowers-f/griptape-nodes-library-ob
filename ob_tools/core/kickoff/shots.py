"""Read the Kickoff CSV: one plate and one brief per row, plus optional elements and settings.

    plate_path,brief,elements,shot,colourspace,first_frame,last_frame,spend_cap_shot

Only plate_path and brief are required. Everything else is filled in here:

- shot: from the plate's file name or folders when they clearly hold a shot code (pine_001_0010,
  sc01_sh050, sh_0010, SH050), else <project code>_<scene>_<counter>, counting in steps of 10.
- scene: from the name when it is obvious (sc01, scene_02, <code>_003_0010), else 001.
- elements: the CSV's folder, or a folder found in the plate's tree (see find_elements_folder).

Stdlib only, so it runs in any Python (the canvas nodes, the bridge's venv, tests).
"""

from __future__ import annotations

import csv
import glob
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REQUIRED = ("plate_path", "brief")
OPTIONAL = ("elements", "shot", "colourspace", "first_frame", "last_frame", "spend_cap_shot")
ALIASES = {
    "plate": "plate_path", "plates": "plate_path", "path": "plate_path", "path_to_frames": "plate_path",
    "description": "brief", "task_description": "brief", "notes": "brief",
    "element": "elements", "elements_folder": "elements",
    "shot_name": "shot", "shot_code": "shot",
    "colorspace": "colourspace",
    "first": "first_frame", "last": "last_frame",
    "spend_cap": "spend_cap_shot", "cap": "spend_cap_shot",
}
MEDIA_EXT = {".exr", ".dpx", ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".mov", ".mp4", ".abc", ".obj", ".fbx", ".hdr"}
ELEMENT_DIR_NAMES = ("elements", "element", "elems", "elem", "extras", "plates_extra")
STEP = 10


class ShotCsvError(ValueError):
    """The CSV can't be used: the message says which row and why."""


@dataclass
class ShotRow:
    row: int  # 1-based data row number in the CSV, for messages
    plate_path: str
    brief: str
    shot: str = ""
    scene: str = ""
    shot_source: str = ""  # "csv", "name" or "counter"
    elements_dir: str = ""
    elements: list[str] = field(default_factory=list)
    colourspace: str = "auto"
    first_frame: int | None = None
    last_frame: int | None = None
    spend_cap_shot: float | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


# --------------------------------------------------------------------------- shot codes from names

# Most specific first. Each gives (scene, shot) digits; scene may be None.
_CODE_PATTERNS = [
    # pine_001_0010 / abc_01_020: <letters>_<scene>_<shot>
    re.compile(r"(?<![A-Za-z0-9])(?P<code>[A-Za-z][A-Za-z0-9]*)_(?P<scene>\d{2,3})_(?P<shot>\d{3,4})(?!\d)"),
    # sc01_sh050, SC001-SH0020, scene02_shot030
    re.compile(r"(?i)(?<![a-z])(?:sc|scene|sq|seq)[_\-]?(?P<scene>\d{1,3})[_\-]?(?:sh|shot)[_\-]?(?P<shot>\d{2,4})(?!\d)"),
    # sh_0010, SH050, shot030
    re.compile(r"(?i)(?<![a-z])(?:sh|shot)[_\-]?(?P<shot>\d{2,4})(?!\d)"),
]
_SCENE_ONLY = re.compile(r"(?i)(?<![a-z])(?:sc|scene|sq|seq)[_\-]?(?P<scene>\d{1,3})(?!\d)")


def _norm_scene(digits: str | None) -> str:
    return f"{int(digits):03d}" if digits else ""


def _norm_shot(digits: str) -> str:
    return f"{int(digits):04d}"


def code_from_name(plate_path: str, project_code: str = "") -> tuple[str, str] | None:
    """(scene, shot) digits if the plate's file name, or else one of its folders, clearly names a shot.

    The file name is searched first, then the folders from the nearest up. A <letters>_<scene>_<shot>
    code only counts when its letters are the project code, or when no project code is given, so a
    take number or a date never becomes a shot.
    """
    p = Path(plate_path)
    parts = [p.name] + [q.name for q in p.parents][:4]
    scene_hint = ""
    for part in parts:
        stem = re.sub(r"[.#%@]+\w*$", "", part)
        for i, pat in enumerate(_CODE_PATTERNS):
            for m in pat.finditer(stem):
                if i == 0 and project_code and m.group("code").lower() != project_code.lower():
                    continue
                scene = m.groupdict().get("scene")
                return _norm_scene(scene) or scene_hint, _norm_shot(m.group("shot"))
        if not scene_hint:
            sm = _SCENE_ONLY.search(stem)
            if sm:
                scene_hint = _norm_scene(sm.group("scene"))
    # a bare scene folder above a shot folder: scenes/001/sh_0010 is handled above; scenes/001 alone is a hint
    return None


def scene_from_name(plate_path: str) -> str:
    """Scene digits ('002') when a name says so plainly (sc02, scene_2, /scenes/002/), else ''."""
    p = Path(plate_path)
    for part in [p.name] + [q.name for q in p.parents][:5]:
        m = _SCENE_ONLY.search(part)
        if m:
            return _norm_scene(m.group("scene"))
    parts = p.parts
    for i, part in enumerate(parts[:-1]):
        if part.lower() in ("scenes", "scene", "sequences", "seq") and re.fullmatch(r"\d{1,3}", parts[i + 1]):
            return _norm_scene(parts[i + 1])
    return ""


def project_code_of(name: str) -> str:
    """Lower-case code for shot names from a project name: 'Pine Test' -> 'pinetest'."""
    code = re.sub(r"[^a-z0-9]", "", name.lower())
    if not code:
        raise ShotCsvError("the project name has no letters or digits to make a shot code from")
    return code


def shot_name(code: str, scene: str, shot: str) -> str:
    return f"{code}_{scene}_{shot}"


# --------------------------------------------------------------------------- elements

def _media_files(folder: Path) -> list[str]:
    """Media in a folder, image sequences collapsed to one #### pattern each, sorted."""
    out: dict[str, None] = {}
    for f in sorted(folder.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in MEDIA_EXT or f.name.startswith("."):
            continue
        m = re.match(r"^(.*?)([._])(\d{3,})(\.[A-Za-z0-9]+)$", f.name)
        if m:
            out[str(f.parent / f"{m.group(1)}{m.group(2)}{'#' * len(m.group(3))}{m.group(4)}")] = None
        else:
            out[str(f)] = None
    return list(out)


def _shot_tokens(row: ShotRow) -> list[str]:
    toks = {row.shot.lower()} if row.shot else set()
    code = code_from_name(row.plate_path)
    if code:
        scene, shot = code
        n = int(shot)
        toks |= {f"sh{n:03d}", f"sh{n:04d}", f"sh_{n:04d}", f"sh_{n:03d}", f"shot{n:03d}", f"shot_{n:04d}", shot}
    stem = re.sub(r"[._]?[#%@0-9]*\.[A-Za-z0-9]+$", "", Path(row.plate_path).name).lower()
    if stem:
        toks.add(stem)
    return [t for t in toks if t]


def find_elements_folder(row: ShotRow, max_up: int = 3) -> str:
    """Find this shot's elements folder near its plate. '' when none is found.

    Looks in the plate's folder and up to `max_up` folders above it for a folder named elements
    (or element, elems, extras). If that folder has a subfolder named after the shot (sh050,
    sh_0010, the shot name, the plate's name), that subfolder is the answer; if the elements folder
    sits inside this shot's own folder tree, the whole folder is; otherwise nothing, so one shot
    never picks up another's elements.
    """
    plate_dir = Path(row.plate_path).parent
    tokens = _shot_tokens(row)
    here = plate_dir
    for depth in range(max_up + 1):
        for name in os.listdir(here) if here.is_dir() else []:
            cand = here / name
            if not cand.is_dir() or name.lower() not in ELEMENT_DIR_NAMES:
                continue
            for sub in sorted(cand.iterdir()):
                if sub.is_dir() and any(t == sub.name.lower() or t in sub.name.lower() for t in tokens if len(t) >= 4):
                    return str(sub)
            # elements/ inside the shot's own folder (at most two folders up from the plate)
            if depth <= 2 and any(t in str(here).lower() for t in tokens if len(t) >= 4):
                return str(cand)
        if here.parent == here:
            break
        here = here.parent
    return ""


# --------------------------------------------------------------------------- reading the CSV

def _key(name: str) -> str:
    k = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return ALIASES.get(k, k)


def _int(value: str, what: str, row: int) -> int | None:
    v = (value or "").strip()
    if not v:
        return None
    try:
        return int(float(v))
    except ValueError as e:
        raise ShotCsvError(f"row {row}: {what} '{v}' is not a frame number") from e


def _float(value: str, what: str, row: int) -> float | None:
    v = (value or "").strip().lstrip("$£€")
    if not v:
        return None
    try:
        return float(v)
    except ValueError as e:
        raise ShotCsvError(f"row {row}: {what} '{v}' is not a number") from e


def plate_exists(pattern: str) -> bool:
    """A plate path exists: a file, or a #### / %04d / @ pattern with at least one frame."""
    if os.path.isfile(pattern):
        return True
    g = re.sub(r"#+|%0?\d*d|@+", "*", pattern)
    return g != pattern and bool(glob.glob(g))


def read_rows(csv_path: str | os.PathLike[str]) -> list[ShotRow]:
    """The CSV's rows as ShotRows, without names or elements yet (see plan_rows)."""
    path = Path(csv_path).expanduser()
    if not path.is_file():
        raise ShotCsvError(f"CSV not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ShotCsvError(f"{path.name} is empty")
        keys = {f: _key(f) for f in reader.fieldnames}
        missing = [r for r in REQUIRED if r not in keys.values()]
        if missing:
            raise ShotCsvError(f"{path.name} needs column(s) {', '.join(missing)}; it has {', '.join(reader.fieldnames)}")
        rows: list[ShotRow] = []
        for n, raw in enumerate(reader, start=1):
            rec: dict[str, str] = {}
            for k, v in raw.items():
                if k not in keys or not (v or "").strip():
                    continue
                # Several columns can feed one field (task_description + notes -> brief):
                # an empty one must not wipe a filled one, and briefs are joined.
                key, v = keys[k], v.strip()
                if key == "brief" and rec.get(key):
                    rec[key] = f"{rec[key]}\n{v}"
                else:
                    rec.setdefault(key, v)
            if not any(rec.values()):
                continue
            if not rec.get("plate_path"):
                raise ShotCsvError(f"row {n}: no plate_path")
            r = ShotRow(
                row=n,
                plate_path=os.path.expanduser(rec["plate_path"]),
                brief=rec.get("brief", ""),
                shot=rec.get("shot", ""),
                elements_dir=os.path.expanduser(rec.get("elements", "")),
                colourspace=rec.get("colourspace") or "auto",
                first_frame=_int(rec.get("first_frame", ""), "first_frame", n),
                last_frame=_int(rec.get("last_frame", ""), "last_frame", n),
                spend_cap_shot=_float(rec.get("spend_cap_shot", ""), "spend_cap_shot", n),
            )
            if r.shot:
                r.shot_source = "csv"
            rows.append(r)
    if not rows:
        raise ShotCsvError(f"{path.name} has no shot rows")
    return rows


def _same_plate(a: str, b: str) -> bool:
    return bool(a) and bool(b) and os.path.normpath(os.path.expanduser(a)) == os.path.normpath(os.path.expanduser(b))


def plan_rows(rows: list[ShotRow], project_code: str, check_files: bool = True,
              existing: list[dict[str, Any]] | None = None) -> list[ShotRow]:
    """Give every row a shot name and scene, find element folders, and check the files exist.

    Names from the CSV or from the plate's name are kept; the rest count up in steps of 10 per scene
    after the highest number already used in that scene, so nothing collides.

    `existing` = the show's shots already ingested (project.json records). Adding to a show never
    overwrites them: a row with the same source plate IS that shot (kept as it is); a row named
    (CSV shot column or plate file name) as an existing shot with a DIFFERENT plate is a new plate
    for that shot (shot_source "new_plate": ingested as the next plate version, and everything after
    it runs again into new versions); the counter carries on after the show's highest shot.
    """
    code = project_code_of(project_code)
    used: dict[str, set[int]] = {}
    old = {str(s.get("shot")): s for s in existing or [] if s.get("shot")}
    for name in old:
        m = re.match(rf"^{re.escape(code)}_(\d{{3}})_(\d{{4}})$", name)
        if m:
            used.setdefault(m.group(1), set()).add(int(m.group(2)))
    for r in rows:
        same = next((n for n, s in old.items() if _same_plate(s.get("source_plate", ""), r.plate_path)), None)
        if same:  # this plate is already a shot of the show
            if r.shot and r.shot != same:
                r.warnings.append(f"plate already in the show as {same}; kept that name")
            r.shot, r.shot_source = same, "existing"
            m = re.match(rf"^{re.escape(code)}_(\d{{3}})_", same)
            r.scene = m.group(1) if m else (r.scene or "001")
            continue
        if r.shot:
            if r.shot in old:
                r.shot_source = "new_plate"
                r.warnings.append(f"new plate for {r.shot}: ingested as the next plate version; its tasks run again")
            m = re.match(rf"^{re.escape(code)}_(\d{{3}})_(\d{{4}})$", r.shot)
            if m:
                r.scene = m.group(1)
                used.setdefault(r.scene, set()).add(int(m.group(2)))
            continue
        found = code_from_name(r.plate_path, code)
        if found:
            scene, shot = found
            scene = scene or scene_from_name(r.plate_path) or "001"
            name = shot_name(code, scene, shot)
            r.scene, r.shot, r.shot_source = scene, name, "name"
            if name in old:
                r.shot_source = "new_plate"
                r.warnings.append(f"new plate for {name}: ingested as the next plate version; its tasks run again")
            used.setdefault(r.scene, set()).add(int(shot))
    for r in rows:
        if r.shot:
            continue
        r.scene = scene_from_name(r.plate_path) or "001"
        taken = used.setdefault(r.scene, set())
        nxt = (max(taken) // STEP + 1) * STEP if taken else STEP
        while nxt in taken:
            nxt += STEP
        taken.add(nxt)
        r.shot = shot_name(code, r.scene, f"{nxt:04d}")
        r.shot_source = "counter"
    names = [r.shot for r in rows]
    dupes = sorted({s for s in names if names.count(s) > 1})
    if dupes:
        raise ShotCsvError(f"two rows have the same shot name: {', '.join(dupes)} (set the shot column for one)")
    for r in rows:
        if check_files and not plate_exists(r.plate_path):
            raise ShotCsvError(f"row {r.row} ({r.shot}): plate not found: {r.plate_path}")
        if r.elements_dir:
            if check_files and not os.path.isdir(r.elements_dir):
                raise ShotCsvError(f"row {r.row} ({r.shot}): elements folder not found: {r.elements_dir}")
        elif check_files:
            r.elements_dir = find_elements_folder(r)
            if r.elements_dir:
                r.warnings.append(f"elements found by search: {r.elements_dir}")
        if r.elements_dir and os.path.isdir(r.elements_dir):
            r.elements = _media_files(Path(r.elements_dir))
            if not r.elements:
                r.warnings.append(f"elements folder has no media files: {r.elements_dir}")
        if not r.brief:
            r.warnings.append("no brief: only Denoise, Lens and Compositing can be planned")
        if r.first_frame is not None and r.last_frame is not None and r.last_frame < r.first_frame:
            raise ShotCsvError(f"row {r.row} ({r.shot}): last_frame is before first_frame")
    return rows


def read_shot_csv(csv_path: str | os.PathLike[str], project_code: str, check_files: bool = True,
                  existing: list[dict[str, Any]] | None = None) -> list[ShotRow]:
    """Read and complete the Kickoff CSV in one call (`existing`: the show's shots, see plan_rows)."""
    return plan_rows(read_rows(csv_path), project_code, check_files=check_files, existing=existing)
