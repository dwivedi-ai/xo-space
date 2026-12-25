"""What the remote control routes take."""

from __future__ import annotations

from pydantic import BaseModel


class StartBody(BaseModel):
    name: str | None = None


class PairingStatusBody(BaseModel):
    """One of the codes a ``pair`` call returned (sent in the body, never the URL)."""
    pairing_code: str | None = None
    manual_pairing_code: str | None = None
