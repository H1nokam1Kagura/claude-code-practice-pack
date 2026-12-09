#!/usr/bin/env python3
"""backends.py -- the one place a model is called from. Every other file in this toolkit asks a
Client, and a Client asks a Backend.

WHY A BACKEND INTERFACE AND NOT A ROUTE
    The suite this was extracted from called one hosted model route, hard-wired, from four
    separate files, each with its own copy of the auth and retry logic. A recipient has a
    different route, and a test suite should have none. So a backend is a small object with two
    methods, and which one you get is a string:

        fake                       deterministic, offline. Every test and self-test uses it.
        anthropic:<model>          the Anthropic Messages API, key from ANTHROPIC_API_KEY
        openai:<model>             any OpenAI-compatible chat-completions endpoint: base URL from
                                   OPENAI_BASE_URL (default the public one), key from
                                   OPENAI_API_KEY. Point it at a local or self-hosted server
                                   by setting the base URL.

    No model id is written into this file as a default. A default model is a claim about what
    exists, and that claim goes stale without announcing it; the caller names the model.

THE TWO METHODS
    complete(prompt, *, model, max_tokens, temperature) -> str
    chat(messages, *, tools, model, max_tokens)          -> {"content": str, "tool_calls": [...]}

    Messages and tools are in ONE neutral shape (below) and each backend translates, so the agent
    loop in agent.py is written once and never learns which API it is talking to.

        message   {"role": "system"|"user"|"assistant"|"tool", "content": str,
                   "tool_calls": [{"id", "name", "arguments": dict}],   # assistant only
                   "tool_call_id": str}                                  # tool only
        tool      {"name", "description", "parameters": <JSON schema>}

THE CLIENT ON TOP
    Client adds what every caller needed and used to reimplement: an optional on-disk cache for
    single-turn calls (keyed on backend, endpoint, model, budget, temperature and prompt, so a
    changed prompt, model or server is never served a stale answer; written atomically, and a
    corrupt entry is a miss); call_json(), which asks for one JSON object and
    treats a reply that does not parse as an ERROR rather than an empty result; a retry with a
    larger budget for an empty reply, which is a harness failure and never an answer; and an
    opt-in spend cap, EVAL_MAX_CALLS=N, which stops the process BEFORE its (N+1)th HTTP request,
    retries included.

    chat() is never cached: agent runs are samples, and a control needs independent draws.

WHAT IS NEVER DONE
    * No network in tests. The fake backend is the only one a test constructs; the two remote
      backends are exercised against a patched transport that records the request it would send.
    * A key never appears in an error message, a cache file or a transcript.
    * A missing key is BackendUnavailable, which callers map to exit 2 -- SKIPPED, never a pass.

STDLIB ONLY. Python 3.8+.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"


class BackendError(RuntimeError):
    """A model call failed. Never carries a credential."""


class BackendUnavailable(BackendError):
    """The backend cannot run here at all (no key, unknown spec). Callers exit 2: not a pass."""


class SpendCapReached(BackendError):
    """Raised before any request beyond EVAL_MAX_CALLS; nothing past the cap is sent."""


# -- spend guard ------------------------------------------------------------------------------
# OPT-IN: EVAL_MAX_CALLS unset, empty or 0 means no cap. When set, every HTTP request a REMOTE
# backend is about to send counts -- retries included, because a 5xx or a dropped connection does
# not prove the provider did no billable work -- and one past the cap raises before it is sent.
# Cached and fake calls never count. The count is per process, because a run's spend is per process.
_SPEND = {"n": 0}
_SPEND_LOCK = threading.Lock()


def max_calls(env=None) -> int:
    env = os.environ if env is None else env
    raw = (env.get("EVAL_MAX_CALLS") or "").strip()
    try:
        cap = int(raw or 0)
    except ValueError:
        raise BackendError(f"EVAL_MAX_CALLS must be a whole number, got {raw!r}") from None
    if cap < 0:
        raise BackendError(f"EVAL_MAX_CALLS must be >= 0 (0 = no cap), got {cap}")
    return cap


def _charge(label: str) -> None:
    cap = max_calls()
    with _SPEND_LOCK:
        if cap and _SPEND["n"] >= cap:
            raise SpendCapReached(f"EVAL_MAX_CALLS={cap} reached before a call to {label}")
        _SPEND["n"] += 1


def calls_made() -> int:
    return _SPEND["n"]


def _reset_spend_for_tests() -> None:
    with _SPEND_LOCK:
        _SPEND["n"] = 0


# -- the fake ---------------------------------------------------------------------------------
class FakeBackend:
    """Deterministic and offline. Three ways to drive it, checked in this order:

    responder(model, prompt) -> str                for complete()
    chat_responder(model, messages, tools) -> dict for chat()
    neither: complete() returns a fixed reply derived from the prompt's hash, and chat() returns
             that reply as content with no tool calls. Same input, same output, every time.

    `name` is recorded in every transcript and record this toolkit writes, so a fake run can never
    be mistaken for a measurement downstream.
    """

    name = "fake"

    def __init__(self, responder: Optional[Callable[[str, str], str]] = None,
                 chat_responder: Optional[Callable] = None, model: str = "fake-model"):
        self.responder = responder
        self.chat_responder = chat_responder
        self.model = model

    def complete(self, prompt: str, *, model: Optional[str] = None, max_tokens: int = 4000,
                 temperature: Optional[float] = None) -> str:
        if self.responder:
            return self.responder(model or self.model, prompt)
        return "FAKE-REPLY " + hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]

    def chat(self, messages: List[Dict], *, tools: Optional[List[Dict]] = None,
             model: Optional[str] = None, max_tokens: int = 4000) -> Dict:
        if self.chat_responder:
            msg = self.chat_responder(model or self.model, messages, tools)
            return {"content": msg.get("content") or "", "tool_calls": list(msg.get("tool_calls") or [])}
        last = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        return {"content": self.complete(str(last), model=model), "tool_calls": []}


# -- shared transport -------------------------------------------------------------------------
def _post_json(url: str, payload: Dict, headers: Dict[str, str], secret: str, label: str,
               opener=None) -> Dict:
    """POST with retry on 429 / 5xx / transport errors. `opener` is the seam tests patch."""
    opener = opener or urllib.request.urlopen
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(6):
        _charge(label)   # per attempt: the cap bounds requests sent, not logical calls
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with opener(req, timeout=300) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise BackendError(f"{label}: HTTP {exc.code} -- the key was rejected or lacks "
                                   f"access to this model") from None
            if exc.code == 429 or exc.code >= 500:
                time.sleep(min(60, 2 ** attempt * 3))
                continue
            # Redact the WHOLE (bounded) body first, then truncate for display: truncating first
            # leaves a key straddling the cut as a prefix that no longer matches the key.
            raw = exc.read(64 * 1024).decode("utf-8", "replace")
            detail = _redact(raw, secret)[:300]
            raise BackendError(f"{label}: HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            time.sleep(min(60, 2 ** attempt * 3))
    raise BackendError(f"{label}: retries exhausted")


def _redact(text: str, secret: Optional[str]) -> str:
    return text.replace(secret, "[REDACTED]") if secret else text


# -- Anthropic --------------------------------------------------------------------------------
class AnthropicBackend:
    name = "anthropic"

    def __init__(self, model: str, *, env=None, opener=None):
        env = os.environ if env is None else env
        if not model:
            raise BackendUnavailable("anthropic backend needs a model: anthropic:<model-id>")
        key = (env.get("ANTHROPIC_API_KEY") or "").strip()
        if not key:
            raise BackendUnavailable("ANTHROPIC_API_KEY is not set -- nothing can be measured")
        self.model, self._key, self._opener = model, key, opener
        base = (env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
        self.url = base + "/v1/messages" if base else ANTHROPIC_URL

    def _headers(self):
        return {"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json"}

    def complete(self, prompt, *, model=None, max_tokens=4000, temperature=None):
        payload = {"model": model or self.model, "max_tokens": max_tokens,
                   "messages": [{"role": "user", "content": prompt}]}
        if temperature is not None:
            payload["temperature"] = temperature
        out = _post_json(self.url, payload, self._headers(), self._key, f"anthropic:{payload['model']}",
                         self._opener)
        return anthropic_text(out.get("content"))

    def chat(self, messages, *, tools=None, model=None, max_tokens=4000):
        system, converted = to_anthropic_messages(messages)
        payload = {"model": model or self.model, "max_tokens": max_tokens, "messages": converted}
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [{"name": t["name"], "description": t.get("description", ""),
                                 "input_schema": t.get("parameters") or {"type": "object", "properties": {}}}
                                for t in tools]
        out = _post_json(self.url, payload, self._headers(), self._key, f"anthropic:{payload['model']}",
                         self._opener)
        blocks = out.get("content") or []
        calls = [{"id": b.get("id", ""), "name": b.get("name", ""), "arguments": b.get("input") or {}}
                 for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        return {"content": anthropic_text(blocks), "tool_calls": calls}


def anthropic_text(content) -> str:
    """Keep text blocks only. Reasoning blocks are not the answer."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return ""


