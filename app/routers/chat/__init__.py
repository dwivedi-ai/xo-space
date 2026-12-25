"""Storm's routes, all under ``/api/chat/`` (design ch 17): thin handlers over
``app.services``, one file per route group. Literal segments
are registered before parameter routes.

Mounted from ``app/routers/mount.py`` as ``storm_routers``. The
comms endpoint (``comms.py``) sits beside today's ``/mcp/*`` proxies, not
under ``/api/chat/`` (ch 17 §2.9). The person's agents (``personas.py``,
``/api/personas``) are the Space's, not a chat's: mounted on their own as
``personas_router``.
"""

from app.routers.chat.attachments import router as attachments_router
from app.routers.chat.chats import router as chats_router
from app.routers.chat.tools import router as comms_router
from app.routers.chat.control import router as intent_router
from app.routers.chat.artifacts import router as made_router
from app.routers.chat.personas import router as personas_router
from app.routers.chat.approvals import router as review_router
from app.routers.chat.message_routing import router as router_router
from app.routers.chat.rules import router as rules_router
from app.routers.chat.subagents import router as runs_router
from app.routers.chat.runtimes import router as runtimes_router
from app.routers.chat.sessions import router as sessions_router
from app.routers.chat.shape import router as shape_router
from app.routers.chat.status import router as status_router
from app.routers.chat.stream import router as stream_router
from app.routers.chat.worktrees import router as worktrees_router

storm_routers = [status_router, runtimes_router, sessions_router, stream_router, review_router, rules_router,
                 worktrees_router, chats_router, made_router, shape_router, attachments_router, router_router,
                 comms_router, runs_router, intent_router]
