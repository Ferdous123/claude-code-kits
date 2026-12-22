"""The model endpoint setting, the OpenAI-compatible client and the "inconclusive" rule.

Run: python3 -m unittest discover -s research-workflow/tests
No network and no model: the server is a stub on 127.0.0.1.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "skill" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import metrics  # noqa: E402
import model_api  # noqa: E402
import ollama_api  # noqa: E402
import selftest  # noqa: E402


def project_with(folder, endpoint=None):
    """A project folder holding only project.json."""
    info = {} if endpoint is None else {"endpoint": endpoint}
    (Path(folder) / "project.json").write_text(json.dumps(info), encoding="utf-8")
    return Path(folder)


class EndpointTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.addCleanup(model_api.reset)

    def test_no_setting_builds_the_same_ollama_request_as_before(self):
        model_api.use_project(project_with(self.folder))
        sent = []

        def fake(path, payload=None, timeout=600):
            sent.append((path, payload))
            return {"message": {"content": "hi"}}

        with mock.patch.dict("os.environ", {"OLLAMA_HOST": ""}), mock.patch.object(ollama_api, "_request", fake):
            self.assertEqual(model_api.base_url(), "http://127.0.0.1:11434")
            self.assertEqual(model_api.chat("m", "", "question", num_ctx=2048, num_predict=5)["content"], "hi")
        self.assertEqual(sent, [("/api/chat", {
            "model": "m", "stream": False, "think": False, "messages": [{"role": "user", "content": "question"}],
            "options": {"temperature": 0.0, "seed": 0, "num_ctx": 2048, "num_predict": 5}})])

    def test_openai_client_against_the_stub(self):
        with selftest.stub_server() as url:
            model_api.use_project(project_with(self.folder, {"kind": "openai", "base_url": url + "/v1", "model": "stub-model"}))
            self.assertEqual(model_api.default_model(), "stub-model")
            self.assertTrue(model_api.has_model("stub-model"))
            self.assertEqual(model_api.chat("stub-model", "", "hello")["content"], selftest.REPLY)

    def test_unreachable_server_says_so(self):
        with selftest.stub_server() as url:
            pass
        model_api.use_project(project_with(self.folder, {"kind": "openai", "base_url": url}))
        self.assertIsNone(model_api.version(1))
        with self.assertRaisesRegex(model_api.ModelError, "cannot reach"):
            model_api.chat("stub-model", "", "hello", timeout=1)

    def test_bad_settings_are_refused_without_echoing_a_key(self):
        secret = "sk-not-a-real-key"
        for bad in ({"kind": "other"}, {"kind": "openai"}, {"kind": "openai", "base_url": "http://example.com"},
                    {"kind": "openai", "base_url": "http://127.0.0.1:1", "api_key_env": secret},
                    {"kind": "openai", "base_url": "http://127.0.0.1:1", "api_key": secret}):
            with mock.patch("sys.stderr") as err, self.assertRaises(SystemExit):
                model_api.use_project(project_with(self.folder, bad))
            self.assertNotIn(secret, str(err.method_calls))


class GateTest(unittest.TestCase):
    def measure(self, k, n, **extra):
        return metrics.evaluate(dict({"name": "x", "numerator": k, "denominator": n, "op": ">=", "threshold": 0.9}, **extra))

    def test_too_few_items_is_inconclusive_whether_right_or_wrong(self):
        few = metrics.DEFAULT_MIN_N - 1
        for k in (0, few):
            self.assertEqual(metrics.verdict_of([self.measure(k, few)]), "inconclusive")

    def test_enough_items_passes_or_fails(self):
        n = metrics.DEFAULT_MIN_N
        self.assertEqual(metrics.verdict_of([self.measure(n, n)]), "passed")
        self.assertEqual(metrics.verdict_of([self.measure(0, n)]), "failed")


class SelftestTest(unittest.TestCase):
    def test_command_passes_every_check(self):
        out = subprocess.run([sys.executable, str(SCRIPTS / "selftest.py")], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertRegex(out.stdout.strip().splitlines()[-1], r"^(\d+)/\1 checks$")


if __name__ == "__main__":
    unittest.main()