def to_anthropic_messages(messages: List[Dict]):
    """Neutral -> Messages API. System is hoisted; tool results ride in a user turn; consecutive
    tool results are merged into ONE user turn, because the API wants alternating roles."""
    system = "\n\n".join(m.get("content", "") for m in messages if m.get("role") == "system")
    out: List[Dict] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "assistant":
            blocks = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for c in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"],
                               "input": c.get("arguments") or {}})
            out.append({"role": "assistant", "content": blocks or m.get("content", "")})
        elif role == "tool":
            block = {"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""),
                     "content": m.get("content", "")}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": "user", "content": m.get("content", "")})
    return system, out


# -- OpenAI-compatible ------------------------------------------------------------------------
class OpenAICompatBackend:
    name = "openai"

    def __init__(self, model: str, *, env=None, opener=None):
        env = os.environ if env is None else env
        if not model:
            raise BackendUnavailable("openai backend needs a model: openai:<model-id>")
        key = (env.get("OPENAI_API_KEY") or "").strip()
        if not key:
            raise BackendUnavailable("OPENAI_API_KEY is not set -- nothing can be measured")
        self.model, self._key, self._opener = model, key, opener
        self.url = (env.get("OPENAI_BASE_URL") or OPENAI_DEFAULT_BASE).rstrip("/") + "/chat/completions"

    def _headers(self):
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}

    def _send(self, payload):
        out = _post_json(self.url, payload, self._headers(), self._key, f"openai:{payload['model']}",
                         self._opener)
        try:
            return out["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise BackendError("openai: reply has no choices[0].message") from None

    def complete(self, prompt, *, model=None, max_tokens=4000, temperature=None):
        payload = {"model": model or self.model, "max_tokens": max_tokens,
                   "messages": [{"role": "user", "content": prompt}]}
        if temperature is not None:
            payload["temperature"] = temperature
        return _openai_text(self._send(payload).get("content"))

    def chat(self, messages, *, tools=None, model=None, max_tokens=4000):
        payload = {"model": model or self.model, "max_tokens": max_tokens,
                   "messages": to_openai_messages(messages)}
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}}}}
                for t in tools]
        msg = self._send(payload)
        calls = []
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": c.get("id", ""), "name": fn.get("name", ""), "arguments": args})
        return {"content": _openai_text(msg.get("content")), "tool_calls": calls}


