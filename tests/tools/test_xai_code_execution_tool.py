"""Unit tests for tools.xai_code_execution_tool."""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
import requests

from tools import xai_code_execution_tool
from tools.xai_code_execution_tool import (
    RESPONSES_TOOL_TYPE,
    XAI_CODE_EXECUTION_SCHEMA,
    _extract_code_blocks,
    _extract_response_text,
    check_code_execution_requirements,
    xai_code_execution_tool as run_tool,
)


# ---------------------------------------------------------------------------
# Fake requests.post
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self  # type: ignore[attr-defined]
            raise err


class _FakePost:
    def __init__(self, *responses: _FakeResponse):
        self.queue = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, url: str, *, headers, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if not self.queue:
            raise AssertionError("ran out of mocked responses")
        return self.queue.pop(0)


@pytest.fixture
def fake_post(monkeypatch):
    holder: Dict[str, _FakePost] = {}

    def install(*responses: _FakeResponse) -> _FakePost:
        fp = _FakePost(*responses)
        holder["fp"] = fp
        monkeypatch.setattr(xai_code_execution_tool.requests, "post", fp)
        monkeypatch.setattr(xai_code_execution_tool.time, "sleep", lambda _s: None)
        return fp

    return install


@pytest.fixture(autouse=True)
def _no_disk_config(monkeypatch):
    monkeypatch.setattr(xai_code_execution_tool, "_load_code_execution_config", lambda: {})


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "sk-test-codeexec")


def _ok(answer: str = "Result is 42", code_blocks=None) -> _FakeResponse:
    out: List[Dict[str, Any]] = list(code_blocks or [])
    out.append({
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": answer}],
    })
    return _FakeResponse(200, {
        "id": "resp-1",
        "object": "response",
        "status": "completed",
        "output": out,
    })


# ---------------------------------------------------------------------------
# Requirements / schema
# ---------------------------------------------------------------------------

class TestRequirements:
    def test_unavailable_without_key(self, monkeypatch):
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        assert check_code_execution_requirements() is False

    def test_blank_key_unavailable(self, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "   ")
        assert check_code_execution_requirements() is False

    def test_available_with_key(self, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "sk")
        assert check_code_execution_requirements() is True


class TestSchema:
    def test_required_prompt(self):
        assert XAI_CODE_EXECUTION_SCHEMA["parameters"]["required"] == ["prompt"]

    def test_optional_params(self):
        props = XAI_CODE_EXECUTION_SCHEMA["parameters"]["properties"]
        for key in ("prompt", "instructions", "model"):
            assert key in props


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------

class TestArgValidation:
    def test_empty_prompt_returns_error(self, api_key):
        out = json.loads(run_tool(""))
        assert out["success"] is False
        assert "prompt" in out["error"].lower()

    def test_whitespace_prompt_returns_error(self, api_key):
        out = json.loads(run_tool("   "))
        assert out["success"] is False

    def test_missing_api_key_returns_error(self, monkeypatch):
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        out = json.loads(run_tool("compute 2+2"))
        assert out["success"] is False
        assert "XAI_API_KEY" in out["error"]


# ---------------------------------------------------------------------------
# Body construction
# ---------------------------------------------------------------------------

