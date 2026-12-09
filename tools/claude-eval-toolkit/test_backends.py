#!/usr/bin/env python3
"""Offline controls for backends.py and agent.py. No network: the two remote backends are driven
through a patched transport that records the request it would have sent.

    python tools/claude-eval-toolkit/test_backends.py
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import backends as B  # noqa: E402
from agent import run_agent  # noqa: E402

FAKE_KEY = "FAKE-TOKEN-0000"


class Recorder:
    """Stands in for urllib.request.urlopen. Returns queued replies; records every request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append({"url": req.full_url, "headers": dict(req.header_items()),
                              "body": json.loads(req.data)})
        nxt = self.replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return io.BytesIO(json.dumps(nxt).encode())


def http_error(code, body=b""):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))


class FakeBackendTests(unittest.TestCase):
    def test_default_is_deterministic(self):
        f = B.FakeBackend()
        self.assertEqual(f.complete("same"), f.complete("same"))
        self.assertNotEqual(f.complete("a"), f.complete("b"))

    def test_spec_selects_fake_and_refuses_unknown(self):
        self.assertIsInstance(B.from_spec("fake"), B.FakeBackend)
        with self.assertRaises(B.BackendUnavailable):
            B.from_spec("mystery:model")

    def test_missing_key_is_unavailable_not_a_silent_fallback(self):
        for spec in ("anthropic:m", "openai:m"):
            with self.subTest(spec=spec), self.assertRaises(B.BackendUnavailable):
                B.from_spec(spec, env={})

    def test_no_model_is_unavailable(self):
        with self.assertRaises(B.BackendUnavailable):
            B.from_spec("anthropic:", env={"ANTHROPIC_API_KEY": FAKE_KEY})


class AnthropicTests(unittest.TestCase):
    def test_request_shape_and_text_only(self):
        rec = Recorder({"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "hi"}]})
        b = B.AnthropicBackend("model-x", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        self.assertEqual(b.complete("q", max_tokens=10), "hi")
        r = rec.requests[0]
        self.assertTrue(r["url"].endswith("/v1/messages"))
        self.assertEqual(r["body"]["model"], "model-x")
        self.assertNotIn("temperature", r["body"], "temperature must be sent only when asked for")
        self.assertEqual({k.lower(): v for k, v in r["headers"].items()}["x-api-key"], FAKE_KEY)

    def test_tool_round_trip(self):
        rec = Recorder({"content": [{"type": "tool_use", "id": "t1", "name": "read_file",
                                     "input": {"path": "a.txt"}}]})
        b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "t0", "name": "list_files",
                                                                     "arguments": {}}]},
                {"role": "tool", "tool_call_id": "t0", "content": "a.txt"}]
        out = b.chat(msgs, tools=[{"name": "read_file", "parameters": {"type": "object"}}])
        self.assertEqual(out["tool_calls"], [{"id": "t1", "name": "read_file", "arguments": {"path": "a.txt"}}])
        body = rec.requests[0]["body"]
        self.assertEqual(body["system"], "S")
        self.assertEqual([m["role"] for m in body["messages"]], ["user", "assistant", "user"])
        self.assertEqual(body["messages"][2]["content"][0]["type"], "tool_result")
        self.assertEqual(body["tools"][0]["input_schema"], {"type": "object"})

    def test_rejected_key_never_appears_in_the_error(self):
        rec = Recorder(http_error(400, b"bad request for " + FAKE_KEY.encode()))
        b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        with self.assertRaises(B.BackendError) as cm:
            b.complete("q")
        self.assertNotIn(FAKE_KEY, str(cm.exception))
        rec = Recorder(http_error(401))
        b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        with self.assertRaises(B.BackendError) as cm:
            b.complete("q")
        self.assertNotIn(FAKE_KEY, str(cm.exception))


    def test_key_crossing_the_truncation_boundary_is_redacted(self):
        """The body was cut to 300 bytes BEFORE redaction, so a key straddling byte 300 survived
        as a prefix that no longer matched the whole key."""
        key = "FAKE-TOKEN-" + "0123456789" * 4
        for pad in (250, 260, 267, 275, 280, 10):   # key starts at pad+13; the old cut was at byte 300
            body = (b"x" * pad) + b" echoed key: " + key.encode() + b" tail"
            rec = Recorder(http_error(400, body))
            b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": key}, opener=rec)
            with self.subTest(pad=pad), self.assertRaises(B.BackendError) as cm:
                b.complete("q")
            msg = str(cm.exception)
            self.assertNotIn(key[:8], msg, "a fragment of the key survived redaction")


