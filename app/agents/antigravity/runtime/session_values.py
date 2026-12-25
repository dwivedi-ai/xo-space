"""The waits, limits and sentences of a session on agy."""

from __future__ import annotations

#: How long agy has to print ``init`` (it signs in and loads its plugins first).
START_TIMEOUT_S = 120.0
#: After SIGTERM, how long the process group has before SIGKILL.
KILL_GRACE_S = 3.0
READER_DRAIN_S = 5.0
#: How often a live sub-agent's transcript is read.
FOLLOW_EVERY_S = 0.5
#: How long, after a process's first message, XO's comms relay has to check
#: in before the turn fails as retryable (agy starts plugin MCP servers then).
COMMS_START_TIMEOUT_S = 30.0
EVENT_QUEUE_SIZE = 1024
#: After a root result with nothing pending and nothing running, how long
#: agy's Stop hook may take before the input ends without it.
STOP_WAIT_S = 10.0
#: Hidden contexts waiting for agy's PreInvocation hook, at most.
CONTEXTS_KEPT = 64
#: How long a finished model step's text waits for the step's transcript
#: entry, which carries its thinking: the thinking must come first.
THINKING_WAIT_S = 1.0
THINKING_POLL_S = 0.05
STDERR_KEEP_LINES = 40

HOST_ERROR = "host error"
DEFAULT_DENY = "Denied by XO."
# agy: "allow" is no objection, so agy's own permission engine decides; "ask" would force a prompt
AGY_DECIDES = {"decision": "allow"}
PROTECTED = ("XO refuses this write: {pattern} is a protected path (XO's own state, git's, or an agent's project "
             "config, which runs code). Leave it alone, or ask the person.")
UNPLACED = "XO can't tell which file this write changes, so it is refused. Name the file's path."
PLAN_ONLY = "You are in plan mode: make no changes until the person approves your plan. Write the plan instead."
SUBAGENT_COMMS = ("Only the root agent talks through {server}. Report back to your parent agent in your final "
                  "message instead.")
DEFINE_REFUSED = ("XO can only see sub-agents of the type `self`. Start one with invoke_subagent and TypeName "
                  "self instead of defining a new type.")
PERMISSION_TOOL = ("XO checks each action when you take it, so there is nothing to ask for in advance: go ahead "
                   "with the action itself.")
ANSWERED = "XO asked the person. The person answered: {answer}"
NOT_ANSWERED = "XO asked the person, who gave no answer. Go on without it, or ask again later."
NOT_STARTED = "agy was stopped before it started this message"
PLAN_APPROVED = "The person approved your plan. Carry it out now."
DENY_NOTE = "XO denied {what}: {why}"
#: The kinds of action each neutral tool ref a spec may deny stands for.
DENIED_KINDS = {"edit": ("edit_file",), "create": ("create_file",), "delete": ("delete_file",),
                "shell": ("command",), "web_fetch": ("web_fetch",), "web_search": ("web_search",),
                "subagents": ("subagent",), "ask_user": ("ask",)}
DENIED_TOOLS = {"schedule": ("schedule",)}
WRITES = ("create_file", "edit_file", "delete_file")
_WITHDRAWN = object()

COORDINATOR_ADDENDUM = ("You can't change files: XO refuses edits and any command that writes. Read code yourself "
                        "with read_file, list_dir, grep_search and read-only commands (rg, sed -n, git log, git "
                        "show); for wide reading you may use sub-agents. Never guess.")
SERVERS_NOTE = ("XO's MCP servers appear to you under agy's names: {names}. The tools that end a turn are loaded "
                "for you: call them directly. Call the others with call_mcp_tool and that ServerName.")
TERMINAL_NOTE = ("End every turn with one of the calls your instructions above name for ending a turn (such as "
                 "{tools}, or a call that hands the work on) as your last call, and say nothing after it. Calling "
                 "one doesn't end the turn by itself until the work is done: a status or checklist update before "
                 "or during the work is not the end, so carry on with the work in the same turn.")
SUBAGENT_NOTE = ("Sub-agents you start get your tools, but only you talk through {servers}: XO refuses their "
                 "calls. Tell each sub-agent to report back to you in its final message.")
