# CS Studio agents (phase 1)

Three roles, one harness, a local Qwen via Ollama. Design: "CS Studio agents: Pine workflow as a
multi-agent studio" (Claude Doc). Running cost = hardware + Griptape.

| File | What |
| --- | --- |
| roles.py | Role settings (model, Ollama host, read/write folders). Override in `<root>/_agents/roles.json`. |
| guard.py | Read inside read roots, create NEW files inside write roots. No delete/overwrite. Refusals logged to `<root>/_agents/audit/<role>.jsonl`. |
| orders.py | Work orders: `<root>/_agents/inbox/<role>/{pending,claimed,done}`, claim by rename. Who may send to whom. |
| memory.py | Studio rules (people only), studio inbox, role notebooks, show notes; write rules enforced here. |
| tools.py | Griptape tools: StudioFilesTool, MemoryTool, OrderTool (finish / give up). |
| agent.py | Builds a griptape Agent with OllamaPromptDriver and runs one order; give-up writes GIVE_UP.md and tells the supervisor. |
| __main__.py | `python -m ob_tools.agents --role artist [--once]`; `python -m ob_tools.agents send --to supervisor --kind plan_show --body '{...}'` |

Ollama host: `CSSTUDIO_OLLAMA_HOST` (containers: `http://host.docker.internal:11434`). Needs the `ollama`
Python package next to `griptape`.

Kickoff: node "Kickoff Plan Shot (Qwen)" (ob_tools/nodes/kickoff_qwen.py) replaces the Describe Image
(Claude) planner. `batch/qwen_replan_check.py pine05 pine06` compares Qwen plans with saved Claude plans first.

## Workflow drafts (Artist agent)

| File | |
|---|---|
| build_workflow.py | a `build_task` order -> Griptape's own sidebar agent, headless, on local Qwen, in a separate engine process with no API keys. Every request to run a node is refused. Saves the draft, checks it, sends problems back (up to 5 rounds) |
| draft.py | reads a saved workflow without running it: contract check, paid nodes, list-price estimate, one-frame test job |

- Order in, files out: see "Missing workflows" in batch/KICKOFF_GUIDE.md. The whole conversation is in `<work_dir>/build/<time>/`.
- `--service` (svc-csstudio-artist in the machine image) takes one order at a time and is PAUSED unless `_agents/artist.json` says
  `{"paused": false}`. It moves orders whose show folder is gone to `inbox/artist/parked`; move a file back to `pending` to restore it.
- Gate: the job's last task has `"gate": "single_frame"`. batch/gtn_run_workflow.py (`stop_at`, `save_locked`) runs only what feeds
  End Flow.test_frame and saves a copy with those nodes locked; farm_chain.py stops at `waiting_approval`; resume.py queues the copy.
