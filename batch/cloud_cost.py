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
LTX image to video is priced from its own request in the log (model, duration, resolution).

Only the standard library is used, so the Flow bridge's Python can run it.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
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

# LTX image to video, USD per second of video by model and the short side (ltx.io/model/api/pricing, 2026-12-15).
# The Artist agent's estimates (ob_tools/agents/draft.py) use this table too.
LTX_PER_SECOND: dict[str, dict[int, float]] = {
    "ltx-2-5-fast": {720: 0.09, 1080: 0.13, 1440: 0.19, 2160: 0.30},
    "ltx-2-5-pro": {720: 0.12, 1080: 0.17, 1440: 0.25, 2160: 0.39},
    "ltx-2-3-fast": {1080: 0.06, 1440: 0.12, 2160: 0.24},
    "ltx-2-3-pro": {1080: 0.08, 1440: 0.16, 2160: 0.32},
}
# LTX SDR to HDR, USD per second of input clip by size: (long side, short side, until the end of 2026, from 2027)
# (docs.ltx.io/pricing, 2026-12-15).
HDR_PER_SECOND = ((1920, 1080, 0.20, 0.40), (2560, 1440, 0.40, 0.80), (3840, 2160, 0.80, 1.60))
_CLIP_SIZE = re.compile(r"clip_size=(\d+)x(\d+)")
_LTX_MODEL = re.compile(r"2[. _-]([35])[ _-](fast|pro)")
_DURATION = re.compile(r'^\s*"duration": ([0-9.]+),?\s*$')
_RESOLUTION = re.compile(r'^\s*"resolution": "(\d+x\d+)",?\s*$')


def ltx_price(model: object, seconds: object, resolution: object) -> float | None:
    """List price of one LTX image-to-video run ("ltx-2-3-pro" or the node's "LTX 2.3 Pro"), None if not known."""
    m = _LTX_MODEL.search(str(model).lower())
    try:
        side = min(int(x) for x in str(resolution).lower().split("x"))
        return round(LTX_PER_SECOND[f"ltx-2-{m[1]}-{m[2]}"][side] * float(seconds), 4)  # type: ignore[index, arg-type]
    except (KeyError, TypeError, ValueError):
        return None


def hdr_price(seconds: float, width: int, height: int, today: str = "") -> float | None:
    """List price of LTX SDR to HDR for `seconds` of clip, None for a size it doesn't take."""
    for long, short, now, later in HDR_PER_SECOND:
        if max(width, height) <= long and min(width, height) <= short:
            return round((now if (today or time.strftime("%Y-%m-%d")) < "2027" else later) * float(seconds), 4)
    return None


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


def _ltx_prices(text: str) -> dict[str, float | None]:
    """generation_id -> list price, from the request each LTX submission logged just before it."""
    out: dict[str, float | None] = {}
    model, seconds, size = "", None, None
    for line in text.splitlines():
        if m := _DURATION.match(line):
            seconds = m.group(1)
        elif m := _RESOLUTION.match(line):
            size = m.group(1)
        elif m := _SUBMIT.search(line):
            model = m.group(1)
        elif m := _GENERATION.search(line):
            out.setdefault(m.group(1), ltx_price(model, seconds, size))
            model, seconds, size = "", None, None
    return out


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
    today: str = "",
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
    ltx = _ltx_prices(text)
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
        if g.credits is None and model.startswith("ltx-hdr") and clips and (size := _CLIP_SIZE.search(text)):
            g.estimate_usd = hdr_price(clips.pop(0), int(size[1]), int(size[2]), today)
            g.problem = "estimated at list price"
            out.generations.append(g)
            continue
        if g.credits is None and price:
            if price.get("per") == "second":
                if clips:
                    g.estimate_usd = round(float(price["usd"]) * clips.pop(0), 4)
                    g.problem = "estimated at list price"
            else:
                g.estimate_usd = float(price["usd"])
                g.problem = "estimated at list price"
        elif g.credits is None and ltx.get(gid) is not None:
            g.estimate_usd = ltx[gid]
            g.problem = "estimated at list price"
        out.generations.append(g)
    return out
