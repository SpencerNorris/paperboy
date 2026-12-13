"""Telegram "internal issues" errors are transient, not run-fatal (#112).

Live failure (2026-12-13 overnight `fetch-from-list`): six `TIMEOUT` (-503)
replies to one `upload.getFile` exhausted Telethon's own retries. Telethon then
raised a bare `ValueError("Request was unsuccessful 6 time(s)")`, which
`errors.classify` re-raised as unrecognized, killing a 1,310-row run after 65
files.
"""

import pytest

from paperboy.budget import Budget, PhaseStop
from paperboy.config import load_settings
from paperboy.errors import Disposition, classify
from paperboy.secrets import MemorySecrets
from paperboy.store.db import Store


def _server_side_errors():
    from telethon.errors import (
        InterdcCallErrorError,
        InterdcCallRichErrorError,
        RpcCallFailError,
        RpcMcgetFailError,
        ServerError,
        TimedOutError,
    )
    from telethon.errors import (
        TimeoutError as TelethonTimeoutError,
    )

    return [
        # The class the live log named ("TimeoutError: Timeout while fetching
        # data"): telethon.errors.TimeoutError, a TimedOutError subclass.
        TelethonTimeoutError(None),
        TimedOutError(None, "Timeout while fetching data"),
        ServerError(None, "INTERNAL"),
        RpcCallFailError(None),
        RpcMcgetFailError(None),
        InterdcCallErrorError(None, capture=2),
        InterdcCallRichErrorError(None, capture=2),
    ]


def test_every_error_telethon_retries_as_internal_issues_classifies_as_retry():
    # Exactly the classes Telethon's `_call` retries with "Telegram is having
    # internal issues"; whatever it re-raises at the end must be retryable here.
    for exc in _server_side_errors():
        assert classify(exc) == Disposition.RETRY, type(exc).__name__


def test_bare_value_error_is_still_not_swallowed():
    # The fix is to surface the real error (raise_last_call_error), not to
    # treat every ValueError as transient.
    with pytest.raises(ValueError):
        classify(ValueError("Request was unsuccessful 6 time(s)"))


@pytest.mark.asyncio
async def test_budget_retries_a_telegram_timeout_and_then_succeeds(tmp_path):
    from telethon.errors import TimedOutError

    s = load_settings("default", {})
    slept: list[float] = []
    with Store.open(tmp_path / "p.sqlite") as st:
        b = Budget(s, st, sleeper=slept.append)
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimedOutError(None, "Timeout while fetching data")
            return "ok"

        assert await b.call("upload.getFile", flaky) == "ok"
        assert calls["n"] == 2
        assert slept, "a transient retry backs off before the next attempt"
        assert st.conn.execute("select * from flood_log").fetchall() == []


@pytest.mark.asyncio
async def test_budget_stops_the_phase_not_the_process_when_timeouts_persist(tmp_path):
    from telethon.errors import TimedOutError

    s = load_settings("default", {})
    with Store.open(tmp_path / "p.sqlite") as st:
        b = Budget(s, st, sleeper=lambda _x: None)

        async def always_down():
            raise TimedOutError(None, "Timeout while fetching data")

        with pytest.raises(PhaseStop):
            await b.call("upload.getFile", always_down)


def test_build_client_asks_telethon_to_raise_the_last_error(monkeypatch):
    import telethon

    from paperboy.app import build_client

    seen: dict = {}

    class RecordingClient:
        def __init__(self, session, api_id, api_hash, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(telethon, "TelegramClient", RecordingClient)
    s = load_settings("default", {"api_id": 12345, "proxy": None})
    build_client(s, MemorySecrets({"api_hash": "0" * 32}), "default")
    assert seen["raise_last_call_error"] is True
    assert seen["flood_sleep_threshold"] == 0