class TestBodyConstruction:
    def test_endpoint_is_responses(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi")
        assert fp.calls[0]["url"].endswith("/responses")

    def test_default_model(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi")
        assert fp.calls[0]["json"]["model"] == "grok-4.3"

    def test_explicit_model_overrides_default(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi", model="grok-4.20-multi-agent-0309")
        assert fp.calls[0]["json"]["model"] == "grok-4.20-multi-agent-0309"

    def test_tool_type_is_code_interpreter(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi")
        assert fp.calls[0]["json"]["tools"] == [{"type": "code_interpreter"}]
        assert RESPONSES_TOOL_TYPE == "code_interpreter"

    def test_input_is_user_message_with_prompt(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("compute 2+2")
        body_input = fp.calls[0]["json"]["input"]
        assert body_input == [{"role": "user", "content": "compute 2+2"}]

    def test_instructions_threaded_when_set(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi", instructions="be precise")
        assert fp.calls[0]["json"]["instructions"] == "be precise"

    def test_instructions_omitted_when_blank(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi", instructions="   ")
        assert "instructions" not in fp.calls[0]["json"]

    def test_store_false(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi")
        assert fp.calls[0]["json"]["store"] is False

    def test_headers(self, api_key, fake_post):
        fp = fake_post(_ok())
        run_tool("hi")
        h = fp.calls[0]["headers"]
        assert h["Authorization"] == "Bearer sk-test-codeexec"
        assert h["Content-Type"] == "application/json"
        assert h["User-Agent"].startswith("Hermes-Agent/")


# ---------------------------------------------------------------------------
# Code block extraction
# ---------------------------------------------------------------------------

class TestCodeBlockExtraction:
    def test_recognizes_code_interpreter_call_item(self):
        payload = {
            "output": [
                {"type": "code_interpreter_call",
                 "code": "print(2+2)",
                 "outputs": [{"type": "stdout", "text": "4\n"}],
                 "status": "completed"},
                {"type": "message",
                 "content": [{"type": "output_text", "text": "result is 4"}]},
            ],
        }
        blocks = _extract_code_blocks(payload)
        assert len(blocks) == 1
        assert blocks[0]["code"] == "print(2+2)"
        assert blocks[0]["outputs"] == [{"type": "stdout", "text": "4\n"}]
        assert blocks[0]["status"] == "completed"

    def test_recognizes_code_interpreter_item(self):
        payload = {
            "output": [
                {"type": "code_interpreter", "code": "x=1", "outputs": []},
            ],
        }
        blocks = _extract_code_blocks(payload)
        assert len(blocks) == 1
        assert blocks[0]["code"] == "x=1"

    def test_recognizes_tool_use_with_code_in_name(self):
        payload = {
            "output": [
                {"type": "tool_use", "name": "code_interpreter",
                 "input": {"code": "y=2"}, "output": [{"text": "ok"}]},
            ],
        }
        blocks = _extract_code_blocks(payload)
        assert len(blocks) == 1
        assert blocks[0]["code"] == "y=2"

    def test_falls_back_to_input_field(self):
        payload = {
            "output": [
                {"type": "code_interpreter_call",
                 "input": "fallback code",
                 "outputs": []},
            ],
        }
        blocks = _extract_code_blocks(payload)
        assert blocks[0]["code"] == "fallback code"

    def test_skips_non_code_items(self):
        payload = {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "hi"}]},
                {"type": "reasoning", "content": []},
            ],
        }
        assert _extract_code_blocks(payload) == []

    def test_handles_missing_output(self):
        assert _extract_code_blocks({}) == []
        assert _extract_code_blocks({"output": []}) == []


# ---------------------------------------------------------------------------
# Response shape
# ---------------------------------------------------------------------------

class TestResponseShape:
    def test_returns_answer_text(self, api_key, fake_post):
        fake_post(_ok(answer="The result is 42"))
        out = json.loads(run_tool("compute"))
        assert out["success"] is True
        assert out["answer"] == "The result is 42"

    def test_returns_code_blocks(self, api_key, fake_post):
        fake_post(_ok(
            answer="Done",
            code_blocks=[{
                "type": "code_interpreter_call",
                "code": "import math; print(math.pi)",
                "outputs": [{"type": "stdout", "text": "3.14159..."}],
                "status": "completed",
            }],
        ))
        out = json.loads(run_tool("pi"))
        assert len(out["code_blocks"]) == 1
        assert "math.pi" in out["code_blocks"][0]["code"]

    def test_returns_full_raw_payload(self, api_key, fake_post):
        fake_post(_ok())
        out = json.loads(run_tool("hi"))
        assert out["raw"]["id"] == "resp-1"
        assert out["raw"]["status"] == "completed"

    def test_extract_text_legacy_field(self):
        assert _extract_response_text({"output_text": "legacy"}) == "legacy"

    def test_extract_text_concatenates_multiple_pieces(self):
        payload = {
            "output": [
                {"type": "message",
                 "content": [
                     {"type": "output_text", "text": "Part1"},
                     {"type": "output_text", "text": "Part2"},
                 ]},
            ],
        }
        assert _extract_response_text(payload) == "Part1\n\nPart2"


# ---------------------------------------------------------------------------
# HTTP errors / retry
# ---------------------------------------------------------------------------

class TestHttpErrors:
    def test_401_returns_error_json(self, api_key, fake_post):
        fake_post(_FakeResponse(401, text='{"error":"bad key"}'))
        out = json.loads(run_tool("hi"))
        assert out["success"] is False
        assert "401" in out["error"]
        assert out["error_type"] == "HTTPError"

    def test_500_retries_then_succeeds(self, api_key, monkeypatch, fake_post):
        fp = fake_post(_FakeResponse(500, text="oops"), _ok(answer="OK"))
        monkeypatch.setattr(xai_code_execution_tool, "_get_code_execution_retries", lambda: 1)
        out = json.loads(run_tool("hi"))
        assert out["success"] is True
        assert out["answer"] == "OK"
        assert len(fp.calls) == 2

    def test_500_exhausts_retries(self, api_key, monkeypatch, fake_post):
        fake_post(_FakeResponse(500, text="boom"), _FakeResponse(500, text="boom"))
        monkeypatch.setattr(xai_code_execution_tool, "_get_code_execution_retries", lambda: 1)
        out = json.loads(run_tool("hi"))
        assert out["success"] is False
        assert "500" in out["error"]

    def test_4xx_does_not_retry(self, api_key, monkeypatch, fake_post):
        fp = fake_post(_FakeResponse(403, text="forbidden"))
        monkeypatch.setattr(xai_code_execution_tool, "_get_code_execution_retries", lambda: 5)
        out = json.loads(run_tool("hi"))
        assert out["success"] is False
        assert len(fp.calls) == 1
