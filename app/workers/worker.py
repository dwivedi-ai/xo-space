"""What the table in ``registry.py`` knows about one background task."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Worker:
    #: Its name in the table and, when registered, for the Doctor.
    name: str
    #: Makes the coroutine. Imports what it runs only when called, so a feature
    #: that can't be imported costs that feature and not the server.
    run: Callable[[], Coroutine[Any, Any, Any]]
    #: What the log says when it can't start.
    failed: str
    #: What the log says once it runs.
    started: Optional[Callable[[], str]] = None
    #: Its own switch, and what the log says when that is off.
    enabled: Callable[[], bool] = lambda: True
    off: str = ""
    #: Whether the Doctor judges it (``services.background``).
    registered: bool = True
    #: Returning is normal for it, not a failure.
    finishes_by_design: bool = False
    on_exit: Optional[Callable[[asyncio.Task], None]] = None
