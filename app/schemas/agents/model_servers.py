"""What the local model server routes take."""

from __future__ import annotations

from app.schemas.common import ForbidExtra


class Address(ForbidExtra):
    base_url: str
    key: str | None = None


class Try(Address):
    model: str


class Save(Address):
    models: list[str] | None = None
