"""The one way the scripts reach a local model, whichever server runs it.

The project may name its server in project.json (every field but base_url is optional for "ollama"):
  "endpoint": {"kind": "openai", "base_url": "http://127.0.0.1:8000", "model": "NAME", "api_key_env": "VARIABLE_NAME"}
kind is "ollama" (default) or "openai". api_key_env is the NAME of an environment variable, never the key.
With no "endpoint", Ollama is used at OLLAMA_HOST or 127.0.0.1:11434.
base_url must be on this machine, so that paper text does not leave it.
"""
import re
import urllib.parse

import ollama_api
import openai_api
import rwlib

ModelError = ollama_api.OllamaError   # openai_api raises a subclass of it

FIELDS = ["kind", "base_url", "model", "api_key_env"]
THIS_MACHINE = ["127.0.0.1", "localhost", "::1"]

_client = ollama_api
_model = None


def reset():
    """Go back to the default: Ollama, no configured model."""
    global _client, _model
    _client, _model = ollama_api, None
    ollama_api.configured_url = None


def use_project(project):
    """Read the project's endpoint setting. Stops with a message if it is unusable."""
    global _client, _model
    reset()
    setting = (rwlib.read_json(project / "project.json", {}) or {}).get("endpoint")
    if not setting:
        return
    # The messages never repeat a value: someone may have pasted a key into the wrong field.
    if not isinstance(setting, dict) or any(k not in FIELDS for k in setting):
        rwlib.die("project.json endpoint may only hold: %s" % ", ".join(FIELDS))
    kind = setting.get("kind", "ollama")
    url = setting.get("base_url")
    key_env = setting.get("api_key_env")
    if kind not in ("ollama", "openai"):
        rwlib.die('project.json endpoint kind must be "ollama" or "openai"')
    if kind == "openai" and not url:
        rwlib.die('project.json endpoint needs base_url when kind is "openai"')
    if url:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.hostname not in THIS_MACHINE:
            rwlib.die("project.json endpoint base_url must be http(s) on this machine (%s)" % ", ".join(THIS_MACHINE))
    if key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
        rwlib.die("project.json endpoint api_key_env must be the NAME of an environment variable, not the key")
    _model = setting.get("model")
    if kind == "openai":
        _client = openai_api.Client(url, key_env)
    else:
        ollama_api.configured_url = url.rstrip("/") if url else None


def default_model():
    return _model


def base_url():
    return _client.base_url()


def version(timeout=3):
    return _client.version(timeout)


def tags(timeout=5):
    return _client.tags(timeout)


def has_model(name):
    return _client.has_model(name)


def chat(*args, **kwargs):
    return _client.chat(*args, **kwargs)


def embed(*args, **kwargs):
    return _client.embed(*args, **kwargs)


def unload(model):
    _client.unload(model)
