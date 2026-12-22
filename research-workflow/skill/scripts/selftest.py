#!/usr/bin/env python3
"""Check the OpenAI-compatible client and the measured gate against a stub server.

Usage:
  selftest.py

The stub listens on 127.0.0.1 on a free port. No network and no model are needed.
Prints "N/N checks" last; exits 1 if any check failed.
"""
import contextlib
import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import metrics  # noqa: E402
import model_api  # noqa: E402
import rwlib  # noqa: E402

MODEL = "stub-model"
REPLY = json.dumps({"label": "entails", "reason": "stub"})


class _Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/v1/models":
            self.answer({"data": [{"id": MODEL}]})
        else:
            self.answer({"error": "no such route"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/chat/completions":
            self.answer({"choices": [{"message": {"content": REPLY}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 5000}})
        elif self.path == "/v1/embeddings":
            self.answer({"data": [{"embedding": [1.0, 0.0]} for _ in body["input"]]})
        else:
            self.answer({"error": "no such route"}, 404)


@contextlib.contextmanager
def stub_server():
    """Run the stub in the background; gives its address."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def gate_verdict(folder, url, items, gold_label):
    """Run the real bake-off on a small support pack and return the recorded verdict."""
    project = Path(folder) / ("%s-%d" % (gold_label, items))
    pack = project / "packs" / "p"
    rwlib.write_json(project / "project.json", {"endpoint": {"kind": "openai", "base_url": url, "model": MODEL}})
    rwlib.write_json(pack / "pack.json", {
        "pack_id": "p", "version": "1", "role": "judge_support", "kind": "smoke",
        "thresholds": [{"measure": "label_accuracy", "op": ">=", "value": 0.8, "min_n": metrics.DEFAULT_MIN_N}]})
    ids = ["i%02d" % n for n in range(items)]
    rwlib.write_jsonl(pack / "items.jsonl", [{"item_id": i, "input": {"statement": "s", "quote": "q"}} for i in ids])
    rwlib.write_jsonl(pack / "gold.jsonl", [{"item_id": i, "expected": {"label": gold_label}} for i in ids])
    subprocess.run([sys.executable, str(rwlib.SCRIPTS_DIR / "bakeoff.py"), "--project", str(project), "run", "--pack", "p"],
                   capture_output=True, timeout=60)
    results = rwlib.read_jsonl(project / "evals" / "results.jsonl")
    return results[-1]["verdict"] if results else "no result recorded"


def main():
    rwlib.setup_console()
    checks = []

    def check(name, ok):
        checks.append(bool(ok))
        print("%s  %s" % ("ok  " if ok else "FAIL", name))

    with tempfile.TemporaryDirectory() as folder, stub_server() as url:
        rwlib.write_json(Path(folder) / "project.json", {"endpoint": {"kind": "openai", "base_url": url, "model": MODEL}})
        model_api.use_project(Path(folder))
        check("server answers", model_api.version() == "openai-compatible")
        check("model is listed", model_api.has_model(MODEL))
        check("unknown model is not listed", not model_api.has_model("other"))
        res = model_api.chat(MODEL, "", "hello", schema={"type": "object"})
        check("chat returns the reply", res["content"] == REPLY)
        check("chat returns the token count", res["tokens_out"] == 5000)
        check("embeddings come back", model_api.embed(MODEL, ["a", "b"]) == [[1.0, 0.0], [1.0, 0.0]])
        n = metrics.DEFAULT_MIN_N
        check("gate: enough right answers pass", gate_verdict(folder, url, n, "entails") == "passed")
        check("gate: enough wrong answers fail", gate_verdict(folder, url, n, "partly") == "failed")
        check("gate: too few right answers are inconclusive", gate_verdict(folder, url, n - 1, "entails") == "inconclusive")
        check("gate: too few wrong answers are inconclusive", gate_verdict(folder, url, n - 1, "partly") == "inconclusive")

    print("%d/%d checks" % (sum(checks), len(checks)))
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
