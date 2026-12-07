"""What a batch job spent on Griptape Cloud: the paid generations in its log, priced by Griptape Cloud.

Every node that calls a model through the Griptape Cloud proxy (FLUX Video Edit, ...) logs

    HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/<model> "HTTP/1.1 201 Created"
    Submitted. generation_id=<id>

and the generation's result (GET /api/proxy/v2/generations/<id>/result) carries the provider's
`cost`, in provider credits. `job_cost` finds the generations in a job's log, reads each cost and
adds them up. Local work (denoise, lens, SAM) costs nothing here; its time is in the job's seconds.

Some models return no cost (Griptape Cloud hands back the file itself): Nano Banana Pro and LTX
Shot Edit. Those are priced from `ESTIMATES` (the provider's list price, per image or per second of
input clip; override with `estimates=`) and marked as estimated. A per-second model needs the clip's
length: the node that prepares its clips logs `clip_seconds=<s>` once per clip, in order.

Only the standard library is used, so the Flow bridge's Python can run it.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

CLOUD_BASE = "https://cloud.griptape.ai"
CLOUD_KEY_FILE = Path("~/.config/csstudio/griptape_cloud_key").expanduser()

_SUBMIT = re.compile(r"POST \S*/api/proxy/v2/models/([\w.-]+)\b")
_GENERATION = re.compile(r"Submitted\. generation_id=([0-9a-fA-F-]{8,})")
_CLIP_SECONDS = re.compile(r"clip_seconds=([0-9.]+)")

# List prices for models whose Griptape Cloud result carries no cost (USD; checked 2026-12-07):
# Nano Banana Pro (Google, 1K/2K image) and LTX Shot Edit (LTX retake, per second of input video).
ESTIMATES: dict[str, dict[str, float | str]] = {
    "gemini-3-pro-image": {"usd": 0.134, "per": "image"},
    "ltx": {"usd": 0.10, "per": "second"},
}


@dataclass
class Generation:
    model: str
    generation_id: str
    credits: float | None = None  # None: Cloud didn't say (or couldn't be asked)
    problem: str = ""
    estimate_usd: float | None = None  # list-price estimate when Cloud gives no cost


@dataclass
class JobCost:
    generations: list[Generation] = field(default_factory=list)
    usd_per_credit: float = 0.01

    @property
    def credits(self) -> float:
        return float(sum(g.credits for g in self.generations if g.credits is not None))

    @property
    def estimated_usd(self) -> float:
        return float(sum(g.estimate_usd for g in self.generations if g.credits is None and g.estimate_usd is not None))

    @property
    def usd(self) -> float:
        """Reported cost plus list-price estimates."""
        return round(self.credits * self.usd_per_credit + self.estimated_usd, 4)

    @property
    def unknown(self) -> int:
        return sum(g.credits is None and g.estimate_usd is None for g in self.generations)

    def by_model(self) -> dict[str, tuple[int, float]]:
        out: dict[str, tuple[int, float]] = {}
        for g in self.generations:
            n, c = out.get(g.model, (0, 0.0))
            out[g.model] = (n + 1, c + (g.credits or 0.0))
        return out

    def summary(self) -> str:
        """One line for a Flow note, e.g. 'Cloud cost: $0.18 (18 credits; flux-video-edit-v1 x3)'."""
        if not self.generations:
            return "Cloud cost: $0.00 (no paid cloud generations)"
        models = ", ".join(f"{m} x{n}" for m, (n, _) in self.by_model().items())
        line = f"Cloud cost: ${self.usd:.2f} ({self.credits:g} credits; {models})"
        if self.estimated_usd:
            line += f"; ${self.estimated_usd:.2f} of it estimated at list price (no cost from Griptape Cloud)"
        if self.unknown:
            line += f"; cost unknown for {self.unknown} generation(s), not counted"
        return line


def generations_in_log(text: str) -> list[tuple[str, str]]:
    """(model, generation_id) for each paid submission in a job log, in order, without repeats."""
    model = ""
    seen: dict[str, str] = {}
    for line in text.splitlines():
        if m := _SUBMIT.search(line):
            model = m.group(1)
        elif m := _GENERATION.search(line):
            seen.setdefault(m.group(1), model or "unknown")
    return [(m, g) for g, m in seen.items()]


def cloud_key() -> str:
    return os.environ.get("GT_CLOUD_API_KEY", "").strip() or (
        CLOUD_KEY_FILE.read_text().strip() if CLOUD_KEY_FILE.is_file() else ""
    )


def _ssl_context(ca_certs: str = "") -> ssl.SSLContext:
    """The macOS system store when truststore is installed (it trusts the office proxy), else the
    given CA bundle, else Python's default."""
    try:
        import truststore  # type: ignore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        pass
    ca = os.path.expanduser(ca_certs or os.environ.get("SSL_CERT_FILE", ""))
    return ssl.create_default_context(cafile=ca or None)


def fetch_credits(
    generation_id: str, key: str, *, base: str = CLOUD_BASE, ca_certs: str = "", timeout: float = 30.0
) -> float | None:
    """The provider's cost for one generation, in credits, or None if the result has none."""
    req = urllib.request.Request(
        f"{base.rstrip('/')}/api/proxy/v2/generations/{generation_id}/result",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(ca_certs)) as r:  # noqa: S310 - fixed https host
        body = r.read()
    try:
        data = json.loads(body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None  # some models (LTX, Nano Banana) return the file itself here, with no cost
    cost = data.get("cost") if isinstance(data, dict) else None
    return float(cost) if isinstance(cost, (int, float)) else None


def job_cost(  # noqa: PLR0913
    log: str | Path,
    *,
    key: str = "",
    usd_per_credit: float = 0.01,
    ca_certs: str = "",
    estimates: dict[str, dict[str, float | str]] | None = None,
    fetch=fetch_credits,  # noqa: ANN001 - injectable for tests
) -> JobCost:
    """Find the job's paid generations in its log and price them. Never raises: a generation whose
    cost can't be read and has no estimate is listed with credits=None and the reason."""
    out = JobCost(usd_per_credit=usd_per_credit)
    try:
        text = Path(log).read_text(errors="replace")
    except OSError:
        return out
    prices = ESTIMATES if estimates is None else estimates
    clips = [float(x) for x in _CLIP_SECONDS.findall(text)]
    key = key or cloud_key()
    for model, gid in generations_in_log(text):
        g = Generation(model, gid)
        if not key:
            g.problem = "no Griptape Cloud key"
        else:
            try:
                g.credits = fetch(gid, key, ca_certs=ca_certs)
                if g.credits is None:
                    g.problem = "result has no cost"
            except (urllib.error.URLError, OSError, ValueError) as e:
                g.problem = f"{type(e).__name__}: {e}"
        price = prices.get(model)
        if g.credits is None and price:
            if price.get("per") == "second":
                if clips:
                    g.estimate_usd = round(float(price["usd"]) * clips.pop(0), 4)
                    g.problem = "estimated at list price"
            else:
                g.estimate_usd = float(price["usd"])
                g.problem = "estimated at list price"
        out.generations.append(g)
    return out
