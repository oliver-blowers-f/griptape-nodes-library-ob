"""Fetch what a descriptor needs: pinned weight files, a pinned Hugging Face snapshot, extra packages.

Everything is checked before it is used: url files by sha256, Hugging Face snapshots by commit.
Downloads land in $OB_TOOLING_MODELS (default ~/.cache/ob_tooling/models), shared with Denoise (NAFNet).
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import logging
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ob_tools.core.model_runner.descriptor import (
    ALLOWED_PIP,
    Descriptor,
    FileSpec,
    library_root,
    requirement_name,
)

logger = logging.getLogger("ob_tooling")


class SourceError(RuntimeError):
    """Weights, code or packages that couldn't be fetched or didn't check out."""


def models_dir() -> Path:
    env = os.environ.get("OB_TOOLING_MODELS")
    return Path(env).expanduser() if env else Path.home() / ".cache" / "ob_tooling" / "models"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


_lock = threading.Lock()


def download(url: str, target: Path, sha256: str = "") -> str:
    """Download `url` to `target` (atomically). Checks `sha256` if given; returns the file's sha256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".part")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        logger.info("Downloading %s to %s", url, target)
        urllib.request.urlretrieve(url, tmp)  # noqa: S310 - https only, checked by the descriptor
        got = sha256_of(tmp)
        if sha256 and got != sha256:
            raise SourceError(f"{target.name} downloaded with checksum {got}, expected {sha256}. Not used.")
        tmp.replace(target)
        return got
    except SourceError:
        raise
    except Exception as e:
        raise SourceError(f"Could not download {url}: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)


def ensure_file(spec: FileSpec) -> Path:
    """The pinned file, downloaded on first use. A cached file is re-hashed once per process."""
    target = models_dir() / spec.filename
    with _lock:
        if target.is_file():
            if spec.sha256 and str(target) not in _verified and sha256_of(target) != spec.sha256:
                raise SourceError(
                    f"{target} doesn't match the sha256 in the descriptor. Delete it to download it again."
                )
            _verified.add(str(target))
            return target
        download(spec.url, target, spec.sha256)
        _verified.add(str(target))
        return target


_verified: set[str] = set()


# --- Packages --------------------------------------------------------------------------------


def missing_packages(reqs: tuple[str, ...] | list[str]) -> list[str]:
    missing = []
    for req in reqs:
        try:
            importlib.metadata.version(requirement_name(req))
        except importlib.metadata.PackageNotFoundError:
            missing.append(req)
    return missing


def _venv_python() -> Path | None:
    """The library's own venv (Griptape makes one in the library folder), if there is one."""
    root = library_root() / ".venv"
    for candidate in (root / "bin" / "python", root / "Scripts" / "python.exe"):
        if candidate.exists():
            return candidate
    return None


def ensure_packages(reqs: tuple[str, ...] | list[str]) -> list[str]:
    """Install allowed packages that aren't there yet, into the library's venv. Returns what was installed."""
    missing = missing_packages(reqs)
    if not missing:
        return []
    refused = [r for r in missing if requirement_name(r) not in ALLOWED_PIP]
    if refused:
        raise SourceError(f"Packages not on the allowed list: {', '.join(refused)}")
    target = _venv_python() or Path(sys.executable)
    cmd = [sys.executable, "-m", "uv", "pip", "install", *missing, "--python", str(target)]
    logger.info("Installing %s into %s", " ".join(missing), target)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)  # noqa: S603
    except Exception as e:  # noqa: BLE001
        raise SourceError(f"Could not run uv to install {', '.join(missing)}: {e}") from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-6:]
        raise SourceError(f"Installing {', '.join(missing)} failed: " + " | ".join(tail))
    importlib.invalidate_caches()
    return missing


# --- Hugging Face ------------------------------------------------------------------------------


def hf_snapshot(repo: str, revision: str) -> Path:
    """Download (or reuse) the repo at a pinned commit. Returns its local folder."""
    ensure_packages(["huggingface-hub"])
    from huggingface_hub import snapshot_download

    try:
        return Path(snapshot_download(repo_id=repo, revision=revision, cache_dir=str(models_dir() / "hf")))
    except Exception as e:  # noqa: BLE001
        raise SourceError(f"Could not download {repo}@{revision[:10]} from Hugging Face: {e}") from e


@dataclass(frozen=True)
class Resolved:
    """What a wrapper's load() gets: the descriptor and the local copies of its pinned sources."""

    descriptor: Descriptor
    files: dict[str, Path]
    snapshot: Path | None


def resolve(desc: Descriptor) -> Resolved:
    ensure_packages(desc.extra_pip)
    files: dict[str, Path] = {}
    snapshot = None
    if desc.source.kind == "url":
        for f in desc.source.files:
            files[f.name] = ensure_file(f)
    elif desc.source.kind == "hf":
        snapshot = hf_snapshot(desc.source.repo, desc.source.revision)
    return Resolved(descriptor=desc, files=files, snapshot=snapshot)
