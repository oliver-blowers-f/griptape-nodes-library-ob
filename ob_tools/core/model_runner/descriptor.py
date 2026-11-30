"""Model descriptors: one YAML file per model, describing where its weights come from, which
wrapper loads it, what it takes and returns, and the settings the Model Runner node should show.

Only descriptors in the library's `models/` folder (or $OB_TOOLING_DESCRIPTORS) are offered by the
node, so adding a model is a reviewed commit, never a value typed into a workflow. Drafts written
by the Validate Model Descriptor node go to `models/drafts/` and are not offered until moved up.

    id: nafnet-sidd-w64            # unique, lowercase letters, digits, - and _
    name: Denoise (NAFNet SIDD)
    license: MIT
    source:                        # where the weights (and any remote code) come from
      kind: url                    # url | hf | none
      files:                       # kind url: every file pinned by sha256
        - {name: weights, url: https://..., sha256: <64 hex>, filename: NAFNet-SIDD-width64.pth}
      # kind hf: repo: owner/name, revision: <40 hex commit>, trust_remote_code: false
    entry: ob_tools.models.nafnet_entry:load   # wrapper in this library that builds the model
    extra_pip: []                  # extra packages, only from ALLOWED_PIP
    devices: [mps, cuda, cpu]
    dtype: float32                 # float32 | float16
    io:
      kind: image_to_image         # image_to_image | image_to_matte
      colourspace: ACEScct         # OCIO colourspace the model wants its pixels in
      tile: 0                      # >0: the runner splits frames into tiles of this size
      tile_overlap: 32
      clip: [0, 1]                 # clip values to this range before the model (null: no clip)
      output_layer: matte          # image_to_matte: EXR layer the matte is written to
    params:
      - {name: strength, type: float, default: 1.0, min: 0, max: 1, help: "0 = source, 1 = full result"}
      - {name: mode, type: choice, default: fast, choices: [fast, best]}
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

KINDS_IO = ("image_to_image", "image_to_matte")
KINDS_SOURCE = ("url", "hf", "none")
PARAM_TYPES = ("float", "int", "bool", "str", "choice")
DEVICES = ("mps", "cuda", "cpu")
DTYPES = ("float32", "float16")
ENTRY_PREFIX = "ob_tools.models."

# Packages a descriptor may ask for. Anything else is refused, so a descriptor can't pull in
# something unexpected. Extend this list in a reviewed commit.
ALLOWED_PIP = frozenset(
    {
        "accelerate",
        "einops",
        "huggingface-hub",
        "kornia",
        "opencv-python-headless",
        "safetensors",
        "scikit-image",
        "scipy",
        "timm",
        "transformers",
    }
)

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_ENTRY = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_RESERVED_PARAMS = frozenset({"model", "input", "device", "mix"})


class DescriptorError(ValueError):
    """A descriptor that can't be used. `problems` lists every issue found."""

    def __init__(self, problems: list[str], source: str = "") -> None:
        self.problems = problems
        where = f"{source}: " if source else ""
        super().__init__(where + "; ".join(problems))


@dataclass(frozen=True)
class FileSpec:
    name: str
    url: str
    sha256: str
    filename: str


@dataclass(frozen=True)
class SourceSpec:
    kind: str = "none"
    files: tuple[FileSpec, ...] = ()
    repo: str = ""
    revision: str = ""
    trust_remote_code: bool = False


@dataclass(frozen=True)
class IOSpec:
    kind: str = "image_to_image"
    colourspace: str = "ACEScct"
    tile: int = 0
    tile_overlap: int = 32
    clip: tuple[float, float] | None = (0.0, 1.0)
    output_layer: str = "matte"


@dataclass(frozen=True)
class ParamSpec:
    name: str
    type: str
    default: Any
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""
    label: str = ""

    @property
    def node_name(self) -> str:
        """The parameter's name on the node: prefixed so it can't clash with the fixed ones."""
        return PARAM_PREFIX + self.name


PARAM_PREFIX = "m_"


