"""Background delivery of admin alerts, so nothing in the update loop waits on them.

One ordered queue per destination chat. A flood wait holds up only the queue of the chat
it was given for.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from telegram.error import BadRequest, NetworkError, RetryAfter

logger = logging.getLogger(__name__)

# Messages waiting for one chat. A full queue drops the oldest informational one first,
# then the oldest of any kind. People who wait are stored and reminded, so nothing here
# has to be kept without limit.
MAX_QUEUED_PER_CHAT = 100
# Tries of one send to one destination, then the next destination is used.
MAX_SEND_TRIES = 4
# Wait before the second try after a network error; doubled for each further try.
TRANSIENT_RETRY_FIRST_SECONDS = 2
# A flood wait up to this long is waited out in full. A longer one is not retried there.
MAX_FLOOD_WAIT_SECONDS = 300
# Successful deliveries remembered, for tests.
DELIVERED_KEPT = 100
# How long shutting down waits for what is still queued.
SHUTDOWN_DRAIN_SECONDS = 10

_sleep = asyncio.sleep


@dataclass(frozen=True)
class Destination:
    """One place an alert can go: the chat, and the call that puts it there."""

    chat_id: int
    send: Callable[[], Awaitable[object]]


@dataclass(eq=False)
class _Job:
    # The fallback chain; the next place is asked for only when the one before failed.
    route: AsyncIterator[Destination]
    droppable: bool
    on_done: Callable[[int | None], Awaitable[None]] | None
    result: asyncio.Future
    next: Destination | None = None


def retry_seconds(retry_after: int | float | timedelta) -> float:
    if isinstance(retry_after, timedelta):
        return retry_after.total_seconds()
    return float(retry_after)


class OutboundSender:
    """Sends each alert to the first destination of its route that takes it."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Forget everything queued (tests)."""
        for worker in getattr(self, "_workers", {}).values():
            if not worker.get_loop().is_closed():
                worker.cancel()
        self._queues: dict[int, deque[_Job]] = {}
        self._workers: dict[int, asyncio.Task] = {}
        self._open: set[_Job] = set()
        self._dropped_from: dict[int, int] = {}
        self._follow_ups: set[asyncio.Task] = set()
        self.delivered: deque[int] = deque(maxlen=DELIVERED_KEPT)
        self.dropped = 0

    def submit(
        self,
        chat_id: int,
        route: AsyncIterator[Destination],
        *,
        droppable: bool,
        on_done: Callable[[int | None], Awaitable[None]] | None = None,
    ) -> asyncio.Future:
        """Queue an alert behind those for `chat_id` and return at once.

        The future gets the chat that received it, or None.
        """
        job = _Job(route, droppable, on_done, asyncio.get_running_loop().create_future())
        self._open.add(job)
        self._enqueue(chat_id, job)
        return job.result

    async def drain(self) -> None:
        """Wait until nothing is queued or being sent."""
        while self._open:
            await asyncio.wait([job.result for job in self._open])

    async def close(self, timeout: float = SHUTDOWN_DRAIN_SECONDS) -> None:
        """Send what can be sent within `timeout`, then give up on the rest."""
        try:
            async with asyncio.timeout(timeout):
                await self.drain()
        except TimeoutError:
            logger.warning("%d admin alerts were not sent before shutdown", len(self._open))
            abandoned = list(self._open)
            workers = list(self._workers.values())
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            for job in abandoned:
                if not job.result.done():
                    job.result.set_result(None)
            self.reset()

    def _enqueue(self, chat_id: int, job: _Job) -> None:
        queue = self._queues.setdefault(chat_id, deque())
        if len(queue) >= MAX_QUEUED_PER_CHAT:
            victim = next((queued for queued in (*queue, job) if queued.droppable), queue[0])
            if victim is job:
                self._drop(chat_id, job)
                return
            queue.remove(victim)
            self._drop(chat_id, victim)
        queue.append(job)
        if chat_id not in self._workers:
            self._workers[chat_id] = asyncio.create_task(self._work(chat_id))

    def _drop(self, chat_id: int, job: _Job) -> None:
        self.dropped += 1
        self._dropped_from[chat_id] = self._dropped_from.get(chat_id, 0) + 1
        logger.warning(
            "The queue for chat %s is full: dropped a message (%d dropped so far)",
            chat_id,
            self._dropped_from[chat_id],
        )
        if job.on_done:
            # Whoever queued it must learn that it was not sent.
            task = asyncio.create_task(self._finish(job, None))
            self._follow_ups.add(task)
            task.add_done_callback(self._follow_ups.discard)
        else:
            self._open.discard(job)
            job.result.set_result(None)

    async def _work(self, chat_id: int) -> None:
        queue = self._queues[chat_id]
        while queue:
            await self._advance(chat_id, queue.popleft())
        self._dropped_from.pop(chat_id, None)
        del self._queues[chat_id]
        del self._workers[chat_id]

    async def _advance(self, chat_id: int, job: _Job) -> None:
        """Try this chat's turn of the route; move the alert on if the next place is another."""
        sent_to = None
        try:
            while True:
                if job.next is None:
                    job.next = await anext(job.route, None)
                if job.next is None:
                    break
                if job.next.chat_id != chat_id:
                    self._enqueue(job.next.chat_id, job)
                    return
                if await self._send(job.next):
                    sent_to = chat_id
                    break
                job.next = None
        except Exception:  # noqa: BLE001 — one bad alert must not stop its chat's queue
            logger.exception("An admin alert failed")
        await self._finish(job, sent_to)

    async def _send(self, destination: Destination) -> bool:
        delay = TRANSIENT_RETRY_FIRST_SECONDS
        for attempt in range(1, MAX_SEND_TRIES + 1):
            try:
                await destination.send()
                return True
            except RetryAfter as exc:
                wait = retry_seconds(exc.retry_after)
                if attempt == MAX_SEND_TRIES or wait > MAX_FLOOD_WAIT_SECONDS:
                    logger.warning("Still flood limited in %s: %s", destination.chat_id, exc)
                    break
                await _sleep(wait)
            except Exception as exc:  # noqa: BLE001 — the next destination is tried
                # TimedOut is a NetworkError; so is BadRequest, which will not get better.
                transient = isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)
                if not transient or attempt == MAX_SEND_TRIES:
                    logger.warning("Failed to send an alert to %s: %s", destination.chat_id, exc)
                    break
                await _sleep(delay)
                delay *= 2
        return False

    async def _finish(self, job: _Job, sent_to: int | None) -> None:
        if sent_to is not None:
            self.delivered.append(sent_to)
        try:
            if job.on_done:
                await job.on_done(sent_to)
        except Exception:  # noqa: BLE001
            logger.exception("Could not follow up on an admin alert")
        finally:
            self._open.discard(job)
            if not job.result.done():
                job.result.set_result(sent_to)


sender = OutboundSender()