class OpenAITests(unittest.TestCase):
    def test_base_url_and_tool_arguments_parsed(self):
        rec = Recorder({"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_file",
                                                          "arguments": "{\"path\": \"x\"}"}}]}}]})
        b = B.OpenAICompatBackend("m", env={"OPENAI_API_KEY": FAKE_KEY,
                                            "OPENAI_BASE_URL": "http://localhost:9/v1/"}, opener=rec)
        out = b.chat([{"role": "user", "content": "u"}], tools=[{"name": "read_file"}])
        self.assertEqual(rec.requests[0]["url"], "http://localhost:9/v1/chat/completions")
        self.assertEqual(out, {"content": "", "tool_calls": [{"id": "c1", "name": "read_file",
                                                              "arguments": {"path": "x"}}]})


class SpendCapTests(unittest.TestCase):
    def setUp(self):
        B._reset_spend_for_tests()
        self._old = B.os.environ.get("EVAL_MAX_CALLS")

    def tearDown(self):
        if self._old is None:
            B.os.environ.pop("EVAL_MAX_CALLS", None)
        else:
            B.os.environ["EVAL_MAX_CALLS"] = self._old
        B._reset_spend_for_tests()

    def test_cap_refuses_before_sending(self):
        B.os.environ["EVAL_MAX_CALLS"] = "1"
        rec = Recorder({"content": [{"type": "text", "text": "a"}]}, {"content": [{"type": "text", "text": "b"}]})
        b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        b.complete("one")
        with self.assertRaises(B.SpendCapReached):
            b.complete("two")
        self.assertEqual(len(rec.requests), 1, "the request past the cap was sent")

    def test_retries_count_against_the_cap(self):
        """A retried request is a new request: a dropped response does not prove nothing was
        billed. With EVAL_MAX_CALLS=2 no more than two HTTP requests may leave."""
        B.os.environ["EVAL_MAX_CALLS"] = "2"
        rec = Recorder(*[http_error(500) for _ in range(6)])
        b = B.AnthropicBackend("m", env={"ANTHROPIC_API_KEY": FAKE_KEY}, opener=rec)
        with mock.patch.object(B.time, "sleep", lambda s: None), self.assertRaises(B.SpendCapReached):
            b.complete("q")
        self.assertEqual(len(rec.requests), 2)

    def test_bad_cap_value_refuses(self):
        self.assertRaises(B.BackendError, B.max_calls, {"EVAL_MAX_CALLS": "lots"})
        self.assertRaises(B.BackendError, B.max_calls, {"EVAL_MAX_CALLS": "-1"})
        self.assertEqual(B.max_calls({}), 0)


