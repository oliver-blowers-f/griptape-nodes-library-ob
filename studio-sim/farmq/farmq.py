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
    farmq submit-workflow WORKFLOW.py [--pool cpu|gpu] [--name NAME] [--set node.param=value ...]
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
import shlex
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qsl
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


def submit_workflow(workflow: str, pool: str = "cpu", name: str | None = None, inputs: dict | None = None,
                    sets: dict | None = None, meta: dict | None = None, attempts: int = DEFAULT_ATTEMPTS,
                    root=None) -> dict:
    """Queue a saved Griptape workflow. The worker turns it into a gtn_run_workflow.py job file,
    mapping studio paths to its own (FARM_PATH_MAP) and running it with FARM_RUN_WORKFLOW."""
    if not workflow:
        raise ValueError("workflow path needed")
    r = init(root)
    jid = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:6]}"
    job = {
        "id": jid, "name": name or Path(workflow).stem, "pool": pool, "argv": [],
        "gtn_job": {"workflow": workflow, "inputs": inputs or {}, "set": sets or {}},
        "cwd": None, "env": {}, "meta": meta or {}, "max_attempts": attempts,
        "attempts": 0, "created": _now(), "history": [],
    }
    _write_json(r / "queue" / "pending" / f"{jid}.json", job)
    return job


def path_map(env: dict | None = None) -> list[tuple[str, str]]:
    """FARM_PATH_MAP="/mnt/studio=/Users/me/CSStudio/share;/a=/b" -> [(from, to), ...]."""
    raw = (env if env is not None else os.environ).get("FARM_PATH_MAP", "")
    pairs = []
    for part in raw.split(";"):
        if "=" in part:
            a, b = part.split("=", 1)
            if a.strip():
                pairs.append((a.strip().rstrip("/"), os.path.expanduser(b.strip()).rstrip("/")))
    return pairs


def map_paths(value, pairs):
    if isinstance(value, str):
        for a, b in pairs:
            if value == a or value.startswith(a + "/"):
                return b + value[len(a):]
        return value
    if isinstance(value, list):
        return [map_paths(v, pairs) for v in value]
    if isinstance(value, dict):
        return {k: map_paths(v, pairs) for k, v in value.items()}
    return value


def workflow_argv(job: dict, root=None, env: dict | None = None) -> list[str]:
    """Write the job file gtn_run_workflow.py reads and return the command that runs it here."""
    env = env if env is not None else os.environ
    runner = env.get("FARM_RUN_WORKFLOW")
    if not runner:
        raise RuntimeError("FARM_RUN_WORKFLOW is not set on this worker")
    r = farm_root(root)
    jobs_dir = r / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    spec = map_paths(job["gtn_job"], path_map(env))
    spec["result"] = str(jobs_dir / f"{job['id']}.result.json")
    # Lets the runner send results back to the machine that submitted the job (see farm_results.py).
    spec["farm"] = {"job_id": job["id"], "root": str(r), "meta": job.get("meta") or {},
                    "path_map": [list(p) for p in path_map(env)]}
    jf = jobs_dir / f"{job['id']}.json"
    jf.write_text(json.dumps(spec, indent=2))
    return shlex.split(runner) + [str(jf)]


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
    if job.get("gtn_job") and not job.get("argv"):
        try:
            job["run_argv"] = workflow_argv(job, root)
        except Exception as e:  # noqa: BLE001
            job["run_argv"] = []
            with open(log, "a") as fh:
                fh.write(f"could not prepare workflow job: {e}\n")
    argv = job.get("argv") or job.get("run_argv") or []
    cwd = job.get("cwd") or None
    if job.get("argv"):
        # A command job names studio paths (and, from a container, its tools): map them for this machine.
        pairs = path_map(env)
        argv, cwd = map_paths(list(argv), pairs), map_paths(cwd, pairs)
    with open(log, "a") as fh:
        fh.write(f"\n=== attempt {job['attempts']} on {job.get('worker')} at {_now()}\n$ {' '.join(argv)}\n")
        fh.flush()
        try:
            if not argv:
                raise OSError("no command to run")
            rc = subprocess.run(argv, cwd=cwd, env=env,
                                stdout=fh, stderr=subprocess.STDOUT).returncode
        except OSError as e:
            fh.write(f"could not start: {e}\n")
            rc = 127
    secs = round(time.time() - t0, 1)
    _copy_result_paths(job, root)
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


