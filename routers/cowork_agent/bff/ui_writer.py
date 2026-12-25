"""Proof that the person asked, through Space's own page.

Either the request comes from a page Space served (``page_guard.from_own_page``),
or it carries the UI writer key: xo-coworker's own server, where one still runs
in front of Space, makes the same check and adds the key.
"""

from __future__ import annotations

from typing import Optional

from fastapi import Header, HTTPException, Request

from routers.page_guard import from_own_page
from services.project_files import writer_key


ONLY_THE_PERSON = ("This is done in Space's own page, open as localhost or over https. Agents ask the person "
                   "instead.")


def check_ui_writer(request: Request, presented: Optional[str], message: str = ONLY_THE_PERSON) -> None:
    """Raise 403 ``ui_only`` with ``message`` unless Space's own page asked or ``presented`` is the key."""
    if not from_own_page(request) and not writer_key.matches(presented):
        raise HTTPException(status_code=403, detail={"code": "ui_only", "message": message})


def require_ui_writer(request: Request, x_xo_ui_writer: Optional[str] = Header(default=None)) -> None:
    check_ui_writer(request, x_xo_ui_writer)
