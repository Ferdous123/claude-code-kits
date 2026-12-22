"""Client for a local OpenAI-compatible model server (standard library only).

For vLLM, the llama.cpp server, LM Studio and others that serve /v1/chat/completions.
It has the same methods as ollama_api; scripts reach it through model_api.py.
The API key is read from an environment variable at each call and is never stored or printed.
"""
import json
import os
import time
import urllib.error
import urllib.request

import ollama_api


class OpenAIError(ollama_api.OllamaError):
    """Raised when the server is missing, refuses, or returns something unusable."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: they would take the key and the paper text to another address."""

    def redirect_request(self, *args, **kwargs):
        return None


# No proxy either: the server is on this machine.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class Client:
    def __init__(self, url, api_key_env=None):
        url = url.rstrip("/")
        self.url = url[:-len("/v1")] if url.endswith("/v1") else url
        self.api_key_env = api_key_env

    def base_url(self):
        return self.url

    def _request(self, path, payload=None, timeout=600):
        headers = {"Content-Type": "application/json"}
        key = ""
        if self.api_key_env:
            key = os.environ.get(self.api_key_env, "").strip()
            if not key:
                raise OpenAIError("the environment variable %s (api_key_env) is not set" % self.api_key_env)
            headers["Authorization"] = "Bearer " + key
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data, headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if key:
                body = body.replace(key, "***")
            raise OpenAIError("HTTP %s from %s: %s" % (exc.code, path, body[:300]))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise OpenAIError("cannot reach the model server at %s (%s). Is it running?" % (self.url, exc))

    def tags(self, timeout=5):
        """Models the server offers: [{name, size_bytes}]. The size is not reported."""
        return [{"name": m.get("id"), "size_bytes": None} for m in self._request("/v1/models", None, timeout).get("data", [])]

    def version(self, timeout=3):
        """A label if the server answers, else None."""
        try:
            self.tags(timeout)
        except OpenAIError:
            return None
        return "openai-compatible"

    def has_model(self, name):
        try:
            return name in [m["name"] for m in self.tags()]
        except OpenAIError:
            return False

    def chat(self, model, system, user, schema=None, num_ctx=4096, num_predict=1024, temperature=0.0, seed=0, think=False, timeout=600):
        """Same result as ollama_api.chat. num_ctx and think are set on the server, so they are not sent."""
        params = {"temperature": temperature, "seed": seed, "max_tokens": num_predict}
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
        payload = dict(params, model=model, messages=messages, stream=False)
        if schema is not None:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema, "strict": True}}
        t0 = time.time()
        r = self._request("/v1/chat/completions", payload, timeout)
        try:
            choice = r["choices"][0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            raise OpenAIError("the reply from /v1/chat/completions has no choices[0].message")
        usage = r.get("usage") or {}
        return {"content": content, "done_reason": choice.get("finish_reason"), "tokens_in": usage.get("prompt_tokens"),
                "tokens_out": usage.get("completion_tokens"), "seconds": round(time.time() - t0, 3), "params": params}

    def embed(self, model, texts, timeout=600):
        r = self._request("/v1/embeddings", {"model": model, "input": texts}, timeout)
        vecs = [d.get("embedding") for d in r.get("data", [])]
        if len(vecs) != len(texts) or not all(vecs):
            raise OpenAIError("embedding call returned %d vectors for %d texts" % (len(vecs), len(texts)))
        return vecs

    def unload(self, model):
        """These servers keep their model loaded; there is nothing to free."""
