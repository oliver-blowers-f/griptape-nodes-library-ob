"""Local Qwen through Ollama's /api/chat, for the Kickoff planner and checks. Stdlib only.

Host: CSSTUDIO_OLLAMA_HOST, else http://localhost:11434 (on the Mac) - containers set
CSSTUDIO_OLLAMA_HOST=http://host.docker.internal:11434. Local calls never go through a proxy.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.request
from pathlib import Path

DEFAULT_MODEL = "qwen4:35b-a3b-q4_K_M"


def default_host() -> str:
    return os.environ.get("CSSTUDIO_OLLAMA_HOST") or "http://localhost:11434"


def image_bytes(value) -> bytes:
    """An image given as bytes, a local path, a file:// or http(s) URL, or an artifact with .value."""
    value = getattr(value, "value", value)
    if isinstance(value, dict):
        value = value.get("value") or value.get("url") or ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    s = str(value)
    if s.startswith(("http://", "https://")):
        with urllib.request.urlopen(s, timeout=60) as r:  # noqa: S310
            return r.read()
    if s.startswith("file://"):
        s = s[7:]
    return Path(os.path.expanduser(s)).read_bytes()


def chat(prompt: str, images: list[bytes] | None = None, *, model: str = DEFAULT_MODEL, host: str | None = None,
         num_ctx: int = 32768, temperature: float = 0.2, json_reply: bool = False, timeout: float = 1800) -> dict:
    """One user turn. Returns {text, thinking, seconds, input_tokens, output_tokens, tokens_per_s}."""
    msg: dict = {"role": "user", "content": prompt}
    if images:
        msg["images"] = [base64.b64encode(b).decode() for b in images]
    body = {"model": model, "messages": [msg], "stream": False,
            "options": {"num_ctx": num_ctx, "temperature": temperature}}
    if json_reply:
        body["format"] = "json"
    req = urllib.request.Request((host or default_host()).rstrip("/") + "/api/chat",
                                 data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.time()
    with opener.open(req, timeout=timeout) as r:
        data = json.loads(r.read())
    m = data.get("message") or {}
    out_tok = int(data.get("eval_count") or 0)
    eval_s = (data.get("eval_duration") or 0) / 1e9
    return {"text": m.get("content", ""), "thinking": m.get("thinking", ""), "seconds": round(time.time() - t0, 1),
            "input_tokens": int(data.get("prompt_eval_count") or 0), "output_tokens": out_tok,
            "tokens_per_s": round(out_tok / eval_s, 1) if eval_s else None}
