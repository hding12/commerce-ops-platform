from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import dataclass
from typing import Any


class LLMError(Exception):
    """Raised when local LLM inference fails."""


@dataclass
class ChatMessage:
    role: str
    content: Any


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for Spanish/English mix."""
    return len(text) // 4


def _first_error_source(exc: Exception) -> str:
    exc_name = type(exc).__name__
    if "timeout" in exc_name.lower():
        return "timeout"
    if "Missing content" in str(exc):
        return "missing-content"
    if "not valid JSON" in str(exc):
        return "invalid-json"
    if "truncated" in str(exc):
        return "truncation"
    return "llm-request"


class LMStudioClient:
    def __init__(self, base_url: str = "http://127.0.0.1:1234", timeout_seconds: int = 120):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def chat_json(
        self,
        model: str,
        messages: list[ChatMessage],
        temperature: float = 0.1,
        max_tokens: int = 800,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Legacy compatibility — returns parsed JSON or raises LLMError on failure."""
        result, diag = self.chat_json_with_diagnostics(
            model, messages, temperature, max_tokens, timeout_seconds,
        )
        if diag.get("error_key"):
            raise LLMError(diag.get("error_message", "LLM call failed"))
        return result

    def chat_json_with_diagnostics(
        self,
        model: str,
        messages: list[ChatMessage],
        temperature: float = 0.1,
        max_tokens: int = 800,
        timeout_seconds: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Call LLM and return (parsed_result, diagnostics).

        Diagnostics always returns a dict with keys:
            model, timeout_seconds, prompt_chars, prompt_estimated_tokens,
            latency_ms, response_chars, finish_reason (or None).
        On failure, result is {} and diagnostics includes error_key, error_message.
        """
        prompt_chars = sum(len(m.content) if isinstance(m.content, str) else len(str(m.content)) for m in messages)
        prompt_tokens = prompt_chars // 4

        payload = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": message.role, "content": message.content}
                for message in messages
            ],
        }
        request = urllib.request.Request(
            url=f"{self.base_url}/v1/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        effective_timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        t0 = time.perf_counter()

        diagnostics: dict[str, Any] = {
            "model": model,
            "timeout_seconds": effective_timeout,
            "prompt_chars": prompt_chars,
            "prompt_estimated_tokens": prompt_tokens,
            "latency_ms": None,
            "response_chars": None,
            "finish_reason": None,
            "error_key": None,
            "error_message": None,
        }

        try:
            with urllib.request.urlopen(request, timeout=effective_timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            diagnostics["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            diagnostics["error_key"] = _first_error_source(exc)
            diagnostics["error_message"] = str(exc)
            return {}, diagnostics

        diagnostics["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)

        try:
            choice = body["choices"][0]
            content = choice["message"]["content"]
        except Exception as exc:
            diagnostics["error_key"] = "missing-content"
            diagnostics["error_message"] = str(exc)
            return {}, diagnostics

        diagnostics["response_chars"] = len(content or "")
        diagnostics["finish_reason"] = choice.get("finish_reason")

        if choice.get("finish_reason") == "length":
            diagnostics["error_key"] = "truncation"
            diagnostics["error_message"] = (
                f"LLM response truncated (finish_reason=length, max_tokens={max_tokens})"
            )
            return {}, diagnostics

        try:
            result = json.loads(_clean_json_text(content))
            return result, diagnostics
        except json.JSONDecodeError as exc:
            diagnostics["error_key"] = "invalid-json"
            diagnostics["error_message"] = str(exc)
            return {}, diagnostics


def _clean_json_text(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped
