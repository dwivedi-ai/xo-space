"""The tools agents speak, route and read with (design ch 12 §3–§5, §5.9;
the PoC's ``comms.py`` and ``workspace.py``).

Scope comes from the caller's session, never from an argument (ch 12 §6): a
coordinator acts on its own chat and that chat's threads; a thread on its
own thread (and reads its root message). Messages an agent cites are copied
by the server from the store with their true authors: any message of the
caller's own scope, the owner's, an agent's or XO's, and a cited owner message
brings the message it answered (``_cited``). What acts in the owner's name
(stopping a turn the owner started, moving a thread while its runtime can
work, a goal, a project) needs one of the owner's own messages among them
(``_owner_cited``). Every hop between agents is recorded with its wake in
the same transaction (ch 11 §16.2); its wake id is ``deleg:<hop id>``. A
task is made with its thread (``create_task``), traced to the founder's own
message it is anchored on, or else to the coordinator that asked (record
design v2 §1). ``to_coordinator`` and ``to_workspace`` are ``ask``'s hand-offs
(``owner.ask``).
"""

from __future__ import annotations

# Also reached through this module.
from services.cowork_agent.storm.comms.handoffs import (  # noqa: F401
    forward_to_project, no_such_project, PASSED_ON, to_coordinator, to_workspace,
)
from services.cowork_agent.storm.comms.hops import _handoff, HANDOFF_PRIORITY  # noqa: F401
from services.cowork_agent.storm.comms.reading import (  # noqa: F401
    fetch_messages, fetch_project_card, fetch_thread, FETCH_THREAD, FETCH_TIMELINE, fetch_timeline, list_projects,
    list_thread_sessions, OPEN_THREADS_LISTED, round_view, SEARCH_EXCERPT, search_messages, SEARCH_RESULTS,
    THREADS_LISTED,
)
from services.cowork_agent.storm.comms.replies import (  # noqa: F401
    no_reply_needed, post_message, react, reply, update_status,
)
from services.cowork_agent.storm.comms.scope import _cited, _owner_cited, _thread, answered, founders_own  # noqa: F401
from services.cowork_agent.storm.comms.threads import (  # noqa: F401
    ACCEPTED, change_thread_setup, continue_thread, CONTROL_EVENT, create_task, message_thread, rename_thread,
    set_thread_label, set_thread_resolved, stop_thread, STOPPED_BY, THREAD_DELIVERY,
)