@dataclass(frozen=True)
class Descriptor:
    id: str
    name: str
    license: str
    source: SourceSpec
    entry: str
    io: IOSpec
    params: tuple[ParamSpec, ...] = ()
    extra_pip: tuple[str, ...] = ()
    devices: tuple[str, ...] = DEVICES
    dtype: str = "float32"
    description: str = ""
    path: Path | None = field(default=None, compare=False)
    warnings: tuple[str, ...] = field(default=(), compare=False)

    def summary(self) -> str:
        src = self.source
        if src.kind == "hf":
            where = f"Hugging Face {src.repo} @ {src.revision[:10]}"
        elif src.kind == "url":
            where = ", ".join(f.filename for f in src.files) or "no files"
        else:
            where = "no download"
        lines = [
            self.name,
            f"{self.io.kind.replace('_', ' ')} · licence {self.license or 'unknown'} · {where}",
        ]
        if self.description:
            lines.append(self.description)
        return "\n".join(lines)


def requirement_name(req: str) -> str:
    m = _REQ_NAME.match(req)
    return m.group(1).lower().replace("_", "-") if m else ""


# --- Parsing ---------------------------------------------------------------------------------


def _num(value: Any, label: str, problems: list[str]) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{label} must be a number, got {value!r}")
        return None
    return float(value)


def _param(raw: Any, index: int, problems: list[str]) -> ParamSpec | None:  # noqa: C901, PLR0912
    where = f"params[{index}]"
    if not isinstance(raw, dict):
        problems.append(f"{where} must be a mapping")
        return None
    name = str(raw.get("name", ""))
    if not _PARAM_NAME.match(name):
        problems.append(f"{where}.name '{name}' must be lowercase letters, digits and _ (no spaces)")
        return None
    if name in _RESERVED_PARAMS:
        problems.append(f"{where}.name '{name}' is reserved by the node")
        return None
    ptype = str(raw.get("type", ""))
    if ptype not in PARAM_TYPES:
        problems.append(f"{where} '{name}': type must be one of {', '.join(PARAM_TYPES)}")
        return None
    lo = _num(raw.get("min"), f"{where}.min", problems)
    hi = _num(raw.get("max"), f"{where}.max", problems)
    choices = tuple(str(c) for c in raw.get("choices") or ())
    default = raw.get("default")
    if ptype == "float":
        default = _num(0.0 if default is None else default, f"{where}.default", problems)
    elif ptype == "int":
        if default is None:
            default = 0
        if isinstance(default, bool) or not isinstance(default, int):
            problems.append(f"{where}.default must be a whole number")
    elif ptype == "bool":
        default = bool(default)
    elif ptype == "choice":
        if not choices:
            problems.append(f"{where} '{name}': a choice needs a choices list")
            return None
        default = str(choices[0] if default is None else default)
        if default not in choices:
            problems.append(f"{where} '{name}': default '{default}' isn't one of its choices")
    else:
        default = "" if default is None else str(default)
    if lo is not None and hi is not None and lo > hi:
        problems.append(f"{where} '{name}': min is above max")
    return ParamSpec(
        name=name,
        type=ptype,
        default=default,
        min=lo,
        max=hi,
        choices=choices,
        help=str(raw.get("help") or ""),
        label=str(raw.get("label") or ""),
    )