class ClientTests(unittest.TestCase):
    def test_empty_reply_is_retried_never_cached(self):
        seq = iter(["", "{\"ok\": 1}"])
        c = B.Client(B.FakeBackend(responder=lambda m, p: next(seq)), cache_dir=Path(tempfile.mkdtemp()))
        self.assertEqual(c.call_json("x"), {"ok": 1})
        self.assertEqual(c.calls, 2)

    def test_truncated_json_is_retried(self):
        seq = iter(['{"a": [ cut off', '{"ok": 2}'])
        c = B.Client(B.FakeBackend(responder=lambda m, p: next(seq)))
        self.assertEqual(c.call_json("y"), {"ok": 2})

    def test_cache_serves_reruns(self):
        d = Path(tempfile.mkdtemp())
        c = B.Client(B.FakeBackend(), cache_dir=d)
        first = c.call("p")
        self.assertEqual(c.call("p"), first)
        self.assertEqual((c.calls, c.cache_hits), (1, 1))

    def test_cache_is_keyed_on_the_endpoint(self):
        """Two OpenAI-compatible servers, same model name, same prompt, one cache dir: the second
        must not be served the first one's answer."""
        d = Path(tempfile.mkdtemp())
        answers = []
        for base, text in (("http://one.invalid/v1", "from one"), ("http://two.invalid/v1", "from two")):
            rec = Recorder({"choices": [{"message": {"content": text}}]})
            backend = B.OpenAICompatBackend("same-model", env={"OPENAI_API_KEY": FAKE_KEY,
                                                               "OPENAI_BASE_URL": base}, opener=rec)
            answers.append(B.Client(backend, cache_dir=d).call("same prompt"))
        self.assertEqual(answers, ["from one", "from two"])

    def test_corrupt_cache_entry_is_a_miss_and_writes_are_atomic(self):
        d = Path(tempfile.mkdtemp())
        c = B.Client(B.FakeBackend(), cache_dir=d)
        first = c.call("p")
        entry = next(d.rglob("*.json"))
        entry.write_text('{"text": "half wr', encoding="utf-8")   # a reader saw a partial write
        c2 = B.Client(B.FakeBackend(), cache_dir=d)
        self.assertEqual(c2.call("p"), first)
        self.assertEqual((c2.calls, c2.cache_hits), (1, 0))
        self.assertEqual(json.loads(entry.read_text(encoding="utf-8"))["text"], first)
        self.assertEqual([p.name for p in d.rglob("*") if p.is_file() and not p.name.endswith(".json")], [],
                         "a temporary file was left behind")

    def test_unparseable_reply_raises(self):
        self.assertEqual(B.parse_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        with self.assertRaises(B.BackendError):
            B.parse_json_object("no json here")


def read_through_agent(files, path):
    """What the agent's read_file returns for `path`."""
    seen = []
    script = iter([{"content": "", "tool_calls": [{"id": "t", "name": "read_file", "arguments": {"path": path}}]},
                   {"content": "done"}])

    def responder(m, msgs, t):
        seen.append([x for x in msgs if x["role"] == "tool"])
        return next(script)
    run_agent(B.Client(B.FakeBackend(chat_responder=responder)), user="u", files=files)
    return seen[-1][0]["content"]


class AgentTests(unittest.TestCase):
    def test_trace_records_reads_and_reply_returned(self):
        script = iter([{"content": "", "tool_calls": [{"id": "t1", "name": "read_file",
                                                       "arguments": {"path": "alert.txt"}}]},
                       {"content": "Severity 2: one region degraded."}])
        c = B.Client(B.FakeBackend(chat_responder=lambda m, msgs, t: next(script)))
        out = run_agent(c, user="triage alert.txt", files={"alert.txt": "5xx up"})
        self.assertEqual(out["trace"], [{"turn": 0, "tool": "read_file", "args": {"path": "alert.txt"}}])
        self.assertTrue(out["complete"])
        self.assertEqual(out["reply"], "Severity 2: one region degraded.")

    def test_never_answering_is_incomplete(self):
        c = B.Client(B.FakeBackend(chat_responder=lambda m, msgs, t: {
            "content": "", "tool_calls": [{"id": "x", "name": "list_files", "arguments": {}}]}))
        out = run_agent(c, user="u", files={}, max_turns=3)
        self.assertFalse(out["complete"])
        self.assertEqual(len(out["trace"]), 3)

    def test_empty_reply_retried_then_incomplete(self):
        c = B.Client(B.FakeBackend(chat_responder=lambda m, msgs, t: {"content": ""}))
        out = run_agent(c, user="u", files={})
        self.assertFalse(out["complete"])
        self.assertEqual(out["empty_retries"], 2)

    def test_read_outside_workspace_is_an_error_and_traced(self):
        script = iter([{"content": "", "tool_calls": [{"id": "t", "name": "read_file",
                                                       "arguments": {"path": "private/gold.json"}}]},
                       {"content": "done"}])
        seen = []

        def responder(m, msgs, t):
            seen.append([x for x in msgs if x["role"] == "tool"])
            return next(script)
        out = run_agent(B.Client(B.FakeBackend(chat_responder=responder)), user="u", files={"a": "x"})
        self.assertIn("ERROR: no file named", seen[-1][0]["content"])
        self.assertEqual(out["trace"], [{"turn": 0, "tool": "read_file", "args": {"path": "private/gold.json"}}])
        self.assertEqual(out["reply"], "done")

    def test_workspace_paths_are_resolved_not_stripped(self):
        files = {"report.txt": "R", ".hidden": "H", "dir/a.txt": "A"}
        for path, expected in (("report.txt", "R"), ("./report.txt", "R"), (".hidden", "H"),
                               ("./.hidden", "H"), ("dir/a.txt", "A"), ("dir\\a.txt", "A"),
                               ("./dir/./a.txt", "A")):
            with self.subTest(path=path):
                self.assertEqual(read_through_agent(files, path), expected)
        for path in ("../report.txt", "/report.txt", "\\report.txt", "C:/report.txt", "C:report.txt",
                     "dir/../report.txt", "...", "hidden", ""):
            with self.subTest(path=path):
                self.assertTrue(read_through_agent(files, path).startswith("ERROR"), path)


if __name__ == "__main__":
    unittest.main()
