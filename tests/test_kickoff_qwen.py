"""qwen.chat against a fake Ollama server (no model needed)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from ob_tools.core.kickoff import qwen


def test_chat_sends_image_and_reads_reply(tmp_path):
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["path"] = self.path
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = json.dumps({"message": {"content": '{"summary": "ok"}'}, "prompt_eval_count": 900,
                              "eval_count": 50, "eval_duration": 2_000_000_000}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    img = tmp_path / "sheet.jpg"
    img.write_bytes(b"\xff\xd8fakejpeg")
    r = qwen.chat("plan it", [qwen.image_bytes(str(img))], host=f"http://127.0.0.1:{srv.server_port}")
    srv.shutdown()
    assert seen["path"] == "/api/chat"
    assert seen["body"]["model"].startswith("qwen") and seen["body"]["messages"][0]["images"]
    assert seen["body"]["options"]["num_ctx"] == 32768
    assert r["text"] == '{"summary": "ok"}' and r["tokens_per_s"] == 25.0
