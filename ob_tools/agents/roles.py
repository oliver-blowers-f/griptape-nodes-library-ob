"""Role settings: model, Ollama host, and which parts of the studio a role may read and write.

Defaults live here; a studio can override any field in <root>/_agents/roles.json, e.g.
{"artist": {"model": "qwen3.8:27b"}}. Paths in the file may use {root}.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

ROLES = ("supervisor", "artist", "wrangler")
DEFAULT_MODEL = "qwen4:35b-a3b-q4_K_M"
DEFAULT_HOST = "http://host.docker.internal:11434"


def studio_root() -> Path:
    return Path(os.environ.get("CSSTUDIO_ROOT", "/mnt/studio"))


@dataclass(frozen=True)
class RoleConfig:
    role: str
    model: str = DEFAULT_MODEL
    host: str = DEFAULT_HOST
    num_ctx: int = 32768
    temperature: float = 0.2
    max_subtasks: int = 40
    read_roots: tuple[str, ...] = ()
    write_roots: tuple[str, ...] = ()
    tools: tuple[str, ...] = ("files", "memory", "orders")
    extra: dict = field(default_factory=dict)


def _defaults(root: Path) -> dict[str, RoleConfig]:
    r = str(root)
    return {
        # Plans shows: reads everything on the volume, writes plans and orders, never publish.
        "supervisor": RoleConfig(
            role="supervisor",
            read_roots=(r,),
            write_roots=(f"{r}/shows", f"{r}/_agents/inbox"),
        ),
        # Works one shot at a time: the claimed order narrows writing to that shot's work folder.
        "artist": RoleConfig(
            role="artist",
            read_roots=(f"{r}/shows", f"{r}/memory", f"{r}/_agents/inbox/artist"),
            write_roots=(),
        ),
        # Reads farm logs, may only write retry notes beside them.
        "wrangler": RoleConfig(
            role="wrangler",
            read_roots=(f"{r}/_farm", f"{r}/memory"),
            write_roots=(f"{r}/_farm/wrangler",),
        ),
    }


def load(role: str, root: Path | None = None) -> RoleConfig:
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
    root = root or studio_root()
    cfg = _defaults(root)[role]
    env_host = os.environ.get("CSSTUDIO_OLLAMA_HOST")
    if env_host:
        cfg = replace(cfg, host=env_host)
    override_file = root / "_agents" / "roles.json"
    if override_file.is_file():
        data = json.loads(override_file.read_text()).get(role, {})
        known = {f for f in RoleConfig.__dataclass_fields__ if f != "role"}
        clean = {}
        for k, v in data.items():
            if k not in known:
                continue
            if isinstance(v, list):
                v = tuple(str(x).replace("{root}", str(root)) for x in v)
            clean[k] = v
        cfg = replace(cfg, **clean)
    return cfg
