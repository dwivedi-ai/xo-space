"""The transaction a repository writes in, as it needs it: ``Writes`` of ``app/services/engine/ports.py`` is the one it gets."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Protocol

if TYPE_CHECKING:
    from app.db.connection import Tx


class Writes(Protocol):
    tx: Tx
    now: str

    def execute(self, sql: str, params: Mapping[str, Any] | tuple = ()): ...

    def append(self, type: str, data: Mapping[str, Any] | None = None, **ids: Any) -> int: ...
