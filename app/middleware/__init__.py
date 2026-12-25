"""What every request passes, on its way in and out."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.middleware.browser_guard import add_browser_write_guard, add_forwarding_middleware
from app.middleware.page_guard import add_page_guard


def add_middleware(app: FastAPI, cors_origins: list[str]) -> None:
    """The last one added is the first a request passes."""
    # Inside the write guard: what else a web page may not ask.
    add_page_guard(app)
    # Every POST/PUT/PATCH/DELETE, on every route, is refused when a browser sent it
    # from another site; the CORS allow list names the other sites trusted to write.
    # Added before CORS so it runs inside it and a refusal still carries CORS headers.
    add_browser_write_guard(app, cors_origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # X-Forwarded-* is applied here rather than by uvicorn (see app/main.py),
    # after the TCP peer is recorded: the browser guard needs the real peer.
    add_forwarding_middleware(app)
