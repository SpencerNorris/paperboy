"""A progress watchdog for one streaming download attempt (#110).

After a connection reset mid-file, Telethon can reconnect while the in-flight
`upload.getFile` never completes or raises, so an unguarded
`await client.download_media(...)` hangs forever. `Budget.call` only retries
what raises, so a hang never reaches it.

`run_with_stall_watchdog` runs the attempt as a child task and samples a byte
counter every tick. If the counter has not changed for `stall_seconds`, it
cancels the child, waits for it to finish, and raises `TimeoutError`. That is
a RETRY in `errors.classify`, so `Budget.call` re-invokes its factory (which
resets the sink) for a fresh attempt, and exhausting the retries ends as the
usual `PhaseStop`.

It is progress-based, not a deadline: a large video at ~0.25 MB/s legitimately
takes hours, and only a *gap* in bytes counts.

`monotonic` and `sleep` are injectable so tests drive a fake clock with no
wall-clock waiting. `sleep` must really yield to the event loop (an awaitable),
or the child would never run between ticks.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger("paperboy.stall_watchdog")

# How often the byte counter is sampled. A stall is detected between
# `stall_seconds` and `stall_seconds + tick` after the last byte.
WATCHDOG_TICK_SECONDS = 10.0


async def _cancel_and_reap[R](task: asyncio.Future[R], what: str) -> None:
    """Cancel `task` (if still running) and wait until it has finished.

    Never leaves the child pending: if *our* task is cancelled while we wait,
    we keep waiting for the already-cancelled child and then re-raise the
    cancellation. A child that ended with a real error while being discarded is
    logged, not silently dropped (its result is no longer wanted).
    """
    if task.done():
        return
    task.cancel()
    outer_cancel: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            outer_cancel = exc
    if not task.cancelled() and task.exception() is not None:
        log.warning(
            "%s: discarded attempt ended with %s: %s",
            what, type(task.exception()).__name__, task.exception(),
        )
    if outer_cancel is not None:
        raise outer_cancel


async def run_with_stall_watchdog[T](
    awaitable: Awaitable[T],
    *,
    progress: Callable[[], int],
    stall_seconds: float,
    what: str,
    monotonic: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> T:
    """Await `awaitable`, cancelling it if `progress()` stalls for `stall_seconds`.

    `progress` returns the bytes received so far in this attempt; any change
    counts as progress. `what` names the attempt in the log and the error
    (e.g. "upload.getFile for msg 7"); it must not carry credentials.

    Returns the download's result, or re-raises its own exception unchanged.
    Raises `TimeoutError` on a stall. An outer cancellation propagates as
    `CancelledError`. In every case the child task has finished on return.
    """
    tick = min(WATCHDOG_TICK_SECONDS, stall_seconds)
    download: asyncio.Future[T] = asyncio.ensure_future(awaitable)
    try:
        seen = progress()
        last_change = monotonic()
        while True:
            ticker = asyncio.ensure_future(sleep(tick))
            try:
                await asyncio.wait({download, ticker}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await _cancel_and_reap(ticker, what)
            if download.done():
                return download.result()
            now_bytes, now = progress(), monotonic()
            if now_bytes != seen:
                seen, last_change = now_bytes, now
                continue
            stalled_for = now - last_change
            if stalled_for >= stall_seconds:
                message = (
                    f"{what} stalled: no new bytes for {stalled_for:.0f}s "
                    f"({seen} bytes received)"
                )
                log.warning("%s; cancelling the attempt", message)
                raise TimeoutError(message)
    finally:
        await _cancel_and_reap(download, what)
