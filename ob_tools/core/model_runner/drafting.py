"""Drafting descriptors with an agent: build the prompt, then check and pin what it wrote.

The agent only drafts. Hashes and commits are always looked up here, never taken from the agent,
and the result is saved to models/drafts/ for a person to review before it can run.
"""

from __future__ import annotations

import copy
import datetime as dt
import importlib
import inspect
import pkgutil
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ob_tools.core.model_runner import descriptor as dsc
from ob_tools.core.model_runner import source

_HF = re.compile(r"^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf\.co)/(?!spaces/|datasets/)([\w.-]+/[\w.-]+)")
_GH = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/|$)")
_REPO_ID = re.compile(r"^[\w.-]+/[\w.-]+$")
README_LIMIT = 12_000


@dataclass
class ModelPage:
    kind: str  # hf | github | unknown
    ref: str
    facts: dict[str, Any] = field(default_factory=dict)
    readme: str = ""
    problems: list[str] = field(default_factory=list)


def parse_model_ref(text: str) -> tuple[str, str]:
    text = text.strip()
    if m := _HF.match(text):
        return "hf", m.group(1)
    if m := _GH.match(text):
        return "github", m.group(1)
    if _REPO_ID.match(text):
        return "hf", text
    return "unknown", text


def fetch_page(ref_text: str) -> ModelPage:
    kind, ref = parse_model_ref(ref_text)
    page = ModelPage(kind=kind, ref=ref)
    if kind == "hf":
        try:
            source.ensure_packages(["huggingface-hub"])
            from huggingface_hub import HfApi, hf_hub_download

            info = HfApi().model_info(ref, files_metadata=True)
            card = info.card_data.to_dict() if getattr(info, "card_data", None) else {}
            page.facts = {
                "repo": ref,
                "latest_commit": info.sha,
                "license": card.get("license")
                or next((t[8:] for t in info.tags or [] if t.startswith("license:")), ""),
                "pipeline_tag": info.pipeline_tag,
                "library_name": getattr(info, "library_name", None),
                "tags": list(info.tags or [])[:30],
                "files": [
                    {"path": s.rfilename, "size_mb": round((s.size or 0) / 1e6, 1)} for s in (info.siblings or [])
                ][:80],
            }
            try:
                readme = Path(hf_hub_download(ref, "README.md", revision=info.sha)).read_text(encoding="utf-8")
                page.readme = readme[:README_LIMIT]
            except Exception as e:  # noqa: BLE001
                page.problems.append(f"no README: {e}")
        except Exception as e:  # noqa: BLE001
            page.problems.append(f"couldn't read {ref} from Hugging Face: {e}")
    elif kind == "github":
        for branch in ("HEAD", "main", "master"):
            url = f"https://raw.githubusercontent.com/{ref}/{branch}/README.md"
            try:
                with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 - fixed https host
                    page.readme = r.read().decode("utf-8", "replace")[:README_LIMIT]
                break
            except Exception as e:  # noqa: BLE001
                err = e
        else:
            page.problems.append(f"couldn't read the README of {ref}: {err}")
        page.facts = {"github_repo": ref}
    else:
        page.problems.append("not a Hugging Face or GitHub link; the agent only has your notes to go on")
    return page


def wrappers() -> list[tuple[str, str]]:
    """(entry, first line of its docstring) for every wrapper function in ob_tools.models."""
    import ob_tools.models as pkg

    found = []
    for mod in pkgutil.iter_modules(pkg.__path__):
        try:
            module = importlib.import_module(f"{pkg.__name__}.{mod.name}")
        except Exception:  # noqa: BLE001,S112 - a wrapper needing a missing package is still listed below
            found.append((f"{pkg.__name__}.{mod.name}:load", "(needs extra packages to import)"))
            continue
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if fn.__module__ != module.__name__ or name.startswith("_"):
                continue
            params = list(inspect.signature(fn).parameters)
            if params[:1] == ["resolved"]:
                doc = (inspect.getdoc(fn) or inspect.getdoc(module) or "").splitlines()
                found.append((f"{module.__name__}:{name}", doc[0] if doc else ""))
    return found


def build_prompt(page: ModelPage, notes: str = "") -> str:
    example = (dsc.library_root() / "models" / "nafnet-sidd-w64.yaml").read_text(encoding="utf-8")
    wrapper_lines = "\n".join(f"- {e}: {d}" for e, d in wrappers())
    facts = yaml.safe_dump(page.facts, sort_keys=False) if page.facts else "(none)"
    problems = "\n".join(f"- {p}" for p in page.problems) or "- none"
    return f"""You are drafting a model descriptor for the OB TOOLING "Model Runner" Griptape node.
A descriptor is one YAML file that says where a PyTorch model's weights come from, which wrapper
in the library loads it, what it takes and returns, and which settings the node shows.

# The model
Link: {page.ref} ({page.kind})
What the user wants it for: {notes.strip() or "(not given)"}

Facts read from the model page:
{facts}
Problems reading the page:
{problems}

Model card / README (may be cut short):
<<<README
{page.readme or "(none)"}
README>>>

# Descriptor format
{dsc.__doc__}

# Wrappers that exist in the library
{wrapper_lines}

# Allowed extra packages
{", ".join(sorted(dsc.ALLOWED_PIP))}

# A complete, working example
```yaml
{example}```

# Rules
1. Reply with exactly one ```yaml block and nothing after it. Comments in the YAML are welcome.
2. Never write a sha256 or a commit hash yourself. For source kind url leave sha256 empty; for
   source kind hf set revision to the branch name (usually main). They are pinned later by code.
3. Prefer source kind hf for Hugging Face models. Only set trust_remote_code: true if the model
   card says the model needs it.
4. Use an existing wrapper only if it really fits this model's inputs, outputs and preprocessing.
   Otherwise set entry to ob_tools.models.<id with _ instead of ->_entry:load and put the comment
   "# NEEDS WRAPPER: <one line on what the wrapper must do>" on the line above entry.
5. io.kind is image_to_image (the model returns a new image) or image_to_matte (it returns a
   0-1 matte). If it is neither, say so in a YAML comment at the top and still fill in the rest.
6. io.colourspace: ACEScct for restoration models trained on camera images, "sRGB Encoded
   Rec.709 (sRGB)" for models trained on ordinary photos (most segmentation and matting models).
7. Copy the licence from the model card exactly. If the weights have a different licence from the
   code, give the weights' licence and mention both in a comment.
8. Only list params the wrapper will actually use, with sensible min and max.
"""


