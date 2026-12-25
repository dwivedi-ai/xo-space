"""The waits, limits and sentences of a session on Codex."""

from __future__ import annotations

#: How long codex has to answer ``initialize`` and ``thread/start`` (the
#: latter starts its MCP servers).
START_TIMEOUT_S = 120.0
REQUEST_TIMEOUT_S = 30.0
#: After SIGTERM, how long the process group has before SIGKILL.
KILL_GRACE_S = 3.0
#: After the process is gone, how long the reader may take to deliver what it
#: already read before the end is reported without it.
READER_DRAIN_S = 5.0
EVENT_QUEUE_SIZE = 1024
STDERR_KEEP_LINES = 40

HOST_ERROR = "host error"
DEFAULT_DENY = "Denied by XO."
WITHDRAWN = "codex withdrew the request"
STOPPED_NOTE = ("The person stopped sub-agent {title} ({run}). Don't wait for it, and don't start it again "
                "unless they ask.")
DENY_NOTE = "XO denied {what}: {why}"
PLAN_APPROVED = "The person approved your plan. Carry it out now."
#: The kinds of action each neutral tool ref a spec may deny stands for.
DENIED_KINDS = {"edit": ("edit_file",), "create": ("create_file",), "delete": ("delete_file",),
                "shell": ("command",)}
#: Server requests a client of codex may receive that XO doesn't serve.
REFUSED_REQUESTS = frozenset({"account/chatgptAuthTokens/refresh", "attestation/generate"})
_WITHDRAWN = object()