def _copy_result_paths(job: dict, root=None) -> None:
    """Record where a workflow job's results went (results file, saved copy) on the job itself."""
    if not job.get("gtn_job"):
        return
    rf = farm_root(root) / "jobs" / f"{job['id']}.result.json"
    try:
        record = json.loads(rf.read_text())
    except (OSError, json.JSONDecodeError):
        return
    for key in ("farm_results", "saved_copy", "saved_copy_error", "error"):
        if record.get(key):
            job[key] = record[key]
    job["result_file"] = str(rf)


def recover(worker: str, root=None) -> int:
    """Put back jobs this worker held when it died (same worker name). One that has used all its attempts goes to
    failed instead: it may already have paid for something, so a restart must not run it again."""
    r = farm_root(root)
    n = 0
    for p in _jobs(r, "running"):
        try:
            job = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("worker") == worker:
            if job.get("attempts", 0) >= job.get("max_attempts", DEFAULT_ATTEMPTS):
                job.setdefault("history", []).append({"attempt": job.get("attempts"), "worker": worker, "error": "the worker stopped while running it"})
                _write_json(p, job)
                os.replace(p, r / "queue" / "failed" / p.name)
                continue
            os.replace(p, r / "queue" / "pending" / p.name)
            n += 1
    return n


def worker_loop(pool="cpu", name=None, once=False, poll=2.0, root=None) -> None:
    name = name or f"{socket.gethostname()}-{os.getpid()}"
    init(root)
    back = recover(name, root)
    print(f"[farmq] worker {name} pool={pool} root={farm_root(root)} (recovered {back})", flush=True)
    while True:
        try:
            got = claim(pool, name, root)
        except OSError as e:  # the Mac's network drive can stop answering for a moment
            print(f"[farmq] {name} can't read the queue, trying again: {e}", flush=True)
            time.sleep(poll)
            continue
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


# ---------------------------------------------------------------- progress
def _chain_files(job: dict) -> tuple[dict, dict] | None:
    """(job spec, progress) of a batch/farm_chain.py job: farm_chain writes the second as tasks start and end."""
    argv = job.get("argv") or []
    if not any(str(a).endswith("/farm_chain.py") for a in argv):
        return None
    spec = Path(map_paths(str(argv[-1]), path_map()))
    try:
        return json.loads(spec.read_text()), json.loads((spec.parent.parent / "progress" / spec.name).read_text())
    except (OSError, json.JSONDecodeError):
        return None  # not started, or run before there was a progress file


