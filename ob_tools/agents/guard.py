"""Path guard for agent file tools: read inside read roots, create NEW files inside write roots.

There is no delete, rename or overwrite anywhere in the agent tools; the guard is the one place that
decides, and every refusal is written to <root>/_agents/audit/<role>.jsonl.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path


class Refused(PermissionError):
    pass


def _real(p: str | Path) -> Path:
    # realpath of the deepest existing parent + the rest, so a symlink can't lead outside a root.
    p = Path(os.path.expanduser(str(p)))
    if not p.is_absolute():
        raise Refused(f"use an absolute path, got {p}")
    existing = p
    rest: list[str] = []
    while not existing.exists() and existing != existing.parent:
        rest.insert(0, existing.name)
        existing = existing.parent
    out = Path(os.path.realpath(existing))
    for part in rest:
        if part in ("..", "."):
            raise Refused(f"no '..' or '.' in paths: {p}")
        out = out / part
    return out


def _inside(p: Path, roots: list[Path]) -> bool:
    return any(p == r or r in p.parents for r in roots)


@dataclass
class Scope:
    role: str
    read_roots: list[Path]
    write_roots: list[Path]
    audit_dir: Path | None = None
    refusals: list[dict] = field(default_factory=list)

    @classmethod
    def make(cls, role: str, read_roots, write_roots, audit_dir: Path | None = None) -> "Scope":
        reals = lambda xs: [Path(os.path.realpath(os.path.expanduser(str(x)))) for x in xs]  # noqa: E731
        w = reals(write_roots)
        # Anything an agent may write it may also read back.
        return cls(role, reals(read_roots) + w, w, audit_dir)

    def narrowed(self, write_roots) -> "Scope":
        """Scope for one work order: writing only inside the given folders (which must be inside read roots)."""
        w = [_real(x) for x in write_roots]
        for x in w:
            if not _inside(x, self.read_roots):
                raise Refused(f"{x} is outside what {self.role} may read")
        return Scope(self.role, self.read_roots + w, w, self.audit_dir, self.refusals)

    def _refuse(self, action: str, path, why: str) -> None:
        entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "role": self.role, "action": action,
                 "path": str(path), "why": why}
        self.refusals.append(entry)
        if self.audit_dir:
            try:
                self.audit_dir.mkdir(parents=True, exist_ok=True)
                with open(self.audit_dir / f"{self.role}.jsonl", "a") as f:
                    f.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        raise Refused(f"{self.role} may not {action} {path}: {why}")

    def can_read(self, path) -> Path:
        try:
            p = _real(path)
        except Refused as e:
            self._refuse("read", path, str(e))
        if not _inside(p, self.read_roots):
            self._refuse("read", p, "outside this role's read folders")
        return p

    def can_create(self, path) -> Path:
        try:
            p = _real(path)
        except Refused as e:
            self._refuse("write", path, str(e))
        if not _inside(p, self.write_roots):
            self._refuse("write", p, "outside this role's write folders")
        if p.exists():
            self._refuse("write", p, "file exists; agents never overwrite, write a new version instead")
        return p
