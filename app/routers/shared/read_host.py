"""The Host checks on the routes that answer with a project's files or with
stored key values.

``app.middleware.browser_guard`` decides (``read_host_allowed``, ``key_read_allowed``);
these are the FastAPI dependencies the routes declare, so a route function
stays a plain function its tests can call directly.
"""

from __future__ import annotations

from fastapi import HTTPException, Request

from app.middleware.browser_guard import key_read_allowed, read_host_allowed


def require_read_host(request: Request) -> None:
    if not read_host_allowed(request):
        raise HTTPException(status_code=403, detail={
            "code": "host_not_allowed",
            "message": "Project files are only served to this machine's own addresses, this workspace's Coder "
                       "app URL, or an origin in ALLOWED_ORIGINS. Open Space through one of those, or add your "
                       "hostname's origin to ALLOWED_ORIGINS.",
        })


def require_key_host_or_coder(request: Request) -> None:
    """For every route that answers with key values. XO's own server reads them through Coder's proxy, under the
    hosted name without the agent's part. ``read_host_allowed`` reads that name from ``VSCODE_PROXY_URI``;
    ``behind_coder`` also answers under any other name without a port in a Coder workspace. ``refuse_pages`` stays
    beside this on each route, so a web page is still refused."""
    if not key_read_allowed(request, behind_coder=True):
        raise HTTPException(status_code=403, detail={
            "code": "host_not_allowed",
            "message": "Space doesn't give out key values under this address. Open Space as localhost, by its IP "
                       "address or over https, or add this address to ALLOWED_ORIGINS.",
        })
