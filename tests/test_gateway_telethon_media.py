"""`TelethonGateway.download_media` streams into a `MediaSink` through a real
`Budget` with a scripted fake Telethon client (#64): retries start from a
fresh sink, size overruns are never retried, no network involved."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from telethon.errors import FileReferenceExpiredError

from paperboy.budget import Budget, PhaseStop, SkipAndRecord
from paperboy.config import load_settings
from paperboy.gateway import TelethonGateway
from paperboy.media_sink import MediaSink, MediaSizeExceeded
from paperboy.store.db import Store

IC = {"channel_id": 5, "access_hash": 1}
FULL = b"0123456789abcdef"


class _Step:
    """One scripted `download_media` attempt: write `chunks`, then raise
    `exc` (if given), else return `result`."""

    def __init__(self, chunks: list[bytes], exc: Exception | None = None, result: Any = "ok"):
        self.chunks, self.exc, self.result = chunks, exc, result


class _FakeClient:
    def __init__(self, steps: list[_Step], *, messages: list[object] | None = None) -> None:
        self.steps = steps
        self.messages = [object()] if messages is None else messages
        self.get_messages_calls = 0
        self.download_calls = 0

    async def __call__(self, _request: object) -> SimpleNamespace:
        self.get_messages_calls += 1
        return SimpleNamespace(messages=self.messages)

    async def download_media(self, _msg: object, file: Any = None) -> Any:
        step = self.steps[self.download_calls]
        self.download_calls += 1
        for chunk in step.chunks:
            file.write(chunk)
        if step.exc is not None:
            raise step.exc
        return step.result


def _gateway(tmp_path: Path, client: _FakeClient) -> TelethonGateway:
    store = Store.open(tmp_path / "p.sqlite")
    settings = load_settings("default", {"flood_sleep_threshold": 3600})
    budget = Budget(settings, store, sleeper=lambda s: None, min_interval=0)
    return TelethonGateway(cast(Any, client), budget)


@pytest.mark.asyncio
async def test_transient_error_retries_with_a_fresh_sink(tmp_path: Path) -> None:
    client = _FakeClient(
        [_Step([FULL[:8]], ConnectionError("reset")), _Step([FULL[:5], FULL[5:]])]
    )
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.download_calls == 2
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()
    assert sink.size == len(FULL)
    assert (tmp_path / "t.part").read_bytes() == FULL


@pytest.mark.asyncio
async def test_file_reference_expiry_refetches_and_resets(tmp_path: Path) -> None:
    client = _FakeClient(
        [_Step([b"abc"], FileReferenceExpiredError(None)), _Step([FULL])]
    )
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.get_messages_calls == 2
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()


@pytest.mark.asyncio
async def test_file_reference_expiry_twice_is_skip_and_record(tmp_path: Path) -> None:
    client = _FakeClient(
        [
            _Step([b"abc"], FileReferenceExpiredError(None)),
            _Step([b"abc"], FileReferenceExpiredError(None)),
        ]
    )
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part") as sink:
        with pytest.raises(SkipAndRecord, match="7"):
            await gw.download_media(IC, {"id": 7}, sink)
        assert sink.size <= 3


@pytest.mark.asyncio
async def test_size_exceeded_is_not_retried(tmp_path: Path) -> None:
    client = _FakeClient([_Step([b"x" * 6, b"y" * 5]), _Step([b"x"])])
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part", limit=10) as sink, pytest.raises(MediaSizeExceeded):
        await gw.download_media(IC, {"id": 7}, sink)
    assert client.download_calls == 1


@pytest.mark.asyncio
async def test_message_gone_returns_false(tmp_path: Path) -> None:
    client = _FakeClient([], messages=[])
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is False
    assert client.download_calls == 0


@pytest.mark.asyncio
async def test_non_downloadable_media_returns_false(tmp_path: Path) -> None:
    client = _FakeClient([_Step([], result=None)])
    gw = _gateway(tmp_path, client)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is False
    assert sink.size == 0


# --- #110: the progress watchdog ------------------------------------------------
#
# A fake monotonic clock and a sleep that advances it, so a 300 s stall takes
# no wall time. The sleep really yields (`asyncio.sleep(0)`) so the download
# task runs between watchdog ticks.

STALL = 300


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class _Hang:
    """A scripted attempt that writes `chunks` and then never returns, like an
    `upload.getFile` lost to a connection reset (#110). Records cancellation."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.cancelled = False


class _Trickle:
    """A scripted attempt that writes one chunk every `gap` fake seconds."""

    def __init__(self, chunks: list[bytes], gap: float, time: _FakeTime) -> None:
        self.chunks, self.gap, self.time = chunks, gap, time


class _Reconnectable:
    """Telethon's public `disconnect()` (returns an awaitable inside a running
    loop) and `connect()`, recorded in `events`. `connect_failures` makes the
    first N `connect()` calls raise `ConnectionError`."""

    def __init__(self, *, connect_failures: int = 0) -> None:
        self.events: list[str] = []
        self.connect_failures = connect_failures

    def disconnect(self) -> Awaitable[None]:
        self.events.append("disconnect")
        return asyncio.sleep(0)

    async def connect(self) -> None:
        if self.connect_failures:
            self.connect_failures -= 1
            self.events.append("connect-failed")
            raise ConnectionError("connect refused")
        self.events.append("connect")


class _WatchedClient(_FakeClient, _Reconnectable):
    def __init__(self, steps: list[Any], *, connect_failures: int = 0) -> None:
        _FakeClient.__init__(self, steps)
        _Reconnectable.__init__(self, connect_failures=connect_failures)

    async def download_media(self, _msg: object, file: Any = None) -> Any:
        self.events.append("download")
        step = self.steps[self.download_calls]
        if isinstance(step, _Hang):
            self.download_calls += 1
            for chunk in step.chunks:
                file.write(chunk)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                step.cancelled = True
                raise
        if isinstance(step, _Trickle):
            self.download_calls += 1
            for chunk in step.chunks:
                # Advance the shared fake clock by `gap` without yielding a
                # watchdog tick's worth at once: real progress interleaves.
                await step.time.sleep(step.gap)
                file.write(chunk)
            return "ok"
        return await super().download_media(_msg, file)


def _watched_gateway(tmp_path: Path, client: object, time: _FakeTime) -> TelethonGateway:
    store = Store.open(tmp_path / "p.sqlite")
    settings = load_settings(
        "default", {"flood_sleep_threshold": 3600, "media_stall_seconds": STALL}
    )
    budget = Budget(settings, store, sleeper=lambda s: None, min_interval=0)
    return TelethonGateway(
        cast(Any, client), budget, monotonic=time.monotonic, sleep=time.sleep
    )


def _no_other_tasks() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.asyncio
async def test_stalled_download_is_cancelled_and_retried_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    time = _FakeTime()
    hang = _Hang([b"partial-garbage"])
    client = _WatchedClient([hang, _Step([FULL[:5], FULL[5:]])])
    gw = _watched_gateway(tmp_path, client, time)
    with caplog.at_level(logging.WARNING), MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.download_calls == 2
    assert hang.cancelled
    assert time.now >= STALL
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()
    assert sink.size == len(FULL)
    assert (tmp_path / "t.part").read_bytes() == FULL
    stall_lines = [r.getMessage() for r in caplog.records if "stalled: no new" in r.getMessage()]
    assert len(stall_lines) == 1
    assert stall_lines[0].startswith("upload.getFile for msg 7 stalled")
    assert "15 bytes" in stall_lines[0]
    assert any("transient error on upload.getFile (DownloadStalled)" in r.getMessage()
               for r in caplog.records)
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_slow_but_steady_download_does_not_trip_the_watchdog(tmp_path: Path) -> None:
    time = _FakeTime()
    chunks = [FULL[i:i + 2] for i in range(0, len(FULL), 2)]  # 8 chunks
    gap = STALL * 0.5  # every gap is under the stall limit ...
    client = _WatchedClient([_Trickle(chunks, gap, time)])
    gw = _watched_gateway(tmp_path, client, time)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert time.now > 3 * STALL  # ... but the whole file takes far longer
    assert client.download_calls == 1
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_stall_on_every_attempt_ends_in_phase_stop(tmp_path: Path) -> None:
    time = _FakeTime()
    hangs = [_Hang([b"x"]) for _ in range(4)]  # 1 attempt + MAX_TRANSIENT_RETRIES
    client = _WatchedClient(list(hangs))
    gw = _watched_gateway(tmp_path, client, time)
    with (
        MediaSink(tmp_path / "t.part") as sink,
        pytest.raises(PhaseStop, match=r"msg 7 stalled") as ei,
    ):
        await gw.download_media(IC, {"id": 7}, sink)
    assert isinstance(ei.value.__cause__, TimeoutError)
    assert client.download_calls == 4
    assert all(h.cancelled for h in hangs)
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_outer_cancel_wins_over_the_watchdog_and_leaks_nothing(
    tmp_path: Path,
) -> None:
    time = _FakeTime()
    hang = _Hang([b"x"])
    client = _WatchedClient([hang, _Step([FULL])])
    gw = _watched_gateway(tmp_path, client, time)
    with MediaSink(tmp_path / "t.part") as sink:
        outer = asyncio.ensure_future(gw.download_media(IC, {"id": 7}, sink))
        for _ in range(5):  # let it reach the hang, well short of the stall
            await asyncio.sleep(0)
        assert client.download_calls == 1 and not outer.done()
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
    assert hang.cancelled
    assert client.download_calls == 1  # cancelled, not retried
    assert time.now < STALL
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_default_clock_and_sleep_catch_a_real_stall(tmp_path: Path) -> None:
    """The production defaults (`time.monotonic`, `asyncio.sleep`), un-faked:
    a 1 s stall limit (so a 1 s tick) on a hung attempt, in real time."""
    store = Store.open(tmp_path / "p.sqlite")
    settings = load_settings(
        "default", {"flood_sleep_threshold": 3600, "media_stall_seconds": 1}
    )
    budget = Budget(settings, store, sleeper=lambda s: None, min_interval=0)
    hang = _Hang([b"x"])
    client = _WatchedClient([hang, _Step([FULL])])
    gw = TelethonGateway(cast(Any, client), budget)
    with MediaSink(tmp_path / "t.part") as sink:
        ok = await asyncio.wait_for(gw.download_media(IC, {"id": 7}, sink), timeout=10)
    assert ok is True
    assert client.download_calls == 2 and hang.cancelled
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()
    assert _no_other_tasks()


class _PhotoClient(_Reconnectable):
    """`download_file` for avatars: hangs on the first call, then returns bytes,
    reporting progress through Telethon's `progress_callback`."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.cancelled = False

    async def download_file(
        self, _loc: object, file: Any = None, dc_id: Any = None,
        progress_callback: Any = None,
    ) -> bytes:
        del file, dc_id
        self.events.append("download")
        self.calls += 1
        progress_callback(4, 16)
        if self.calls == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        progress_callback(16, 16)
        return FULL


@pytest.mark.asyncio
async def test_stalled_avatar_download_is_retried(tmp_path: Path) -> None:
    time = _FakeTime()
    client = _PhotoClient()
    gw = _watched_gateway(tmp_path, client, time)
    photo = {"id": 9, "access_hash": 1, "file_reference": "", "sizes": []}
    assert await gw.download_user_photo(photo) == FULL
    assert client.calls == 2 and client.cancelled
    assert time.now >= STALL
    assert _no_other_tasks()
    assert client.events == ["download", "disconnect", "connect", "download"]


class _SteadyPhotoClient(_Reconnectable):
    """Avatar `download_file` whose progress callbacks keep arriving, each gap
    under the stall limit, for far longer than the limit in total."""

    def __init__(self, time: _FakeTime, parts: int, gap: float) -> None:
        super().__init__()
        self.time, self.parts, self.gap = time, parts, gap
        self.calls = 0

    async def download_file(
        self, _loc: object, file: Any = None, dc_id: Any = None,
        progress_callback: Any = None,
    ) -> bytes:
        del file, dc_id
        self.calls += 1
        for i in range(1, self.parts + 1):
            await self.time.sleep(self.gap)
            progress_callback(i * 2, self.parts * 2)
        return FULL


@pytest.mark.asyncio
async def test_steady_avatar_progress_does_not_trip_the_watchdog(tmp_path: Path) -> None:
    """Proves `received` (fed by `progress_callback`) really drives progress:
    without it, the counter would sit at 0 and the watchdog would fire."""
    time = _FakeTime()
    client = _SteadyPhotoClient(time, parts=8, gap=STALL * 0.5)
    gw = _watched_gateway(tmp_path, client, time)
    photo = {"id": 9, "access_hash": 1, "file_reference": "", "sizes": []}
    assert await gw.download_user_photo(photo) == FULL
    assert time.now > 3 * STALL
    assert client.calls == 1 and client.events == []
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_stall_reconnects_before_the_retry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """After a stall the next attempt first drops every connection (public
    `disconnect()`, which also forgets exported DC senders) and reconnects."""
    time = _FakeTime()
    client = _WatchedClient([_Hang([b"x"]), _Step([FULL])])
    gw = _watched_gateway(tmp_path, client, time)
    with caplog.at_level(logging.WARNING), MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.events == ["download", "disconnect", "connect", "download"]
    assert any(
        r.getMessage().startswith("upload.getFile for msg 7: reconnecting to Telegram")
        and r.levelno == logging.WARNING
        for r in caplog.records
    )
    assert _no_other_tasks()


@pytest.mark.asyncio
async def test_non_stall_transient_error_does_not_reconnect(tmp_path: Path) -> None:
    time = _FakeTime()
    client = _WatchedClient([_Step([b"abc"], ConnectionError("reset")), _Step([FULL])])
    gw = _watched_gateway(tmp_path, client, time)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.events == ["download", "download"]


@pytest.mark.asyncio
async def test_failed_reconnect_is_retried_then_the_download_runs(tmp_path: Path) -> None:
    """A `connect()` that raises is a transient error of that attempt: Budget
    retries, and the next attempt reconnects again before downloading."""
    time = _FakeTime()
    client = _WatchedClient([_Hang([b"x"]), _Step([FULL])], connect_failures=1)
    gw = _watched_gateway(tmp_path, client, time)
    with MediaSink(tmp_path / "t.part") as sink:
        assert await gw.download_media(IC, {"id": 7}, sink) is True
    assert client.events == [
        "download", "disconnect", "connect-failed", "disconnect", "connect", "download",
    ]
    assert sink.sha256 == hashlib.sha256(FULL).hexdigest()


@pytest.mark.asyncio
async def test_reconnect_is_carried_to_the_next_file_after_a_phase_stop(
    tmp_path: Path,
) -> None:
    """Four stalls end the phase; the connection is still suspect, so the next
    download (a later file or run segment) reconnects before it starts."""
    time = _FakeTime()
    client = _WatchedClient([_Hang([b"x"]) for _ in range(4)] + [_Step([FULL])])
    gw = _watched_gateway(tmp_path, client, time)
    with MediaSink(tmp_path / "a.part") as sink, pytest.raises(PhaseStop):
        await gw.download_media(IC, {"id": 7}, sink)
    client.events.clear()
    with MediaSink(tmp_path / "b.part") as sink:
        assert await gw.download_media(IC, {"id": 8}, sink) is True
    assert client.events == ["disconnect", "connect", "download"]
