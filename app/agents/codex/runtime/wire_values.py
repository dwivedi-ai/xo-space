"""Reads single values out of what Codex sends: token counts, tool inputs, errors."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from app.agents.codex.runtime.tools import Call
from app.agents.shared.contract import Error, Event, TokenUsage
from app.agents.shared.wording import one_line

#: A run's title is one line of at most this many characters (contract RunInfo).
RUN_TITLE_MAX = 80
#: codex's error kinds worth trying again later (ch 07 §5.1): the engine
#: re-queues the input with backoff instead of consuming it.
RETRYABLE_ERRORS = {"serverOverloaded": "overloaded", "internalServerError": "api_error",
                    "httpConnectionFailed": "api_error", "responseStreamConnectionFailed": "api_error",
                    "responseStreamDisconnected": "api_error", "responseTooManyFailedAttempts": "api_error",
                    # As claude's 429: the account's rate-limit event closes the pool until the reset first.
                    "usageLimitExceeded": "api_error", "rateLimitExceeded": "api_error"}


@dataclass(frozen=True)
class Out:
    """One event to deliver: its class and fields (``turn_id`` and ``run``
    included where they apply); the session adds the envelope."""

    cls: type[Event]
    fields: dict[str, Any]


def _item(params: dict[str, Any]) -> dict[str, Any]:
    return params["item"] if isinstance(params.get("item"), dict) else {}


def _breakdown(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, int) and not isinstance(v, bool)}


def token_usage(counts: dict[str, int], *, context_tokens: int | None = None,
                context_window: int | None = None) -> TokenUsage:
    """codex's token counts in the contract's terms: its ``inputTokens``
    include the cached ones, which the contract counts apart."""
    cached = counts.get("cachedInputTokens", 0)
    return TokenUsage(input=max(counts.get("inputTokens", 0) - cached, 0), output=counts.get("outputTokens", 0),
                      cache_read=cached, cache_write=counts.get("cacheWriteInputTokens", 0),
                      reasoning=counts.get("reasoningOutputTokens", 0), context_tokens=context_tokens,
                      context_window=context_window)


def _tool_input(item: dict[str, Any], call: Call) -> dict[str, Any]:
    """What the presenter may show of a call's input: the neutral fields."""
    out: dict[str, Any] = {}
    if call.command:
        out["command"] = call.command
        if isinstance(item.get("cwd"), str):
            out["cwd"] = item["cwd"]
    if call.paths:
        out["paths"] = list(call.paths)
    if call.mcp:
        out["server"], out["tool"] = call.mcp
        if isinstance(item.get("arguments"), dict):
            out["arguments"] = item["arguments"]
    if call.url:
        out["query" if call.kind == "web_search" else "url"] = call.url
    return out


def _tool_summary(item: dict[str, Any], call: Call) -> str | None:
    kind = item.get("type")
    if kind == "commandExecution":
        output = item.get("aggregatedOutput")
        if isinstance(output, str) and output.strip():
            return one_line(output.strip().splitlines()[-1])
        code = item.get("exitCode")
        return f"exit {code}" if isinstance(code, int) and code != 0 else None
    if kind == "mcpToolCall":
        error = item.get("error")
        if isinstance(error, dict) and error.get("message"):
            return one_line(str(error["message"]))
        content = (item.get("result") or {}).get("content") or ()
        text = "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict)).strip()
        return one_line(text) or None
    return None


def _structured(text: str | None) -> Any:
    """An answer under an output schema is JSON text; anything else isn't structured."""
    if not text or not text.lstrip().startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _failed_request(error: dict | None) -> tuple[str | None, int | None]:
    """codex's name for a failed request and its HTTP status, where it gives them."""
    info = (error or {}).get("codexErrorInfo")
    name = info if isinstance(info, str) else next(iter(info), None) if isinstance(info, dict) else None
    detail = info.get(name) if isinstance(info, dict) and isinstance(info.get(name), dict) else {}
    status = detail.get("httpStatusCode")
    return name, status if isinstance(status, int) else None


def _api_failure(error: dict | None, message: str, turn: str | None) -> list[Out]:
    """A turn that failed on the API's side (overloaded, a 5xx, a dropped
    stream): one retryable ``Error`` before the ``TurnFinished``, so the
    engine re-queues the input with backoff (ch 07 §5.1)."""
    name, status = _failed_request(error)
    code = RETRYABLE_ERRORS.get(name or "")
    if code is None:
        return []
    if status is not None and 400 <= status < 500 and status not in (408, 429):
        return []                       # the request itself was refused: trying again won't help
    return [Out(Error, {"code": code, "message": message, "retryable": True, "fatal": False, "turn_id": turn})]
