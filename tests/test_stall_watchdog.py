"""`run_with_stall_watchdog` (#110) against children that do not cooperate with
cancellation: the reap is bounded, and an outer cancel still wins."""

from __future__ import annotations

import asyncio
import logging

import pytest

from paperboy.stall_watchdog import DownloadStalled, run_with_stall_watchdog

STALL = 300
REAP = 0.2  # real seconds: the reap bound uses the event loop's own clock


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class _Stubborn:
    """A child that hangs, swallows the first cancellation, and then keeps
    running until `release` is set: the shape of a Telethon cleanup blocked on
    a dead connection."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.swallowed = False
        self.reaping = asyncio.Event()

    async def run(self) -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.swallowed = True
            self.reaping.set()
        await self.release.wait()
        return "late"


def _no_other_tasks() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.asyncio
async def test_child_that_ignores_cancellation_is_abandoned_after_the_bound(
    caplog: pytest.LogCaptureFixture,
) -> None:
    time = _FakeTime()
    child = _Stubborn()
    with caplog.at_level(logging.WARNING, logger="paperboy.stall_watchdog"):
        with pytest.raises(DownloadStalled, match="msg 7 stalled"):
            await asyncio.wait_for(
                run_with_stall_watchdog(
                    child.run(), progress=lambda: 0, stall_seconds=STALL,
                    what="upload.getFile for msg 7", monotonic=time.monotonic,
                    sleep=time.sleep, reap_timeout=REAP,
                ),
                timeout=5,
            )
        assert child.swallowed
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert [r.getMessage() for r in errors] == [
            "upload.getFile for msg 7: cancelled attempt did not finish within 0.2s; "
            "abandoning it"
        ]
        # The abandoned child is still alive; once it ends, its outcome is logged.
        child.release.set()
        for _ in range(3):
            await asyncio.sleep(0)
    assert any("abandoned attempt finished later" in r.getMessage() for r in caplog.records)
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_outer_cancel_during_the_reap_wins_and_the_child_is_reaped() -> None:
    time = _FakeTime()
    child = _Stubborn()
    outer = asyncio.ensure_future(
        run_with_stall_watchdog(
            child.run(), progress=lambda: 0, stall_seconds=STALL,
            what="upload.getFile for msg 7", monotonic=time.monotonic,
            sleep=time.sleep, reap_timeout=5,
        )
    )
    await asyncio.wait_for(child.reaping.wait(), timeout=5)  # stalled, now reaping
    outer.cancel()  # cancel the watchdog while it waits for the child
    for _ in range(3):
        await asyncio.sleep(0)
    assert not outer.done()  # still reaping: the child has not finished yet
    child.release.set()
    with pytest.raises(asyncio.CancelledError):  # not DownloadStalled
        await asyncio.wait_for(outer, timeout=5)
    assert _no_other_tasks()