def _source(raw: Any, problems: list[str], warnings: list[str], *, strict: bool) -> SourceSpec:  # noqa: C901
    if raw is None:
        return SourceSpec()
    if not isinstance(raw, dict):
        problems.append("source must be a mapping")
        return SourceSpec()
    kind = str(raw.get("kind", "none"))
    if kind not in KINDS_SOURCE:
        problems.append(f"source.kind must be one of {', '.join(KINDS_SOURCE)}")
        return SourceSpec()
    if kind == "url":
        files = []
        for i, f in enumerate(raw.get("files") or []):
            if not isinstance(f, dict):
                problems.append(f"source.files[{i}] must be a mapping")
                continue
            url = str(f.get("url", ""))
            sha = str(f.get("sha256") or "").lower()
            name = str(f.get("name") or f"file{i}")
            filename = str(f.get("filename") or url.split("?")[0].rsplit("/", 1)[-1])
            if not url.startswith("https://"):
                problems.append(f"source.files[{i}].url must be an https URL")
            if not _SHA256.match(sha):
                (problems if strict else warnings).append(
                    f"source.files[{i}] ('{name}') has no sha256 yet: run Validate Model Descriptor to pin it"
                )
            if not filename or "/" in filename or filename.startswith("."):
                problems.append(f"source.files[{i}].filename '{filename}' isn't a plain file name")
            files.append(FileSpec(name=name, url=url, sha256=sha, filename=filename))
        if not files:
            problems.append("source.kind url needs at least one file")
        return SourceSpec(kind="url", files=tuple(files))
    if kind == "hf":
        repo = str(raw.get("repo", ""))
        rev = str(raw.get("revision") or "")
        trust = bool(raw.get("trust_remote_code", False))
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            problems.append(f"source.repo '{repo}' must look like owner/name")
        if not _COMMIT.match(rev):
            (problems if strict else warnings).append(
                f"source.revision '{rev or '(empty)'}' isn't a pinned 40-character commit: "
                "run Validate Model Descriptor to pin it"
            )
        return SourceSpec(kind="hf", repo=repo, revision=rev, trust_remote_code=trust)
    return SourceSpec()


def _io(raw: Any, problems: list[str]) -> IOSpec:
    if not isinstance(raw, dict):
        problems.append("io must be a mapping")
        return IOSpec()
    kind = str(raw.get("kind", ""))
    if kind not in KINDS_IO:
        problems.append(f"io.kind '{kind}' isn't supported yet; use one of {', '.join(KINDS_IO)}")
    clip = raw.get("clip", [0, 1])
    clip_t = None
    if clip is not None:
        if isinstance(clip, (list, tuple)) and len(clip) == 2:  # noqa: PLR2004
            lo, hi = _num(clip[0], "io.clip", problems), _num(clip[1], "io.clip", problems)
            clip_t = (lo or 0.0, hi if hi is not None else 1.0)
        else:
            problems.append("io.clip must be [low, high] or null")
    tile = raw.get("tile", 0)
    overlap = raw.get("tile_overlap", 32)
    if not isinstance(tile, int) or tile < 0:
        problems.append("io.tile must be 0 or a positive whole number")
        tile = 0
    if not isinstance(overlap, int) or overlap < 0:
        problems.append("io.tile_overlap must be a whole number")
        overlap = 32
    layer = str(raw.get("output_layer") or "matte")
    if not re.match(r"^[A-Za-z_][\w]*$", layer):
        problems.append(f"io.output_layer '{layer}' must be letters, digits and _")
    return IOSpec(
        kind=kind,
        colourspace=str(raw.get("colourspace") or raw.get("colorspace") or "ACEScct"),
        tile=tile,
        tile_overlap=overlap,
        clip=clip_t,
        output_layer=layer,
    )


