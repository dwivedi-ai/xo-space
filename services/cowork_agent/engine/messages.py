"""
Convert Space's shared form of message records into the xo-cowork
`MessageResponse` shape consumed by the frontend.

The shared form is a list of ``{"type": "message", "id", "timestamp",
"message": {...}}`` records. It began as the log format of one agent with its
own gateway; an agent that stores messages another way turns them into this
form first, and an agent whose log needs cleaning does that in its own folder.

Entry point: `convert_messages(session_id, records)`. Everything else here is
a helper that emits the text/reasoning/tool-call/tool-result `parts` array the
UI expects.
"""

from services.cowork_agent.helpers import iso_now, short_id, strip_workspace_preamble

_MCP_PREFIX = "mcp__"


def _display_tool_name(raw: str) -> str:
    """``mcp__<server>__<TOOL>`` -> ``<TOOL>``; anything else is returned as-is.

    MCP clients namespace every tool by the server it came from, so the CLI reports
    ``mcp__cowork__COMPOSIO_SEARCH_TOOLS``. That prefix is a routing detail of the
    client — the server itself advertises the bare name — and it only adds noise in
    the transcript, so it is stripped for display.

    Splits on the FIRST ``__`` after the prefix, matching how the MCP-server
    analytics view parses the same names (space_ui/js/views/sessions.js). A name
    that doesn't fit the pattern is passed through untouched rather than guessed at.
    """
    if not isinstance(raw, str) or not raw.startswith(_MCP_PREFIX):
        return raw
    rest = raw[len(_MCP_PREFIX):]
    server, sep, tool = rest.partition("__")
    if not sep or not tool:
        return raw
    return tool


def content_blocks(msg: dict) -> list[dict]:
    """Normalize a message's ``content`` into a list of typed block dicts.

    User messages may hold ``content`` as a plain string
    (e.g. ``"hi"``) but assistant messages as a list of typed blocks. Any code
    that iterates content blocks should go through this so the string form is
    coerced into a single text block and non-dict entries are dropped
    defensively — otherwise a string ``content`` is iterated
    character-by-character and ``str.get`` raises ``AttributeError`` (the 500 on
    GET /api/messages, and the same crash in a usage dashboard).

    Public because adapters reuse it (e.g. to add up usage), the same
    way they reuse ``convert_messages``.
    """
    content = msg.get("content", [])
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def convert_messages(session_id: str, records: list[dict]) -> list[dict]:
    """Convert message records in the shared form to xo-cowork MessageResponse format."""
    messages = []

    for record in records:
        if record.get("type") != "message":
            continue

        msg = record.get("message", {})
        role = msg.get("role", "")
        record_id = record.get("id", short_id())
        timestamp = record.get("timestamp", iso_now())

        if role == "toolResult":
            _attach_tool_result(messages, msg)
            continue

        if role == "user":
            parts = _convert_user_parts(record_id, session_id, timestamp, msg)
            messages.append({
                "id": record_id,
                "session_id": session_id,
                "time_created": timestamp,
                "data": {"role": "user"},
                "parts": parts,
            })

        elif role == "assistant":
            parts = _convert_assistant_parts(record_id, session_id, timestamp, msg)
            usage = msg.get("usage", {})
            cost = usage.get("cost", {})
            cost_total = cost.get("total") if isinstance(cost, dict) else cost

            messages.append({
                "id": record_id,
                "session_id": session_id,
                "time_created": timestamp,
                "data": {
                    "role": "assistant",
                    "model_id": msg.get("model"),
                    "provider_id": msg.get("provider"),
                    "cost": cost_total,
                    "tokens": {
                        "input": usage.get("input", 0),
                        "output": usage.get("output", 0),
                        "reasoning": 0,
                        "cache_read": usage.get("cacheRead", 0),
                        "cache_write": usage.get("cacheWrite", 0),
                    } if usage else None,
                    "finish": _map_stop_reason(msg.get("stopReason")),
                    "error": None,
                },
                "parts": parts,
            })

    return messages


def _convert_user_parts(msg_id, session_id, timestamp, msg):
    parts = []
    for block in content_blocks(msg):
        if block.get("type") == "text":
            # Strip the workspace-context preamble appended by the frontend
            # in project-scoped chats; the model reads it from the JSONL but
            # the UI shouldn't render it as part of the user bubble.
            text = strip_workspace_preamble(block.get("text", ""))
            if not text:
                continue
            parts.append({
                "id": f"{msg_id}_p{len(parts)}",
                "message_id": msg_id,
                "session_id": session_id,
                "time_created": timestamp,
                "data": {"type": "text", "text": text},
            })
    return parts


def _convert_assistant_parts(msg_id, session_id, timestamp, msg):
    parts = []
    for block in content_blocks(msg):
        btype = block.get("type")

        if btype == "text":
            text = block.get("text", "")
            if text.startswith("[["):
                closing = text.find("]]")
                if closing != -1:
                    text = text[closing + 2:].strip()
            parts.append({
                "id": f"{msg_id}_p{len(parts)}",
                "message_id": msg_id,
                "session_id": session_id,
                "time_created": timestamp,
                "data": {"type": "text", "text": text},
            })

        elif btype == "thinking":
            thinking_text = block.get("thinking", "")
            if thinking_text:
                parts.append({
                    "id": f"{msg_id}_p{len(parts)}",
                    "message_id": msg_id,
                    "session_id": session_id,
                    "time_created": timestamp,
                    "data": {"type": "reasoning", "text": thinking_text},
                })

        elif btype == "toolCall":
            parts.append({
                "id": f"{msg_id}_p{len(parts)}",
                "message_id": msg_id,
                "session_id": session_id,
                "time_created": timestamp,
                "data": {
                    "type": "tool",
                    "tool": _display_tool_name(block.get("name", "unknown")),
                    "call_id": block.get("id", ""),
                    "state": {
                        "status": "completed",
                        "input": block.get("arguments", {}),
                        "output": None,
                        "metadata": None,
                        "title": _display_tool_name(block.get("name", "tool")),
                        "time_start": timestamp,
                        "time_end": timestamp,
                        "time_compacted": None,
                    },
                },
            })

    return parts


def _attach_tool_result(messages, tool_result_msg):
    tool_call_id = tool_result_msg.get("toolCallId", "")
    output_text = ""
    for block in content_blocks(tool_result_msg):
        if block.get("type") == "text":
            output_text += block.get("text", "")

    for msg in reversed(messages):
        if msg["data"].get("role") != "assistant":
            continue
        for part in msg["parts"]:
            if (
                part["data"].get("type") == "tool"
                and part["data"].get("call_id") == tool_call_id
            ):
                part["data"]["state"]["output"] = output_text
                if tool_result_msg.get("isError"):
                    part["data"]["state"]["status"] = "error"
                return


def _map_stop_reason(reason):
    mapping = {
        "stop": "stop",
        "end_turn": "stop",
        "toolUse": "tool_use",
        "tool_use": "tool_use",
        "length": "length",
        "max_tokens": "length",
        "error": "error",
    }
    return mapping.get(reason or "", None)
