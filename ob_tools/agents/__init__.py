"""CS Studio agents: Supervisor, Artist and Wrangler roles run on a local Qwen via Ollama.

Every agent sees the studio only through the tools its role is given (ob_tools.agents.tools); none of
them can delete. Hand-offs between roles are work orders on the studio volume (ob_tools.agents.orders).
Memory has studio rules (Oliver only), a studio inbox, one notebook per role and show memory
(ob_tools.agents.memory). The image work itself always runs as Griptape workflows.
"""
