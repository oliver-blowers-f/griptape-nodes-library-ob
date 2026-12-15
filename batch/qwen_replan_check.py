"""Free check before Kickoff moves to Qwen: re-plan saved shows with a local Qwen and compare with
their saved (Claude) plans. Read-only on the shows; writes only into --out.

    .venv/bin/python batch/qwen_replan_check.py pine05 pine06 [--model qwen4:35b-a3b-q4_K_M]

Show names are looked up in ~/CSStudio/shows.json (or pass working directories). Report:
<out>/report.md + <out>/<show>/<shot>.qwen.plan.json + raw replies.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ob_tools.core.kickoff import memory as km  # noqa: E402
from ob_tools.core.kickoff import plan as kp  # noqa: E402
from ob_tools.core.kickoff import qwen  # noqa: E402
from ob_tools.core.kickoff.workdir import Workdir  # noqa: E402


def available_tasks(tasks_file: Path = REPO / "batch" / "tasks.json") -> set[str]:
    data = json.loads(tasks_file.read_text())
    return {tid for tid, t in (data.get("tasks") or {}).items()
            if t.get("workflow") and (tasks_file.parent / os.path.expanduser(t["workflow"])).resolve().is_file()}


def show_dirs(names: list[str]) -> list[Path]:
    reg_file = Path("~/CSStudio/shows.json").expanduser()
    reg = json.loads(reg_file.read_text()) if reg_file.is_file() else {}
    out = []
    for n in names:
        p = Path(os.path.expanduser(n))
        if p.is_dir():
            out.append(p)
            continue
        entry = reg.get(n) or reg.get("shows", {}).get(n)
        wd = entry if isinstance(entry, str) else (entry or {}).get("working_dir")
        if not wd:
            raise SystemExit(f"show {n!r} not in {reg_file}; pass its working directory instead")
        out.append(Path(os.path.expanduser(wd)))
    return out


def objects(lines: list[str]) -> list[str]:
    return [l.split(":", 1)[1].split("|")[0].strip() for l in lines if ":" in l]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("shows", nargs="+")
    ap.add_argument("--model", default=qwen.DEFAULT_MODEL)
    ap.add_argument("--host", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    from ob_tools.core.cleanup import brief  # needs OpenEXR/OCIO: repo .venv

    out = Path(a.out or Path("~/CSStudio/qwen_check").expanduser() / time.strftime("%Y%m%dT%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    avail = available_tasks()
    rows, totals = [], {"shots": 0, "same_tasks": 0, "parse_fail": 0, "seconds": 0.0}
    for sd in show_dirs(a.shows):
        wd = Workdir.at(sd)
        project = wd.read_project()
        mem = km.read_memory(km.studio_root(project.get("studio_memory", "")), wd.memory)
        (out / sd.name).mkdir(exist_ok=True)
        for rec in project.get("shots", []):
            shot = rec.get("shot")
            saved = wd.plan_file(shot)
            if not shot or not saved.is_file() or not rec.get("plate"):
                continue
            totals["shots"] += 1
            sheet, frames = brief.reference_sheet(rec["plate"], out / sd.name / f"{shot}_sheet.jpg",
                                                  input_colorspace=rec.get("colourspace") or "auto")
            w, h = (0, 0)
            try:
                from ob_tools.nodes.kickoff import plate_size  # noqa: PLC0415
                w, h = plate_size(rec["plate"])
            except Exception:  # noqa: BLE001
                pass
            prompt = kp.instructions(shot, rec.get("brief", ""), frames, w, h, int(rec.get("frames") or 0),
                                     rec.get("elements") or [], memory=mem)
            r = qwen.chat(prompt, [Path(sheet).read_bytes()], model=a.model, host=a.host)
            totals["seconds"] += r["seconds"]
            (out / sd.name / f"{shot}.qwen.reply.txt").write_text(r["text"])
            old = kp.load_plan(saved)
            try:
                new = kp.read_plan(r["text"], shot, avail, frame_count=rec.get("frames"))
                kp.save_plan(new, out / sd.name / f"{shot}.qwen.plan.json")
            except Exception as e:  # noqa: BLE001
                totals["parse_fail"] += 1
                rows.append(f"| {sd.name} | {shot} | {', '.join(old.tasks)} | PARSE FAILED: {e} | | {r['seconds']} s |")
                continue
            same = set(old.tasks) == set(new.tasks)
            totals["same_tasks"] += same
            o_obj = objects(old.cleanup + old.replace)
            n_obj = objects(new.cleanup + new.replace)
            rows.append(f"| {sd.name} | {shot} | {', '.join(old.tasks)} | {', '.join(new.tasks)}{'' if same else ' (DIFFERENT)'} "
                        f"| Claude: {'; '.join(o_obj) or '-'}<br>Qwen: {'; '.join(n_obj) or '-'} | {r['seconds']} s, "
                        f"{r['tokens_per_s']} tok/s |")
            print(rows[-1], flush=True)
    report = [f"# Qwen re-plan check ({a.model}), {time.strftime('%Y-%m-%d %H:%M')}", "",
              f"{totals['shots']} shots; same task list on {totals['same_tasks']}; replies that failed to parse: "
              f"{totals['parse_fail']}; total model time {round(totals['seconds'])} s.", "",
              "| Show | Shot | Claude tasks | Qwen tasks | Objects | Time |", "| --- | --- | --- | --- | --- | --- |", *rows]
    (out / "report.md").write_text("\n".join(report) + "\n")
    print(out / "report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
