"""xAI code-interpreter tool — let Grok run Python in xAI's server-side
sandbox to answer questions that require computation.

xAI's Responses API exposes a built-in ``code_interpreter`` tool: pass
``tools: [{"type": "code_interpreter"}]`` and Grok will, when it deems
necessary, write Python and execute it server-side, ground the answer
in the result, and return both. The sandbox ships with NumPy, Pandas,
Matplotlib, SciPy and the standard scientific stack pre-installed; no
external network and only a limited filesystem inside the sandbox.

Hermes already has a local ``execute_code`` tool that runs Python on
the user's machine. ``xai_code_execution`` is the *server-side* peer:
useful when the agent runs on a minimal host, when the user wants the
sandboxing guarantees of xAI's environment, or when reasoning over
data the agent doesn't have local Python deps for.

Reference: https://docs.x.ai/developers/tools/code-execution
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

import requests

from tools.registry import registry, tool_error
from tools.xai_http import hermes_xai_user_agent


logger = logging.getLogger(__name__)


DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_CODE_EXECUTION_MODEL = "grok-4.3"
DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS = 240
DEFAULT_CODE_EXECUTION_RETRIES = 2

# xAI's Responses API uses the OpenAI-compatible name ``code_interpreter``
# for this built-in tool. (The xAI SDK exposes the same capability under
# ``code_execution``.) We're calling Responses directly, so use the API name.
RESPONSES_TOOL_TYPE = "code_interpreter"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _get_xai_base_url() -> str:
    return (os.getenv("XAI_BASE_URL") or DEFAULT_XAI_BASE_URL).strip().rstrip("/")


def _load_code_execution_config() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config
        return load_config().get("code_execution", {}) or {}
    except Exception:
        return {}


def _get_code_execution_model() -> str:
    cfg = _load_code_execution_config()
    return (cfg.get("model") or DEFAULT_CODE_EXECUTION_MODEL).strip()


def _get_code_execution_timeout_seconds() -> int:
    cfg = _load_code_execution_config()
    raw = cfg.get("timeout_seconds", DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS)
    try:
        return max(30, int(raw))
    except Exception:
        return DEFAULT_CODE_EXECUTION_TIMEOUT_SECONDS


def _get_code_execution_retries() -> int:
    cfg = _load_code_execution_config()
    raw = cfg.get("retries", DEFAULT_CODE_EXECUTION_RETRIES)
    try:
        return max(0, int(raw))
    except Exception:
        return DEFAULT_CODE_EXECUTION_RETRIES


def check_code_execution_requirements() -> bool:
    return bool(os.getenv("XAI_API_KEY", "").strip())


# ---------------------------------------------------------------------------
# Response shape helpers
# ---------------------------------------------------------------------------

def _extract_response_text(payload: Dict[str, Any]) -> str:
    """Extract the model's final natural-language answer."""
    output_text = str(payload.get("output_text") or "").strip()
    if output_text:
        return output_text

    parts: List[str] = []
    for item in payload.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if content.get("type") in ("output_text", "text"):
                text = str(content.get("text") or "").strip()
                if text:
                    parts.append(text)
    return "\n\n".join(parts).strip()