def _openai_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type", "text") == "text")
    return ""


def to_openai_messages(messages: List[Dict]) -> List[Dict]:
    out = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            out.append({"role": "assistant", "content": m.get("content") or "",
                        "tool_calls": [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"],
                                                     "arguments": json.dumps(c.get("arguments") or {})}}
                                       for c in m["tool_calls"]]})
        elif m.get("role") == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""),
                        "content": m.get("content", "")})
        else:
            out.append({"role": m.get("role", "user"), "content": m.get("content", "")})
    return out


# -- selection --------------------------------------------------------------------------------
def from_spec(spec: str, *, env=None, opener=None):
    """'fake' | 'anthropic:<model>' | 'openai:<model>'. Unknown is BackendUnavailable."""
    spec = (spec or "").strip()
    if spec == "fake":
        return FakeBackend()
    kind, _, model = spec.partition(":")
    if kind == "anthropic":
        return AnthropicBackend(model, env=env, opener=opener)
    if kind == "openai":
        return OpenAICompatBackend(model, env=env, opener=opener)
    raise BackendUnavailable(f"unknown backend {spec!r}: use fake, anthropic:<model> or openai:<model>")


# -- the client -------------------------------------------------------------------------------
class Client:
    def __init__(self, backend, cache_dir: Optional[Path] = None):
        self.backend = backend
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.calls = 0
        self.cache_hits = 0

    @property
    def label(self) -> str:
        return f"{self.backend.name}:{getattr(self.backend, 'model', '')}"

    def call(self, prompt: str, *, model: Optional[str] = None, max_tokens: int = 4000,
             temperature: Optional[float] = None) -> str:
        # The endpoint is part of the identity: two OpenAI-compatible servers can serve different
        # models under one model name. The URL carries no key (keys travel in headers), and only
        # its hash is stored.
        key = hashlib.sha256(json.dumps([self.backend.name, getattr(self.backend, "url", ""),
                                         model or getattr(self.backend, "model", ""),
                                         max_tokens, temperature, prompt]).encode()).hexdigest()
        path = self.cache_dir / key[:2] / f"{key}.json" if self.cache_dir else None
        if path is not None and path.is_file():
            try:
                text = json.loads(path.read_text(encoding="utf-8"))["text"]
                if isinstance(text, str) and text.strip():
                    self.cache_hits += 1
                    return text
            except (OSError, ValueError, KeyError, TypeError):
                pass   # a corrupt or partial entry is a miss, never a crash and never an answer
        # An empty reply (the budget spent on reasoning, nothing answered) is an error, never an
        # answer: retry with a larger budget, and never cache it.
        budget = max_tokens
        while True:
            text = self.backend.complete(prompt, model=model, max_tokens=budget, temperature=temperature)
            self.calls += 1
            if text.strip():
                break
            if budget >= 32000:
                raise BackendError(f"{self.label}: empty reply even at max_tokens={budget}")
            budget = min(32000, budget * 2)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            # unique temp file in the same directory, then an atomic rename over the final name
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{key[:8]}-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"backend": self.label, "text": text}, f)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return text

    def call_json(self, prompt: str, *, max_tokens: int = 4000, **kw) -> dict:
        """A reply that does not parse is usually one cut off at the token limit: retry with a
        doubled budget (a different cache key, so the truncated reply is never served again)."""
        prompt = prompt + "\n\nReply with ONE JSON object and nothing else."
        budget = max_tokens
        while True:
            try:
                return parse_json_object(self.call(prompt, max_tokens=budget, **kw))
            except (SpendCapReached, BackendUnavailable):
                raise
            except BackendError:
                if budget >= 32000:
                    raise
                budget = min(32000, budget * 2)

    def chat(self, messages, *, tools=None, model: Optional[str] = None, max_tokens: int = 4000) -> dict:
        self.calls += 1
        return self.backend.chat(messages, tools=tools, model=model, max_tokens=max_tokens)


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def parse_json_object(text: str) -> dict:
    """The one JSON object in a reply, tolerating a code fence or leading prose. A reply with no
    object is BackendError -- never an empty dict, which would read as 'nothing to report'."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for cand in candidates:
        start, end = cand.find("{"), cand.rfind("}")
        if start != -1 and end > start:
            try:
                value = json.loads(cand[start:end + 1])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    raise BackendError(f"reply is not a JSON object: {text[:200]!r}")