# --- Validation and pinning -----------------------------------------------------------------------


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    pinned: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def text(self) -> str:
        parts = []
        for title, items in (
            ("Problems", self.errors),
            ("Pinned", self.pinned),
            ("Warnings", self.warnings),
            ("Notes", self.notes),
        ):
            if items:
                parts.append(title + ":\n" + "\n".join(f"- {i}" for i in items))
        return "\n\n".join(parts) or "No problems found."


def _hf_pin(repo: str, revision: str) -> tuple[str, str]:
    source.ensure_packages(["huggingface-hub"])
    from huggingface_hub import HfApi

    info = HfApi().model_info(repo, revision=revision or "main")
    card = info.card_data.to_dict() if getattr(info, "card_data", None) else {}
    licence = card.get("license") or next((t[8:] for t in info.tags or [] if t.startswith("license:")), "")
    return info.sha, str(licence or "")


def validate(text: str, *, online: bool = True) -> tuple[dict | None, Report]:  # noqa: C901, PLR0912, PLR0915
    """Check a drafted descriptor and pin its sources. Returns (pinned data or None, report)."""
    rep = Report()
    try:
        raw = yaml.safe_load(dsc.strip_fences(text))
    except yaml.YAMLError as e:
        rep.errors.append(f"not valid YAML: {e}")
        return None, rep
    try:
        draft = dsc.parse(raw, source="draft", strict=False)
    except dsc.DescriptorError as e:
        rep.errors += e.problems
        return None, rep
    rep.warnings += list(draft.warnings)
    data = copy.deepcopy(raw)
    src = data.get("source") or {}

    if online and draft.source.kind == "hf":
        try:
            sha, licence = _hf_pin(draft.source.repo, draft.source.revision)
            if sha != draft.source.revision:
                rep.pinned.append(f"revision '{draft.source.revision or 'main'}' -> {sha}")
            src["revision"] = sha
            if licence and licence.lower() not in draft.license.lower():
                rep.warnings.append(f"the model card says licence '{licence}', the draft says '{draft.license}'")
        except Exception as e:  # noqa: BLE001
            rep.errors.append(f"couldn't look up {draft.source.repo} on Hugging Face: {e}")
    if online and draft.source.kind == "url":
        for i, f in enumerate(draft.source.files):
            if f.sha256:
                rep.notes.append(f"{f.filename}: sha256 given, checked when the model first runs")
                continue
            target = source.models_dir() / f.filename
            try:
                got = source.sha256_of(target) if target.is_file() else source.download(f.url, target)
            except Exception as e:  # noqa: BLE001
                rep.errors.append(f"couldn't download {f.url} to hash it: {e}")
                continue
            src["files"][i]["sha256"] = got
            rep.pinned.append(f"{f.filename} sha256 {got}")
    if not online:
        rep.notes.append("online checks skipped: hashes and commits are not pinned")

    try:
        runtime_entry = draft.entry.partition(":")
        module = importlib.import_module(runtime_entry[0])
        if not callable(getattr(module, runtime_entry[2], None)):
            rep.warnings.append(f"{runtime_entry[0]} has no '{runtime_entry[2]}': wrapper code needed")
    except ModuleNotFoundError:
        rep.warnings.append(
            f"wrapper {draft.entry} doesn't exist yet: the model can't run until it's written in ob_tools/models/"
        )
    except Exception as e:  # noqa: BLE001
        rep.notes.append(f"wrapper {draft.entry} needs packages that aren't installed yet ({e})")
    if "NEEDS WRAPPER" in text:
        rep.warnings.append("the agent marked this model as needing new wrapper code")
    missing = source.missing_packages(draft.extra_pip)
    if missing:
        rep.notes.append(f"will install on first run: {', '.join(missing)}")
    if draft.id in dsc.scan().models:
        rep.warnings.append(f"a model with id '{draft.id}' is already in models/; moving this up replaces it")

    try:
        dsc.parse(data, source="draft", strict=True)
    except dsc.DescriptorError as e:
        rep.errors += [p for p in e.problems if p not in rep.errors]
    rep.warnings = [w for w in rep.warnings if w not in rep.errors]
    return data, rep


def save_draft(data: dict, report: Report, folder: Path | None = None) -> Path:
    folder = folder or dsc.drafts_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{data['id']}.yaml"
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    header = [
        f"# DRAFT written by Validate Model Descriptor, {stamp}.",
        "# Review it (licence, entry, io, params), then move it up to models/ and commit it.",
    ]
    header += [f"# Warning: {w}" for w in report.warnings]
    header += [f"# Problem: {e}" for e in report.errors]
    path.write_text("\n".join(header) + "\n" + dsc.to_yaml(data), encoding="utf-8")
    return path
