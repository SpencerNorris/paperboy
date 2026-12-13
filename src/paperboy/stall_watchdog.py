"""A progress watchdog for one streaming download attempt (#110).

After a connection reset mid-file, Telethon can reconnect while the in-flight
`upload.getFile` never completes or raises, so an unguarded
`await client.download_media(...)` hangs forever. `Budget.call` only retries
what raises, so a hang never reaches it.

`run_with_stall_watchdog` runs the attempt as a child task and samples a byte
counter every tick. If the counter has not changed for `stall_seconds`, it
cancels the child, waits (bounded) for it to finish, and raises
`DownloadStalled`, a `TimeoutError`. That is a RETRY in `errors.classify`, so
`Budget.call` re-invokes its factory (which resets the sink) for a fresh
attempt, and exhausting the retries ends as the usual `PhaseStop`. The
gateway reconnects the client before the next download after a stall
(`TelethonGateway._run_watched`).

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

# How long to wait for a cancelled attempt to actually finish. A child that
# swallows or ignores cancellation (e.g. Telethon awaiting a dead connection
# in its own cleanup) must not turn the watchdog into the next hang.
REAP_TIMEOUT_SECONDS = 30.0


class DownloadStalled(TimeoutError):
    """A download attempt received no new bytes for the stall limit.

    A `TimeoutError`, so `errors.classify` maps it to RETRY and `Budget.call`
    retries it like any transient network error; a distinct class so the
    gateway can tell a watchdog stall from any other timeout.
    """


def _log_late_outcome[R](what: str, task: asyncio.Future[R]) -> None:
    """Done-callback for an abandoned attempt: record how it finally ended,
    so its exception is retrieved and logged rather than silently dropped."""
    if task.cancelled():
        log.warning("%s: abandoned attempt finished later (cancelled)", what)
    elif (exc := task.exception()) is not None:
        log.warning(
            "%s: abandoned attempt finished later with %s: %s", what, type(exc).__name__, exc
        )
    else:
        log.warning("%s: abandoned attempt finished later with a result (discarded)", what)


async def _cancel_and_reap[R](
    task: asyncio.Future[R], what: str, *, reap_timeout: float = REAP_TIMEOUT_SECONDS
) -> None:
    """Cancel `task` (if still running) and wait up to `reap_timeout` seconds
    for it to finish.

    Cancellation is best-effort: a child that does not cooperate (swallows the
    `CancelledError` or blocks in its own cleanup) is abandoned after
    `reap_timeout`, logged at ERROR, and given a done-callback that logs how it
    finally ends. Waiting is bounded so the caller's `TimeoutError` or
    cancellation always propagates.

    If *our* task is cancelled while we wait, we keep waiting (still bounded)
    for the already-cancelled child and then re-raise that cancellation, so an
    outer cancel wins. A child that ended with a real error while being
    discarded is logged, not silently dropped (its result is no longer wanted).
    """
    if task.done():
        return
    task.cancel()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + reap_timeout
    outer_cancel: asyncio.CancelledError | None = None
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            outer_cancel = exc
    if not task.done():
        log.error(
            "%s: cancelled attempt did not finish within %gs; abandoning it", what, reap_timeout
        )
        task.add_done_callback(lambda t: _log_late_outcome(what, t))
    elif not task.cancelled() and task.exception() is not None:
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
    reap_timeout: float = REAP_TIMEOUT_SECONDS,
) -> T:
    """Await `awaitable`, cancelling it if `progress()` stalls for `stall_seconds`.

    `progress` returns the bytes received so far in this attempt; any change
    counts as progress. `what` names the attempt in the log and the error
    (e.g. "upload.getFile for msg 7"); it must not carry credentials.

    Returns the download's result, or re-raises its own exception unchanged.
    Raises `DownloadStalled` (a `TimeoutError`) on a stall. An outer
    cancellation propagates as `CancelledError`. The child is cancelled and
    awaited before return; if it ignores cancellation for `reap_timeout`
    seconds it is abandoned with an ERROR log (best-effort, see
    `_cancel_and_reap`).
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
                await _cancel_and_reap(ticker, what, reap_timeout=reap_timeout)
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
                raise DownloadStalled(message)
    finally:
        await _cancel_and_reap(download, what, reap_timeout=reap_timeout)
