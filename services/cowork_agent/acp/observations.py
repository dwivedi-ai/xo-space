from services.cowork_agent.engine.sessions_io import find_session_file

from .history import read_page


class Observations:
    def __init__(self, history):
        self.history = history

    def resolve_native_file(self, meta, session_id):
        native = meta.get("nativeSessionId") or session_id
        return next((path for key, _, path in self.history.files() if key == native and path.is_file()), None)

    def owns_session(self, session_id):
        return self.resolve_native_file({}, session_id) is not None

    def _items(self, session_id, path):
        if path.stat().st_size > 256 * 1024 * 1024:
            raise ValueError("Transcript exceeds maximum scan size")
        after = None
        while True:
            page = read_page(session_id, path, self.history.decode, after=after, limit=256)
            yield from page.items
            after = page.next
            if after is None:
                return

    def get_messages(self, session_id):
        path = find_session_file(session_id)
        if path is None:
            return []
        messages = []
        calls = {}
        previous = None
        for item in self._items(session_id, path):
            role = "user" if item.type == "input" else "assistant"
            if item.type == "tool_result" and item.call_id in calls:
                state = calls.pop(item.call_id)
                state.update(status="error" if item.status == "error" else "completed", output=item.text or "",
                             time_end=item.ts)
                previous = item.type
                continue
            if not messages or role != messages[-1]["data"]["role"]:
                messages.append(dict(id=item.id, session_id=session_id, time_created=item.ts,
                                     data={"role": role}, parts=[]))
            message = messages[-1]
            if previous == item.type and item.type in ("input", "text", "thinking"):
                message["parts"][-1]["data"]["text"] += item.text or ""
                continue
            if item.type == "tool_call":
                state = dict(status="running", title=item.title, time_start=item.ts, time_end=None,
                             input={"target": item.target} if item.target else {}, output=None)
                calls[item.call_id] = state
                data = dict(type="tool", tool=item.tool, call_id=item.call_id, state=state)
            else:
                data = dict(type="reasoning" if item.type == "thinking" else "text", text=item.text or "")
            message["parts"].append(dict(id=item.id + "_part", message_id=message["id"], session_id=session_id,
                                         time_created=item.ts, data=data))
            previous = item.type
        return messages
