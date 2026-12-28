"""What the runtimes' sessions share about the CLI process each one drives:
ending its reader, and handing its events to the session's one consumer."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, AsyncIterator

from app.agents.shared.contract import Event, ProcessHandle


async def cancel_and_wait(task: asyncio.Task, timeout: float) -> None:
    """Cancel a task a session owns and wait at most ``timeout`` for it to
    end. Never swallows the caller's own cancellation (unlike a suppressed
    ``await task``): ``asyncio.wait`` leaves the task's outcome in the task."""
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=timeout)


async def run_with_input(handle: Any, prompt: str) -> tuple[int, list[bytes]]:
    """Give a one-shot run its prompt on stdin: its exit code and output lines."""
    await handle.write(prompt.encode("utf-8"))
    await handle.close_stdin()
    lines = [line async for line in handle.lines()]
    return await handle.wait(), lines


class ReaderEnd:
    """A session whose one reader task reports its process's end."""

    _reader: asyncio.Task | None
    _finished: asyncio.Event

    async def _await_end(self, handle: ProcessHandle, timeout: float) -> None:
        """Let the reader report the end of a terminated process. A reader
        held up by a consumer that stopped taking events is cancelled, and
        the end is reported here instead (into the final events, which never
        wait for the consumer)."""
        reader = self._reader
        if reader is None or self._finished.is_set():
            return
        done, _ = await asyncio.wait({reader}, timeout=timeout)
        if done:
            return
        await cancel_and_wait(reader, timeout)
        if not self._finished.is_set():
            await self._ended(await handle.wait(), None)


class QueuedEvents:
    """A session whose events go to its one consumer: those from before it was
    open, the queue, then the final ones."""

    id: str
    _consumer: bool
    _bootstrap: deque[Event]
    _queue: asyncio.Queue[Event]
    _tail: list[Event]
    _finished: asyncio.Event

    async def events(self) -> AsyncIterator[Event]:
        if self._consumer:
            raise RuntimeError(f"session {self.id}: events() already has a consumer")
        self._consumer = True
        while self._bootstrap:
            yield self._bootstrap.popleft()
        while True:
            if self._finished.is_set() and self._queue.empty():
                for ev in self._tail:
                    yield ev
                return
            get = asyncio.ensure_future(self._queue.get())
            done = asyncio.ensure_future(self._finished.wait())
            try:
                await asyncio.wait({get, done}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                done.cancel()
                if not get.done():
                    get.cancel()
            if get.done() and not get.cancelled():
                yield get.result()