def _extract_code_blocks(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Walk ``output[]`` for code-interpreter tool-call items and surface
    the code that was executed plus any captured outputs.

    The exact shape varies across SDK versions; we accept both
    ``code_interpreter_call`` items (object-style with ``code``/``outputs``)
    and the newer ``tool_use`` envelopes that wrap a ``code_interpreter``
    call. Items we can't recognize are passed through verbatim under
    ``raw_item`` so the caller can still inspect them.
    """
    blocks: List[Dict[str, Any]] = []
    for item in payload.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "")

        if item_type in ("code_interpreter_call", "code_interpreter"):
            blocks.append({
                "code": item.get("code") or item.get("input") or "",
                "outputs": item.get("outputs") or [],
                "status": item.get("status"),
                "raw_item": item,
            })
            continue

        if item_type == "tool_use":
            tool_name = (item.get("name") or item.get("tool") or "")
            if "code" in tool_name.lower() or tool_name == RESPONSES_TOOL_TYPE:
                blocks.append({
                    "code": (item.get("input") or {}).get("code", "")
                            if isinstance(item.get("input"), dict)
                            else str(item.get("input") or ""),
                    "outputs": item.get("output") or item.get("outputs") or [],
                    "status": item.get("status"),
                    "raw_item": item,
                })
    return blocks


def _http_error_message(exc: requests.HTTPError) -> str:
    resp = getattr(exc, "response", None)
    if resp is None:
        return str(exc)
    try:
        body = resp.text or ""
    except Exception:
        body = ""
    code = getattr(resp, "status_code", "?")
    return f"HTTP {code}: {body[:300]}"


# ---------------------------------------------------------------------------
# Public tool entry point
# ---------------------------------------------------------------------------

def xai_code_execution_tool(
    prompt: str,
    instructions: str = "",
    model: str = "",
) -> str:
    """Ask Grok a question that may require running Python in xAI's sandbox.

    The model decides whether to execute code; this tool exposes the
    option without forcing it. Returns a JSON-encoded result with the
    model's final answer plus any code blocks it executed.

    Parameters
    ----------
    prompt : str
        Required user question.
    instructions : str, optional
        System prompt — Responses API alternative to a system message.
    model : str, optional
        Override the configured xAI model for this single call.

    Returns
    -------
    str
        JSON-encoded ``{success, provider, tool, model, query, answer,
        code_blocks, raw}`` on success, or
        ``{success: false, error, error_type, ...}`` on failure.
    """
    if not prompt or not prompt.strip():
        return tool_error(
            "prompt is required for xai_code_execution",
            success=False, provider="xai", tool="code_execution",
        )

    api_key = os.getenv("XAI_API_KEY", "").strip()
    if not api_key:
        return tool_error(
            "XAI_API_KEY is not set",
            success=False, provider="xai", tool="code_execution",
        )

    try:
        chosen_model = model.strip() if model and model.strip() else _get_code_execution_model()

        payload: Dict[str, Any] = {
            "model": chosen_model,
            "input": [{"role": "user", "content": prompt.strip()}],
            "tools": [{"type": RESPONSES_TOOL_TYPE}],
            "store": False,
        }
        if instructions and instructions.strip():
            payload["instructions"] = instructions.strip()

        timeout_seconds = _get_code_execution_timeout_seconds()
        max_retries = _get_code_execution_retries()
        response: Optional[requests.Response] = None
        for attempt in range(max_retries + 1):
            try:
                response = requests.post(
                    f"{_get_xai_base_url()}/responses",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": hermes_xai_user_agent(),
                    },
                    json=payload,
                    timeout=timeout_seconds,
                )
                response.raise_for_status()
                break
            except requests.HTTPError as e:
                status_code = getattr(getattr(e, "response", None), "status_code", None)
                if status_code is None or status_code < 500 or attempt >= max_retries:
                    raise
                logger.warning(
                    "xai_code_execution upstream failure on attempt %s/%s: %s",
                    attempt + 1, max_retries + 1, _http_error_message(e),
                )
                time.sleep(min(5.0, 1.5 * (attempt + 1)))
            except (requests.ReadTimeout, requests.ConnectionError) as e:
                if attempt >= max_retries:
                    raise
                logger.warning(
                    "xai_code_execution transient failure on attempt %s/%s: %s",
                    attempt + 1, max_retries + 1, e,
                )
                time.sleep(min(5.0, 1.5 * (attempt + 1)))

        if response is None:
            raise RuntimeError("xai_code_execution request did not return a response")

        data = response.json()
        answer = _extract_response_text(data)
        code_blocks = _extract_code_blocks(data)

        return json.dumps(
            {
                "success": True,
                "provider": "xai",
                "tool": "code_execution",
                "model": payload["model"],
                "query": prompt.strip(),
                "answer": answer,
                "code_blocks": code_blocks,
                "raw": data,
            },
            ensure_ascii=False,
            default=str,
        )
    except requests.HTTPError as e:
        logger.error("xai_code_execution failed: %s", e, exc_info=True)
        return json.dumps(
            {
                "success": False,
                "provider": "xai",
                "tool": "code_execution",
                "error": _http_error_message(e),
                "error_type": type(e).__name__,
            },
            ensure_ascii=False,
        )
    except requests.ReadTimeout as e:
        logger.error("xai_code_execution timed out: %s", e, exc_info=True)
        return json.dumps(
            {
                "success": False,
                "provider": "xai",
                "tool": "code_execution",
                "error": (
                    f"xAI code_execution timed out after "
                    f"{_get_code_execution_timeout_seconds()} seconds"
                ),
                "error_type": type(e).__name__,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error("xai_code_execution failed: %s", e, exc_info=True)
        return json.dumps(
            {
                "success": False,
                "provider": "xai",
                "tool": "code_execution",
                "error": str(e),
                "error_type": type(e).__name__,
            },
            ensure_ascii=False,
        )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------

XAI_CODE_EXECUTION_SCHEMA = {
    "name": "xai_code_execution",
    "description": (
        "Ask Grok a question that may require Python computation. "
        "Routes through xAI's Responses API with the code_interpreter "
        "built-in tool — the model writes and runs Python in xAI's "
        "server-side sandbox (NumPy, Pandas, Matplotlib, SciPy "
        "pre-installed, no external network, limited filesystem). "
        "Use this instead of the local execute_code tool when running "
        "on a minimal host or when xAI's sandboxing matters."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Required user question that may require code to answer.",
            },
            "instructions": {
                "type": "string",
                "description": "Optional system prompt prepended to the conversation.",
            },
            "model": {
                "type": "string",
                "description": (
                    "Override the configured xAI model. Defaults to "
                    "config code_execution.model or 'grok-4.3'."
                ),
            },
        },
        "required": ["prompt"],
    },
}


def _handle_xai_code_execution_tool_call(args: Dict[str, Any], **_kw: Any) -> str:
    return xai_code_execution_tool(
        prompt=str(args.get("prompt") or ""),
        instructions=str(args.get("instructions") or ""),
        model=str(args.get("model") or ""),
    )


registry.register(
    name="xai_code_execution",
    toolset="xai_code_execution",
    schema=XAI_CODE_EXECUTION_SCHEMA,
    handler=_handle_xai_code_execution_tool_call,
    check_fn=check_code_execution_requirements,
    emoji="🐍",
)