def _resumed(job: dict) -> dict:
    """The chain reports whose remaining tasks were queued after an approval."""
    spec = Path(map_paths(str(job["argv"][-1]), path_map()))
    try:
        return json.loads((spec.parent.parent / "resume.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def frames_done(spec: dict, task: dict) -> list[int] | None:
    """[written, expected] frames of the task that is running now, from its newest version folder."""
    tid = task["task"]
    if tid.endswith("_look"):
        return None  # one hero still
    try:
        total = int(spec["last_frame"]) - int(spec["first_frame"]) + 1
        folder = map_paths(spec["output_template"], path_map()).split("/v###/")[0]
        folder = Path(folder.replace("{shot}", spec["shot"]).replace("{task}", tid))
        newest = max(folder.glob("v[0-9]*"), key=lambda p: p.name, default=None)
        if newest is None:
            return None
        start = f"{spec['shot']}_{tid}."
        n = sum(1 for e in os.scandir(newest) if e.name.startswith(start) and e.name.endswith(".exr")
                and e.stat().st_mtime >= task["started"] - 2)
    except (KeyError, TypeError, ValueError, OSError):
        return None
    return [min(n, total), total] if n and total > 1 else None


def progress(job: dict) -> dict | None:
    """Tasks done, the one running, frames and cost of a chain job; None for other jobs."""
    files = _chain_files(job)
    if not files:
        return None
    spec, data = files
    tasks = data.get("tasks") or []
    done = sum(t["status"] == "ok" for t in tasks)
    running = next((t for t in tasks if t["status"] == "running"), None)
    out = {"status": data.get("status"), "done": done, "total": len(tasks), "tasks": tasks,
           "current": running["task"] if running else None,
           "failed": next((t["task"] for t in tasks if t["status"] in ("failed", "over_cap")), None),
           "waiting_on": next((t["task"] for t in reversed(tasks) if t["status"] == "ok"), None),
           "cost": round(sum(t.get("cost") or 0 for t in tasks), 4)}
    if out["status"] == "waiting_approval" and data.get("report") in _resumed(job):
        out["status"] = "resumed"  # approved: ob_tools/agents/resume.py queued the rest as a job of its own
    part = 0.0
    if running and job.get("state") == "running":
        frames = frames_done(spec, running)
        if frames:
            out["frames"] = frames
            part = frames[0] / frames[1]
    out["fraction"] = (done + part) / len(tasks) if tasks else 0.0
    return out


def status(root=None, limit: int = 300) -> dict:
    """What the web page shows."""
    jobs = all_jobs(root)
    keys = ("id", "name", "pool", "worker", "state", "attempts", "max_attempts", "created", "started", "seconds", "meta")
    return {"now": time.time(), "counts": {s: sum(j["state"] == s for j in jobs) for s in STATES},
            "jobs": [{**{k: j.get(k) for k in keys}, "progress": progress(j)} for j in jobs[:limit]]}


def task_log(jid: str, n: str, root=None) -> Path | None:
    """The log of one task of a chain job. Only .log files on the studio volume."""
    job = next((j for j in all_jobs(root) if j["id"] == jid), None)
    files = _chain_files(job) if job else None
    try:
        log = Path(map_paths(files[1]["tasks"][int(n)]["log"], path_map())).resolve()
    except (TypeError, ValueError, LookupError):
        return None
    return log if log.suffix == ".log" and log.is_relative_to(farm_root(root).resolve().parent) else None


# ---------------------------------------------------------------- web page
PAGE = """<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>
<title>@TITLE@</title><style>
body{font:14px -apple-system,system-ui,sans-serif;margin:24px;color:#222;background:#fff}
h1{font-size:22px;margin:0 0 12px}button{font:inherit;padding:5px 12px;border:1px solid #bbb;border-radius:6px;background:#f6f6f6;cursor:pointer}
button:hover{background:#eee}.top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px}
.note{color:#666}.bad{color:#c62828}
table{border-collapse:collapse;width:100%}td,th{padding:7px 8px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}
th{color:#666;font-weight:500}.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.running{color:#1f6feb}.failed,.stopped,.over_cap{color:#c62828}.done,.ok{color:#2e7d32}.approval{color:#9a6200}.pending,.waiting{color:#666}
.state{font-weight:600;white-space:nowrap}.name{border:0;background:none;padding:0;text-align:left}.name:hover{background:none;text-decoration:underline}
.bar{height:8px;border-radius:4px;background:#e6e6e6;overflow:hidden;min-width:180px;margin-top:3px}
.bar i{display:block;height:100%;background:#1f6feb;border-radius:4px}.bar.done i{background:#2e7d32}.bar.failed i{background:#c62828}
.bar.approval i{background:#d99000}.bar.busy i{width:30%;animation:go 1.4s ease-in-out infinite alternate}
@keyframes go{from{margin-left:0}to{margin-left:70%}}@media(prefers-reduced-motion:reduce){.bar.busy i{animation:none;width:100%;opacity:.4}}
tr.detail>td{background:#fafafa;padding:4px 8px 12px 34px}tr.detail td,tr.detail th{border-color:#eee;padding:4px 8px}
.msg{color:#c62828;white-space:pre-wrap;overflow-wrap:anywhere}</style></head><body>
<h1>@TITLE@</h1>
<div class='top'><button id="refresh">Refresh</button><button id="pause" aria-pressed="false">Pause</button>
<span id='counts'></span><span id='when' class='note' role='status'></span>@NAV@</div>
<table><thead><tr><th>State</th><th>Job</th><th>Progress</th><th class='num'>Time</th><th class='num'>Est. cost</th>
<th>Worker</th><th>Created</th><th></th></tr></thead><tbody id='rows'></tbody></table>
<script type='application/json' id='first'>@DATA@</script><script>
const $ = id => document.getElementById(id), open = new Set();
let paused = false, data = JSON.parse($('first').textContent), offset = data.now - Date.now() / 1000;
function el(tag, cls, ...kids) { const e = document.createElement(tag); if (cls) e.className = cls; e.append(...kids); return e; }
function link(href, text) { const a = el('a', '', text); a.href = href; return a; }
function dur(s) { if (s == null || isNaN(s)) return ''; s = Math.max(0, Math.round(s)); const m = Math.floor(s / 60), h = Math.floor(m / 60);
  return h ? h + 'h ' + (m % 60) + 'm' : m ? m + 'm ' + String(s % 60).padStart(2, '0') + 's' : s + 's'; }
const money = v => v ? '$' + v.toFixed(2) : '';
const now = () => Date.now() / 1000 + offset;
const nice = t => t.replace(/_/g, ' ');
function since(t) { const e = el('span', '', dur(now() - t)); e.dataset.since = t; return e; }
function view(j) { const p = j.progress; return j.state === 'done' && p && p.status === 'waiting_approval' ? 'approval' : j.state; }
function bar(j, v) {
  const p = j.progress, run = v === 'running', out = el('div');
  if (v === 'pending') return el('span', 'note', 'in the queue');
  if (p) { let t = p.done + '/' + p.total;
    if (run && p.current) t += ' ' + nice(p.current) + (p.frames ? ' · frames ' + p.frames[0] + '/' + p.frames[1] : '');
    if (v === 'approval') t += ' · approve ' + nice(p.waiting_on) + ' in Flow to carry on';
    if (p.status === 'resumed') t += ' · approved, the rest is its own job';
    if (v === 'failed' && p.failed) t += (p.status === 'over_cap' ? ' · spend cap, stopped before ' : ' · failed at ') + nice(p.failed);
    out.append(t); }
  const b = el('div', 'bar ' + v + (run && !p ? ' busy' : '')), i = el('i');
  b.setAttribute('role', 'progressbar'); b.setAttribute('aria-label', j.name);
  if (!run || p) { const pc = Math.round(100 * (p ? p.fraction : 1)); i.style.width = pc + '%'; b.setAttribute('aria-valuenow', pc); }
  b.append(i); out.append(b); return out;
}
function detail(j) {
  const p = j.progress, td = el('td'); td.colSpan = 8;
  if (!p) td.append(el('span', 'note', 'No task list for this job. Its log has the details.'));
  else { const t = el('table'); t.append(el('tr', '', el('th', '', 'Task'), el('th', '', 'Status'), el('th', 'num', 'Time'), el('th', 'num', 'Est. cost'), el('th')));
    p.tasks.forEach((k, n) => { const live = k.status === 'running' && j.state === 'running';
      const st = k.status === 'running' && !live ? 'stopped' : k.status;
      const last = el('td'); if (k.log) last.append(link('/log/' + encodeURIComponent(j.id) + '/' + n, 'task log'));
      if (k.message) last.append(el('div', 'msg', k.message));
      t.append(el('tr', '', el('td', '', nice(k.task)), el('td', st, nice(st)), el('td', 'num', live ? since(k.started) : dur(k.seconds)), el('td', 'num', money(k.cost)), last)); });
    td.append(t); }
  const extra = Object.entries(j.meta || {}).map(([a, b]) => a + '=' + b).join(', ');
  td.append(el('div', 'note', 'pool ' + j.pool + ' · attempt ' + j.attempts + ' of ' + j.max_attempts + (extra ? ' · ' + extra : '')));
  return el('tr', 'detail', td);
}
function draw() {
  const focus = document.activeElement && document.activeElement.dataset.job, c = data.counts, rows = [];
  $('counts').textContent = ['pending', 'running', 'done', 'failed'].map(s => s + ': ' + c[s]).join(' · ');
  for (const j of data.jobs) { const v = view(j), p = j.progress, isOpen = open.has(j.id);
    const b = el('button', 'name', (isOpen ? '▾ ' : '▸ ') + j.name); b.dataset.job = j.id; b.setAttribute('aria-expanded', isOpen);
    b.onclick = () => { isOpen ? open.delete(j.id) : open.add(j.id); draw(); };
    rows.push(el('tr', '', el('td', 'state ' + v, v === 'approval' ? 'needs approval' : v === 'failed' && p && p.status === 'over_cap' ? 'spend cap' : v), el('td', '', b), el('td', '', bar(j, v)),
      el('td', 'num', v === 'running' && j.started ? since(Date.parse(j.started) / 1000) : dur(j.seconds)),
      el('td', 'num', money(p && p.cost)), el('td', '', j.worker || ''),
      el('td', '', new Date(j.created).toLocaleString([], {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'})),
      el('td', '', link('/log/' + encodeURIComponent(j.id), 'log'))));
    if (isOpen) rows.push(detail(j)); }
  if (!rows.length) { const td = el('td', 'note', 'No jobs yet.'); td.colSpan = 8; rows.push(el('tr', '', td)); }
  $('rows').replaceChildren(...rows);
  if (focus) document.querySelector('[data-job="' + CSS.escape(focus) + '"]')?.focus();
}
async function load() {
  try { const r = await fetch('/api/status', {cache: 'no-store'}); if (!r.ok) throw 0; data = await r.json(); offset = data.now - Date.now() / 1000;
    draw(); $('when').className = 'note'; $('when').textContent = (paused ? 'Paused. Last updated ' : 'Updated ') + new Date().toLocaleTimeString(); }
  catch (e) { $('when').className = 'bad'; $('when').textContent = "Can't reach the farm. Showing the last update."; }
}
$('refresh').onclick = load;
$('pause').onclick = () => { paused = !paused; $('pause').textContent = paused ? 'Resume' : 'Pause'; $('pause').setAttribute('aria-pressed', paused);
  if (paused) $('when').textContent = 'Paused'; else load(); };
draw(); $('when').textContent = 'Updates every 5 s';
setInterval(() => { if (!paused) load(); }, 5000);
setInterval(() => { if (!paused) document.querySelectorAll('[data-since]').forEach(e => e.textContent = dur(now() - e.dataset.since)); }, 1000);
</script></body></html>"""


def render_page(title: str, root=None, memory: bool = False) -> str:
    data = json.dumps(status(root)).replace("<", "\\u003c")  # can't close its <script> early
    return PAGE.replace("@TITLE@", html.escape(title)).replace("@NAV@", "<a href='/memory'>Memory</a>" if memory else "").replace("@DATA@", data)


def memory_page(root=None):
    """The Memory page (ob_tools.core.memory_page), on the supervisor's dashboard only. None where it can't run."""
    if os.environ.get("CSSTUDIO_DASHBOARD") != "1":
        return None
    for tools in (os.environ.get("OB_TOOLS", ""), "/config/ob-tools", "/opt/ob-tools"):
        if tools and (Path(tools) / "ob_tools" / "core" / "memory_page.py").is_file():
            sys.path.insert(0, tools)
            from ob_tools.core import memory_page as mp

            return mp, mp.Page(farm_root(root).parent)
    return None


def make_handler(title: str, root=None) -> type[BaseHTTPRequestHandler]:
    memory = memory_page(root)

    class H(BaseHTTPRequestHandler):
        def _memory(self, body=None):
            path, _, query = self.path.partition("?")
            code, ctype, text = memory[0].answer(memory[1], path, dict(parse_qsl(query)), self.headers, body)
            self._send(text, ctype, code)

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            if not memory or self.path != "/memory" or size > 20000:
                return self.send_error(404)
            self._memory(self.rfile.read(size))

        def do_GET(self):
            if memory and (self.path.split("?")[0] == "/memory" or self.path.startswith("/memory/")):
                return self._memory()
            ctype = "text/plain; charset=utf-8"
            if self.path.startswith("/log/"):
                parts = self.path[5:].split("/")
                jid = os.path.basename(parts[0])
                log = task_log(jid, parts[1], root) if len(parts) > 1 else farm_root(root) / "logs" / f"{jid}.log"
                body = log.read_text(errors="replace") if log and log.exists() else "no log yet"
            elif self.path == "/api/jobs":
                body, ctype = json.dumps(all_jobs(root), indent=2), "application/json"
            elif self.path == "/api/status":
                body, ctype = json.dumps(status(root)), "application/json"
            else:
                body, ctype = render_page(title, root, bool(memory)), "text/html; charset=utf-8"
            self._send(body, ctype)

        def _send(self, body, ctype, code=200):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    return H


def serve(port=8090, title="Render farm", root=None) -> None:
    init(root)
    print(f"[farmq] serving {title} on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(title, root)).serve_forever()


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
    sw = sub.add_parser("submit-workflow")
    sw.add_argument("workflow")
    sw.add_argument("--pool", default="cpu")
    sw.add_argument("--name")
    sw.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    sw.add_argument("--set", nargs="*", default=[], help='node.param=value (node names may contain spaces: "Denoise (NAFNet).output_file=/x")')
    sw.add_argument("--meta", nargs="*", default=[], help="k=v pairs")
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
    elif a.cmd == "submit-workflow":
        sets: dict = {}
        for kv in a.set:
            key, val = kv.split("=", 1)
            node, param = key.rsplit(".", 1)
            sets.setdefault(node, {})[param] = val
        meta = dict(kv.split("=", 1) for kv in a.meta)
        wf = str(Path(a.workflow).resolve())
        job = submit_workflow(wf, pool=a.pool, name=a.name, sets=sets, meta=meta, attempts=a.attempts, root=root)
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