def parse(data: Any, *, source: str = "", strict: bool = True) -> Descriptor:  # noqa: C901, PLR0912
    """Build a Descriptor from parsed YAML. `strict=False` lets unpinned hashes and revisions through
    as warnings (for drafts that Validate Model Descriptor is about to pin)."""
    problems: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        raise DescriptorError(["the file must be a YAML mapping"], source)
    did = str(data.get("id", ""))
    if not _ID.match(did):
        problems.append(f"id '{did}' must be 2-64 lowercase letters, digits, - or _")
    name = str(data.get("name") or did)
    entry = str(data.get("entry", ""))
    if not _ENTRY.match(entry):
        problems.append(f"entry '{entry}' must look like ob_tools.models.module:function")
    elif not entry.startswith(ENTRY_PREFIX):
        problems.append(f"entry must be a wrapper inside this library ({ENTRY_PREFIX}...), not '{entry}'")
    src = _source(data.get("source"), problems, warnings, strict=strict)
    if src.trust_remote_code and src.kind == "hf" and not _COMMIT.match(src.revision) and strict:
        problems.append("trust_remote_code needs a pinned revision")
    io = _io(data.get("io"), problems)
    params = []
    seen = set()
    for i, raw in enumerate(data.get("params") or []):
        p = _param(raw, i, problems)
        if p is None:
            continue
        if p.name in seen:
            problems.append(f"params: '{p.name}' is listed twice")
            continue
        seen.add(p.name)
        params.append(p)
    extra = tuple(str(x) for x in data.get("extra_pip") or ())
    for req in extra:
        if requirement_name(req) not in ALLOWED_PIP:
            problems.append(f"extra_pip '{req}' isn't on the allowed list ({', '.join(sorted(ALLOWED_PIP))})")
    devices = tuple(str(d) for d in data.get("devices") or DEVICES)
    bad = [d for d in devices if d not in DEVICES]
    if bad:
        problems.append(f"devices {bad} aren't known; use {', '.join(DEVICES)}")
    dtype = str(data.get("dtype") or "float32")
    if dtype not in DTYPES:
        problems.append(f"dtype must be one of {', '.join(DTYPES)}")
    licence = str(data.get("license") or data.get("licence") or "")
    if not licence:
        warnings.append("no licence given: check it before using the model on client work")
    if problems:
        raise DescriptorError(problems, source)
    return Descriptor(
        id=did,
        name=name,
        license=licence,
        source=src,
        entry=entry,
        io=io,
        params=tuple(params),
        extra_pip=extra,
        devices=devices,
        dtype=dtype,
        description=str(data.get("description") or ""),
        warnings=tuple(warnings),
    )


def strip_fences(text: str) -> str:
    """The YAML inside an agent's reply: the first ```yaml block if there is one, else the text."""
    m = re.search(r"```(?:ya?ml)?\s*\n(.*?)```", text, flags=re.S | re.I)
    return m.group(1) if m else text


def loads(text: str, *, source: str = "", strict: bool = True) -> Descriptor:
    try:
        data = yaml.safe_load(strip_fences(text))
    except yaml.YAMLError as e:
        raise DescriptorError([f"not valid YAML: {e}"], source) from e
    return parse(data, source=source, strict=strict)


def load(path: Path) -> Descriptor:
    d = loads(path.read_text(encoding="utf-8"), source=path.name)
    return Descriptor(**{**d.__dict__, "path": path})


def to_yaml(data: dict) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110)


# --- Finding descriptors -----------------------------------------------------------------------


def library_root() -> Path:
    return Path(__file__).resolve().parents[3]


def descriptor_dirs() -> list[Path]:
    """`models/` in the library, plus any folders in $OB_TOOLING_DESCRIPTORS (os.pathsep separated)."""
    dirs = [library_root() / "models"]
    extra = os.environ.get("OB_TOOLING_DESCRIPTORS", "")
    dirs += [Path(p).expanduser() for p in extra.split(os.pathsep) if p.strip()]
    return dirs


def drafts_dir() -> Path:
    return library_root() / "models" / "drafts"


@dataclass(frozen=True)
class Catalogue:
    models: dict[str, Descriptor]
    broken: dict[str, str]  # file name -> why it can't be used


def scan(dirs: list[Path] | None = None) -> Catalogue:
    models: dict[str, Descriptor] = {}
    broken: dict[str, str] = {}
    for d in dirs if dirs is not None else descriptor_dirs():
        if not d.is_dir():
            continue
        for path in sorted([*d.glob("*.yaml"), *d.glob("*.yml")]):
            try:
                desc = load(path)
            except (DescriptorError, OSError) as e:
                broken[path.name] = str(e)
                continue
            if desc.id in models:
                broken[path.name] = f"id '{desc.id}' is already used by {models[desc.id].path}"
                continue
            models[desc.id] = desc
    return Catalogue(models=models, broken=broken)
