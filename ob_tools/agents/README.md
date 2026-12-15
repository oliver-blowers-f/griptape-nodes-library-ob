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
