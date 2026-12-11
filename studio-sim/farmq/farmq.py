#!/opt/csstudio/venv/bin/python
"""farmq: CS Studio's own tiny render farm queue (stdlib only).

Jobs are JSON files under FARM_ROOT (default /mnt/studio/_farm):

    queue/pending/   waiting jobs
    queue/running/   claimed by a worker (claim = atomic rename)
    queue/done/      finished OK
    queue/failed/    failed after all attempts
    logs/<id>.log    stdout+stderr of each attempt

A job carries the command to run (argv), the pool it needs (cpu or gpu),
and free-form meta (e.g. the Flow task id). Two workers can never take the
same job because os.rename of one file succeeds only once.

CLI:
    farmq init
    farmq submit [--pool cpu] [--name NAME] [--meta k=v ...] -- argv...
    farmq worker [--pool cpu] [--name w1] [--once]
    farmq list
    farmq requeue JOB_ID
    farmq serve [--port 8090] [--title "Render farm"]
"""
from __future__ import annotations

import argparse
import html
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATES = ("pending", "running", "done", "failed")
DEFAULT_ATTEMPTS = 2  # one retry


def farm_root(root: str | os.PathLike | None = None) -> Path:
    return Path(root or os.environ.get("FARM_ROOT", "/mnt/studio/_farm"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init(root=None) -> Path:
    r = farm_root(root)
    for s in STATES:
        (r / "queue" / s).mkdir(parents=True, exist_ok=True)
    (r / "logs").mkdir(parents=True, exist_ok=True)
    return r


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def _jobs(r: Path, state: str) -> list[Path]:
    d = r / "queue" / state
    return sorted(p for p in d.glob("*.json") if not p.name.startswith("."))


def submit(argv: list[str], pool: str = "cpu", name: str | None = None, meta: dict | None = None,
           attempts: int = DEFAULT_ATTEMPTS, cwd: str | None = None, env: dict | None = None,
           root=None) -> dict:
    if not argv:
        raise ValueError("job needs a command (argv)")
    r = init(root)
    jid = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
    job = {
        "id": jid, "name": name or Path(argv[0]).name, "pool": pool, "argv": list(argv),
        "cwd": cwd, "env": env or {}, "meta": meta or {}, "max_attempts": attempts,
        "attempts": 0, "created": _now(), "history": [],
    }
    _write_json(r / "queue" / "pending" / f"{jid}.json", job)
    return job


def claim(pool: str, worker: str, root=None) -> tuple[Path, dict] | None:
    r = farm_root(root)
    for p in _jobs(r, "pending"):
        try:
            job = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("pool", "cpu") != pool:
            continue
        dest = r / "queue" / "running" / p.name
        try:
            os.rename(p, dest)  # atomic: only one worker wins
        except FileNotFoundError:
            continue
        job.update(worker=worker, started=_now(), attempts=job.get("attempts", 0) + 1)
        _write_json(dest, job)
        return dest, job
    return None


def run_job(path: Path, job: dict, root=None) -> str:
    """Run a claimed job; returns its new state (done, pending for a retry, or failed)."""
    r = farm_root(root)
    log = r / "logs" / f"{job['id']}.log"
    env = {**os.environ, **{k: str(v) for k, v in (job.get("env") or {}).items()}}
    t0 = time.time()
    with open(log, "a") as fh:
        fh.write(f"\n=== attempt {job['attempts']} on {job.get('worker')} at {_now()}\n$ {' '.join(job['argv'])}\n")
        fh.flush()
        try:
            rc = subprocess.run(job["argv"], cwd=job.get("cwd") or None, env=env,
                                stdout=fh, stderr=subprocess.STDOUT).returncode
        except OSError as e:
            fh.write(f"could not start: {e}\n")
            rc = 127
    secs = round(time.time() - t0, 1)
    job["history"].append({"attempt": job["attempts"], "worker": job.get("worker"),
                           "rc": rc, "seconds": secs, "ended": _now()})
    job.update(rc=rc, seconds=secs, ended=_now())
    if rc == 0:
        state = "done"
    elif job["attempts"] < job.get("max_attempts", DEFAULT_ATTEMPTS):
        state = "pending"
    else:
        state = "failed"
    _write_json(path, job)
    os.replace(path, r / "queue" / state / path.name)
    return state


def recover(worker: str, root=None) -> int:
    """Put back jobs this worker held when it died (same worker name)."""
    r = farm_root(root)
    n = 0
    for p in _jobs(r, "running"):
        try:
            job = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("worker") == worker:
            os.replace(p, r / "queue" / "pending" / p.name)
            n += 1
    return n


def worker_loop(pool="cpu", name=None, once=False, poll=2.0, root=None) -> None:
    name = name or f"{socket.gethostname()}-{os.getpid()}"
    init(root)
    back = recover(name, root)
    print(f"[farmq] worker {name} pool={pool} root={farm_root(root)} (recovered {back})", flush=True)
    while True:
        got = claim(pool, name, root)
        if got:
            path, job = got
            print(f"[farmq] {name} running {job['id']} {job['name']}", flush=True)
            state = run_job(path, job, root)
            print(f"[farmq] {name} {job['id']} -> {state}", flush=True)
        elif once:
            return
        else:
            time.sleep(poll)
        if once and got:
            return


def requeue(jid: str, root=None) -> bool:
    r = farm_root(root)
    for s in ("failed", "done"):
        for p in _jobs(r, s):
            if p.stem == jid:
                job = json.loads(p.read_text())
                job.update(attempts=0)
                _write_json(p, job)
                os.replace(p, r / "queue" / "pending" / p.name)
                return True
    return False


def all_jobs(root=None) -> list[dict]:
    r = farm_root(root)
    out = []
    for s in STATES:
        for p in _jobs(r, s):
            try:
                j = json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            j["state"] = s
            out.append(j)
    out.sort(key=lambda j: j.get("created", ""), reverse=True)
    return out


# ---------------------------------------------------------------- web page
def render_page(title: str, root=None) -> str:
    jobs = all_jobs(root)
    counts = {s: sum(j["state"] == s for j in jobs) for s in STATES}
    rows = []
    for j in jobs[:300]:
        meta = ", ".join(f"{k}={v}" for k, v in (j.get("meta") or {}).items())
        rows.append(
            "<tr class='{s}'><td>{s}</td><td>{name}</td><td>{pool}</td><td>{worker}</td>"
            "<td>{att}/{mx}</td><td>{secs}</td><td>{created}</td><td>{meta}</td>"
            "<td><a href='/log/{id}'>log</a></td></tr>".format(
                s=j["state"], name=html.escape(j.get("name", "")), pool=j.get("pool", ""),
                worker=html.escape(j.get("worker", "") or ""), att=j.get("attempts", 0),
                mx=j.get("max_attempts", DEFAULT_ATTEMPTS), secs=j.get("seconds", ""),
                created=j.get("created", ""), meta=html.escape(meta), id=html.escape(j["id"])))
    summary = " · ".join(f"{s}: {counts[s]}" for s in STATES)
    return f"""<!doctype html><html><head><meta charset='utf-8'><meta http-equiv='refresh' content='5'>
<title>{html.escape(title)}</title><style>
body{{font:14px -apple-system,system-ui,sans-serif;margin:24px;color:#222}}
table{{border-collapse:collapse;width:100%}}td,th{{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}}
tr.running td:first-child{{color:#1f6feb;font-weight:600}}tr.failed td:first-child{{color:#c62828;font-weight:600}}
tr.done td:first-child{{color:#2e7d32}}</style></head><body>
<h1>{html.escape(title)}</h1><p>{summary} · refreshes every 5 s · root {html.escape(str(farm_root(root)))}</p>
<table><tr><th>State</th><th>Job</th><th>Pool</th><th>Worker</th><th>Attempts</th><th>Seconds</th><th>Created (UTC)</th><th>Meta</th><th></th></tr>
{''.join(rows) or '<tr><td colspan=9>No jobs yet.</td></tr>'}</table></body></html>"""


def serve(port=8090, title="Render farm", root=None) -> None:
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/log/"):
                jid = os.path.basename(self.path[5:])
                log = farm_root(root) / "logs" / f"{jid}.log"
                body = log.read_text(errors="replace") if log.exists() else "no log yet"
                ctype = "text/plain; charset=utf-8"
            elif self.path == "/api/jobs":
                body, ctype = json.dumps(all_jobs(root), indent=2), "application/json"
            else:
                body, ctype = render_page(title, root), "text/html; charset=utf-8"
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    init(root)
    print(f"[farmq] serving {title} on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="farmq", description=__doc__.split("\n")[0])
    ap.add_argument("--root", help="farm folder (default $FARM_ROOT or /mnt/studio/_farm)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    s = sub.add_parser("submit")
    s.add_argument("--pool", default="cpu")
    s.add_argument("--name")
    s.add_argument("--cwd")
    s.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    s.add_argument("--meta", nargs="*", default=[], help="k=v pairs")
    s.add_argument("argv", nargs=argparse.REMAINDER)
    w = sub.add_parser("worker")
    w.add_argument("--pool", default="cpu")
    w.add_argument("--name")
    w.add_argument("--once", action="store_true")
    sub.add_parser("list")
    q = sub.add_parser("requeue")
    q.add_argument("job_id")
    v = sub.add_parser("serve")
    v.add_argument("--port", type=int, default=8090)
    v.add_argument("--title", default="Render farm")
    a = ap.parse_args(argv)
    root = a.root
    if a.cmd == "init":
        print(init(root))
    elif a.cmd == "submit":
        cmd = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
        meta = dict(kv.split("=", 1) for kv in a.meta)
        job = submit(cmd, pool=a.pool, name=a.name, meta=meta, attempts=a.attempts, cwd=a.cwd, root=root)
        print(job["id"])
    elif a.cmd == "worker":
        worker_loop(a.pool, a.name, a.once, root=root)
    elif a.cmd == "list":
        for j in all_jobs(root):
            print(f"{j['state']:8} {j['id']}  {j.get('pool',''):4} {j.get('name','')}  {j.get('worker','') or ''}")
    elif a.cmd == "requeue":
        ok = requeue(a.job_id, root)
        print("requeued" if ok else "not found in done/failed")
        return 0 if ok else 1
    elif a.cmd == "serve":
        serve(a.port, a.title, root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
