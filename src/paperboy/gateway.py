"""The `Gateway` seam (ADR-0001): every Telegram-shaped operation a collector needs.

`Gateway` is a `typing.Protocol` so collectors depend on a shape, not on
Telethon. Every method returns plain dicts (`TLObject.to_dict()`), never
Telethon types — that's what makes `FakeGateway` (fixture replay, no
network) a drop-in test double for `TelethonGateway` (the real thing, every
call routed through `Budget.call`).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Protocol, cast

from paperboy.stall_watchdog import DownloadStalled, run_with_stall_watchdog

if TYPE_CHECKING:
    from telethon import TelegramClient
    from telethon.tl.types import (
        TypeChannelParticipantsFilter,
        TypeInputChannel,
        TypeInputPeer,
        TypeInputUser,
    )

    from paperboy.budget import Budget
    from paperboy.media_sink import MediaSink


log = logging.getLogger("paperboy.gateway")


class Gateway(Protocol):
    async def resolve(self, target_value: str) -> dict:
        """`contacts.resolveUsername` — returns `{"chats": [...], "users": [...]}`."""
        ...

    async def channel_access_receipt(self, target_raw: str) -> dict | None:
        """Replay-only: live gateways return None; Step A is computed from the
        store and recorded. `RawReplayGateway` serves the run's recorded
        `ChannelAccess` receipt for `target_raw` (#84, ADR-0001 amendment)."""
        ...

    async def get_full_channel(self, input_channel: dict) -> dict:
        """`channels.getFullChannel` — `{"full_chat": {...}, "chats": [...], "users": [...]}`.

        `input_channel` is either `{"channel_id", "access_hash"}` or the
        from-message form `{"channel_id", "from_msg": {"channel_id",
        "access_hash", "msg_id"}}` (every channel-taking method accepts both)."""
        ...

    def iter_history(
        self, input_channel: dict, *, offset_id: int, limit: int
    ) -> AsyncIterator[dict]:
        """One page of `messages.getHistory`, newest-first, as an async stream of message dicts."""
        ...

    async def get_messages(self, input_channel: dict, ids: list[int]) -> list[dict]:
        """`channels.getMessages` — missing ids come back as `messageEmpty` dicts."""
        ...

    async def get_channel_difference(self, input_channel: dict, pts: int, limit: int) -> dict:
        """`updates.getChannelDifference` — the `pts`-based incremental sync primitive."""
        ...

    async def get_self(self) -> dict:
        """The collecting account's own user dict, `about` merged in from `getFullUser`."""
        ...

    async def get_authorizations(self) -> dict:
        """`account.getAuthorizations` — `{"authorizations": [...]}`, used by `doctor` for
        session age (the entry with `current: True`)."""
        ...

    async def get_password_state(self) -> dict:
        """`account.getPassword` — includes `has_password` (2FA presence), used by `doctor`."""
        ...

    async def get_privacy(self, key: str) -> dict:
        """`account.getPrivacy` for one key (`phone`/`lastseen`/`photo`) — `{"rules": [...]}`."""
        ...

    async def download_media(
        self, input_channel: dict, message: dict, sink: MediaSink
    ) -> bool:
        """Stream one message's media (`upload.getFile`, via Telethon's own
        `download_media` helper) into `sink` — `False` if the media is gone/
        unavailable server-side. `message` need only carry enough to
        re-resolve the live message (its `id`); read-only, never mutates
        anything on Telegram's side. May raise `SkipAndRecord` or
        `MediaSizeExceeded` (the sink's declared-size limit). Every attempt
        begins with `sink.reset()`, so a retried download never appends to a
        partial one (#64)."""
        ...

    async def get_channel_recommendations(self, input_channel: dict) -> dict:
        """`channels.getChannelRecommendations` — a `Chats`/`ChatsSlice` dict
        (the latter's `count` is the true total, even though at most ~10 `chats` come
        back). May raise `SkipAndRecord` (e.g. `CHAT_NOT_MODIFIED`, `PREMIUM_ACCOUNT_REQUIRED`)."""
        ...

    async def check_chat_invite(self, hash_: str) -> dict:
        """`messages.checkChatInvite` — never joins. Returns a `ChatInvite` dict
        (unjoined preview: title/photo/participants_count, no chat id) or a
        `ChatInviteAlready`/`ChatInvitePeek` dict (a real `Chat`, if already known)."""
        ...

    async def join_channel(self, input_channel: dict) -> dict:
        """`channels.joinChannel` — the one WRITE paperboy makes, and only under
        an explicit `--join` (issue #20). Returns the `Updates` dict on success.
        May raise `SkipAndRecord` (a documented refusal like `INVITE_REQUEST_SENT`
        for an approval-gated group, `CHANNELS_TOO_MUCH`, `CHANNEL_PRIVATE`) or
        `HardStop` on `PEER_FLOOD`. NEVER call this outside the `--join` path."""
        ...

    async def get_sponsored_messages(self, input_channel: dict) -> dict:
        """`messages.getSponsoredMessages` — a `SponsoredMessages` or
        `SponsoredMessagesEmpty` dict. May raise `SkipAndRecord` (e.g.
        `CHAT_ADMIN_REQUIRED`, `PREMIUM_ACCOUNT_REQUIRED` on some accounts)."""
        ...

    async def get_participants(
        self, input_channel: dict, filter: dict, offset: int, limit: int, hash_: int = 0
    ) -> dict:
        """`channels.getParticipants` — a `channels.ChannelParticipants` dict
        (`count` is the TRUE total even when paging is server-capped, spec
        §6.3) or `channels.ChannelParticipantsNotModified`. `filter` is a
        `channelParticipants*` dict (`FILTER_RECENT`/`FILTER_ADMINS`/
        `FILTER_BOTS`, or a `channelParticipantsMentions` dict). Page size
        is Telegram's 200. May raise `SkipAndRecord` (`CHAT_ADMIN_REQUIRED`,
        `CHANNEL_PRIVATE` — a walled roster)."""
        ...

    async def get_participant(self, input_channel: dict, participant: dict) -> dict | None:
        """`channels.getParticipant` — the per-user membership oracle. Returns
        a `channels.ChannelParticipant` dict (`participant` + `users`), or
        `None` for a definitive `USER_NOT_PARTICIPANT` (a RESULT, not a
        failure — plan D4). `participant` is an input-user ref dict (see
        `_input_user`). May raise `SkipAndRecord` (`CHAT_ADMIN_REQUIRED` —
        e.g. an arbitrary user on a broadcast channel, spec §13)."""
        ...

    async def get_users(self, refs: list[dict]) -> list[dict]:
        """`users.getUsers` — batched triage; one `User`/`UserEmpty` dict per
        ref, in order. `refs` are input-user ref dicts; a single stale
        `from_msg` provenance fails the WHOLE vector (`MSG_ID_INVALID` →
        `SkipAndRecord`), which is why callers bisect (plan D13)."""
        ...

    async def get_full_user(self, ref: dict) -> dict:
        """`users.getFullUser` for an arbitrary input-user ref — a
        `users.UserFull` dict: parse BOTH `full_user` and the `users` vector
        (disjoint data, research Part 2 §1). May raise `SkipAndRecord`
        (`USER_ID_INVALID`, `CHANNEL_INVALID`, `MSG_ID_INVALID`)."""
        ...

    async def get_user_photos(self, ref: dict, *, offset: int, max_id: int, limit: int) -> dict:
        """`photos.getUserPhotos` (limit ≤ 100) — a `photos.Photos` /
        `photos.PhotosSlice` dict: the target's own dated avatar history,
        newest first; personal/fallback photos are never included."""
        ...

    async def download_user_photo(self, photo: dict) -> bytes | None:
        """Download one `Photo` from `get_user_photos` (largest size) as raw
        bytes via `upload.getFile`; `None` if gone. Raises `SkipAndRecord`
        when its `file_reference` has expired. Read-only. Still returns bytes:
        avatars are < ~1 MB, so streaming them is out of scope (#64)."""
        ...

    async def get_message_reactions_list(
        self, input_channel: dict, msg_id: int, *, offset: str | None, limit: int
    ) -> dict:
        """`messages.getMessageReactionsList` — `{count, reactions: [{peer_id,
        date, reaction}], users, chats, next_offset}`. GROUPS ONLY: a broadcast
        answers `BROADCAST_FORBIDDEN` (`SkipAndRecord`) and must never be
        asked (guardrail)."""
        ...


class FakeGateway:
    """Replays recorded fixture dicts — no network, no `Budget` involved.

    `fixtures` keys: `resolve`, `full_channel`, `self`, `history` (a flat
    list, newest-first), `get_messages` (a `{id: message_dict}` lookup;
    `get_messages_errors`: per-call list of `BaseException | None` to raise),
    `channel_difference`, `authorizations`, `password_state`, `privacy` (a
    `{key: rules_dict}` lookup keyed by `"phone"`/`"lastseen"`/`"photo"`;
    missing key → `SkipAndRecord`, was `KeyError`),
    `media` (a `{msg_id: bytes | Callable[[], Iterable[bytes]] | None |
    BaseException}` lookup for `download_media`: bytes are streamed into the
    sink in three slices, a callable supplies the chunks lazily so a large
    stream never sits in memory, `None`/missing → unavailable).
    `channel_recommendations`, `sponsored_messages`, `chat_invite` (a
    `{hash: dict}` lookup). Any of these three graph-collector fixture
    values may instead be a `BaseException` instance (e.g. a `SkipAndRecord`)
    to simulate `Budget.call`'s classification without going through it —
    `FakeGateway` never touches `Budget`.

    Person-layer fixture keys (spec §4–§8): `full_channel_by_id` (a
    `{channel_id: dict | BaseException}` lookup — lets a test answer the
    LINKED GROUP's `ChatFull` differently from the target's; missing key
    falls back to `full_channel`), `participants` (a `{channel_id:
    {filter_name: list[dict | BaseException] | BaseException}}` lookup —
    pages consumed in call order per `(channel_id, filter)`; past the end →
    an empty page), `participant` (a `{channel_id: {user_id: dict | None |
    BaseException}}` lookup — missing → `None`), `users` (a `{user_id: dict
    | BaseException}` lookup — missing → `UserEmpty`; any exception value
    fails the whole batch), `full_user` (a `{user_id: dict | BaseException}`
    lookup — missing → `SkipAndRecord`), `user_photos` (a `{user_id: dict |
    BaseException}` lookup — missing → empty `Photos`), `avatar` (a
    `{photo_id: bytes | None | BaseException}` lookup — missing → `None`),
    `reactions` (a `{channel_id: {msg_id: dict | list[dict] |
    BaseException}}` lookup — missing → empty list dict; a list is consumed
    per `offset` call order).
    """

    def __init__(self, fixtures: dict) -> None:
        self._fx = fixtures
        # Test introspection: every msg id `download_media` was actually
        # asked to fetch, in call order — lets a dedup test assert a
        # duplicate never reaches the gateway at all, not just that its
        # result was discarded.
        self.download_media_calls: list[int] = []
        # Every protocol method invoked, in call order. Lets a test assert that
        # a code path made NO RPC at all, or exactly one — an assertion that is
        # otherwise unfalsifiable, because a fake that records nothing looks
        # identical whether it was called or not.
        self.calls: list[str] = []
        # Every `input_channel` `iter_history` was pointed at. The only way to
        # catch a sweep silently aimed at the wrong channel or built with a
        # stale access hash.
        self.history_targets: list[dict] = []
        # Every `pts` value `get_channel_difference` was called with. A cursor
        # corrupted in the store (issue #22: `None` persisted by a TooLong
        # resync) only becomes observable at the call boundary — the real
        # gateway would crash on it inside Telethon, past every handler.
        self.channel_difference_pts: list[int | None] = []
        # Person-layer introspection (same rationale as `calls` above).
        self.participants_calls: list[tuple[int, str, int]] = []
        self.participant_calls: list[tuple[int, int]] = []
        self.users_calls: list[list[int]] = []
        self.full_user_calls: list[int] = []
        self.user_photos_calls: list[int] = []
        self.avatar_calls: list[int] = []
        self.reactions_calls: list[tuple[int, int, str | None]] = []
        # Every `input_channel` `get_full_channel` was called with, so a test
        # can tell the saved-key form from the from-message form (#84).
        self.full_channel_inputs: list[dict] = []
        self._receipts_served = 0

    async def resolve(self, target_value: str) -> dict:
        self.calls.append("resolve")
        del target_value
        value = self._fx["resolve"]
        if isinstance(value, BaseException):
            raise value
        return value

    @property
    def replay(self) -> bool:
        """A `channel_access` fixture (even `None`: a run with no receipt) makes
        this fake a replay, as `RawReplayGateway` is."""
        return "channel_access" in self._fx

    async def channel_access_receipt(self, target_raw: str) -> dict | None:
        # Not an RPC (so not in `calls`): the fixture (a receipt, or a list of
        # them served in order) lets a test prove a recorded receipt beats the
        # store, as replay does.
        del target_raw
        fx = self._fx.get("channel_access")
        if fx is None:
            return None
        receipts = fx if isinstance(fx, list) else [fx]
        index = self._receipts_served
        self._receipts_served += 1
        return receipts[index] if index < len(receipts) else None

    async def get_full_channel(self, input_channel: dict) -> dict:
        self.calls.append("get_full_channel")
        self.full_channel_inputs.append(dict(input_channel))
        # `full_channel_by_id` lets a test answer the LINKED GROUP's ChatFull
        # (participants preflight) differently from the target's.
        by_id: dict[int, object] = self._fx.get("full_channel_by_id", {})
        value = by_id.get(input_channel["channel_id"], self._fx.get("full_channel"))
        # `full_channel_sequence` answers the Nth call (0-based) of a run
        # differently — e.g. a rejected first route then an accepted second
        # (#84 route fallback); calls past its end use the fixtures above.
        sequence: list[object] = self._fx.get("full_channel_sequence", [])
        if len(self.full_channel_inputs) <= len(sequence):
            value = sequence[len(self.full_channel_inputs) - 1]
        if isinstance(value, BaseException):
            raise value
        if value is None:
            raise KeyError("full_channel")
        return cast(dict, value)

    async def get_self(self) -> dict:
        self.calls.append("get_self")
        return self._fx["self"]

    async def iter_history(
        self, input_channel: dict, *, offset_id: int, limit: int
    ) -> AsyncIterator[dict]:
        self.calls.append("iter_history")
        self.history_targets.append(dict(input_channel))
        del input_channel
        history = self._fx.get("history", [])
        # Mirrors real getHistory semantics: offset_id=0 means "from the
        # top"; otherwise only ids strictly below it (paging older).
        page = [m for m in history if offset_id == 0 or m["id"] < offset_id]
        for m in page[:limit]:
            yield m

    async def get_messages(self, input_channel: dict, ids: list[int]) -> list[dict]:
        self.calls.append("get_messages")
        del input_channel
        # `get_messages_errors` models a flood/skip on the Nth call (0-based),
        # like `get_channel_difference`'s exception pages; `None` = answer normally.
        errors: list[BaseException | None] = self._fx.get("get_messages_errors", [])
        n = self.calls.count("get_messages") - 1
        if n < len(errors) and errors[n] is not None:
            raise cast(BaseException, errors[n])
        table: dict[int, dict] = self._fx.get("get_messages", {})
        return [table.get(i, {"_": "MessageEmpty", "id": i}) for i in ids]

    async def get_channel_difference(self, input_channel: dict, pts: int, limit: int) -> dict:
        self.calls.append("get_channel_difference")
        idx = len(self.channel_difference_pts)
        self.channel_difference_pts.append(pts)
        del input_channel, limit
        fx = self._fx["channel_difference"]
        # A list models a multi-page catch-up (getChannelDifference is called
        # until the server sets `final`); the pages are consumed in order and
        # the last repeats if the collector over-reads. A bare dict is the
        # single-page case and is returned on every call, as before. A page that
        # is a BaseException is raised, modelling a flood (PhaseStop) mid-loop —
        # the same exception-fixture convention as download_media/check_chat_invite.
        page = fx[min(idx, len(fx) - 1)] if isinstance(fx, list) else fx
        if isinstance(page, BaseException):
            raise page
        return page

    async def get_authorizations(self) -> dict:
        self.calls.append("get_authorizations")
        return self._fx["authorizations"]

    async def get_password_state(self) -> dict:
        self.calls.append("get_password_state")
        return self._fx["password_state"]

    async def get_privacy(self, key: str) -> dict:
        self.calls.append("get_privacy")
        table = self._fx.get("privacy") or {}
        if key not in table:
            from paperboy.budget import SkipAndRecord

            raise SkipAndRecord(f"fake: no privacy fixture for {key!r}")
        return table[key]

    @staticmethod
    def _raise_if_exc(value: object) -> None:
        if isinstance(value, BaseException):
            raise value

    async def download_media(
        self, input_channel: dict, message: dict, sink: MediaSink
    ) -> bool:
        self.calls.append("download_media")
        del input_channel
        self.download_media_calls.append(message["id"])
        value = self._fx.get("media", {}).get(message["id"])
        if value is None:
            return False
        if isinstance(value, BaseException):
            raise value
        sink.reset()
        if callable(value):
            chunks = cast("Iterable[bytes]", value())
            for chunk in chunks:
                sink.write(chunk)
        else:
            step = max(1, len(value) // 3)
            for i in range(0, len(value), step):
                sink.write(value[i : i + step])
        return True

    async def get_channel_recommendations(self, input_channel: dict) -> dict:
        self.calls.append("get_channel_recommendations")
        del input_channel
        return self._fx_or_raise(
            "channel_recommendations", {"_": "messages.chats", "chats": []}
        )

    async def check_chat_invite(self, hash_: str) -> dict:
        self.calls.append("check_chat_invite")
        table: dict[str, dict] = self._fx.get("chat_invite", {})
        value = table.get(hash_)
        if value is None:
            return {"_": "chatInvite", "title": "", "participants_count": 0}
        if isinstance(value, BaseException):
            raise value
        return value

    async def join_channel(self, input_channel: dict) -> dict:
        self.calls.append("join_channel")
        del input_channel
        value = self._fx.get("join", {"_": "updates", "updates": []})
        if isinstance(value, BaseException):
            raise value
        return value

    async def get_sponsored_messages(self, input_channel: dict) -> dict:
        self.calls.append("get_sponsored_messages")
        del input_channel
        return self._fx_or_raise(
            "sponsored_messages", {"_": "messages.sponsoredMessagesEmpty"}
        )

    def _fx_or_raise(self, key: str, default: dict | None = None) -> dict:
        # Missing fixture => a benign, correctly-shaped empty (a channel may
        # genuinely have no recommendations/sponsored messages), unless the test
        # configured a BaseException to simulate Budget.call's classification.
        if key not in self._fx:
            return {} if default is None else default
        value = self._fx[key]
        if isinstance(value, BaseException):
            raise value
        return value

    async def get_participants(
        self, input_channel: dict, filter: dict, offset: int, limit: int, hash_: int = 0
    ) -> dict:
        self.calls.append("get_participants")
        del limit, hash_
        cid = input_channel["channel_id"]
        name = filter.get("_", "")
        prior = sum(1 for c in self.participants_calls if c[0] == cid and c[1] == name)
        self.participants_calls.append((cid, name, offset))
        pages = self._fx.get("participants", {}).get(cid, {}).get(name)
        self._raise_if_exc(pages)
        empty = {
            "_": "ChannelParticipants", "count": 0, "participants": [], "chats": [], "users": [],
        }
        if not pages:
            return empty
        if prior >= len(pages):
            # Past the recorded pages: an empty page ends the collector's loop
            # (never repeat the last page — that would spin forever). The
            # last recorded page may itself be a BaseException (e.g. the
            # walled-roster fixture shape `[page1, SkipAndRecord(...)]`) —
            # that's not a dict, so it carries no `count` to echo.
            last = pages[-1]
            last_count = last.get("count", 0) if isinstance(last, dict) else 0
            return {**empty, "count": last_count}
        page = pages[prior]
        self._raise_if_exc(page)
        return page

    async def get_participant(self, input_channel: dict, participant: dict) -> dict | None:
        self.calls.append("get_participant")
        cid, uid = input_channel["channel_id"], participant["user_id"]
        self.participant_calls.append((cid, uid))
        value = self._fx.get("participant", {}).get(cid, {}).get(uid)
        self._raise_if_exc(value)
        return value

    async def get_users(self, refs: list[dict]) -> list[dict]:
        self.calls.append("get_users")
        ids = [r["user_id"] for r in refs]
        self.users_calls.append(ids)
        table = self._fx.get("users", {})
        for uid in ids:
            self._raise_if_exc(table.get(uid))  # one bad ref fails the vector
        return [table.get(uid, {"_": "UserEmpty", "id": uid}) for uid in ids]

    async def get_full_user(self, ref: dict) -> dict:
        self.calls.append("get_full_user")
        self.full_user_calls.append(ref["user_id"])
        value = self._fx.get("full_user", {}).get(ref["user_id"])
        self._raise_if_exc(value)
        if value is None:
            from paperboy.budget import SkipAndRecord

            raise SkipAndRecord(f"fake: no full_user fixture for {ref['user_id']}")
        return value

    async def get_user_photos(self, ref: dict, *, offset: int, max_id: int, limit: int) -> dict:
        self.calls.append("get_user_photos")
        del offset, max_id, limit
        self.user_photos_calls.append(ref["user_id"])
        value = self._fx.get("user_photos", {}).get(ref["user_id"])
        self._raise_if_exc(value)
        return value if value is not None else {"_": "Photos", "photos": [], "users": []}

    async def download_user_photo(self, photo: dict) -> bytes | None:
        self.calls.append("download_user_photo")
        self.avatar_calls.append(photo["id"])
        value = self._fx.get("avatar", {}).get(photo["id"])
        self._raise_if_exc(value)
        return value

    async def get_message_reactions_list(
        self, input_channel: dict, msg_id: int, *, offset: str | None, limit: int
    ) -> dict:
        self.calls.append("get_message_reactions_list")
        del limit
        cid = input_channel["channel_id"]
        prior = sum(1 for c in self.reactions_calls if c[0] == cid and c[1] == msg_id)
        self.reactions_calls.append((cid, msg_id, offset))
        value = self._fx.get("reactions", {}).get(cid, {}).get(msg_id)
        self._raise_if_exc(value)
        empty = {
            "_": "MessageReactionsList", "count": 0, "reactions": [], "chats": [], "users": [],
            "next_offset": None,
        }
        if value is None:
            return empty
        if isinstance(value, list):
            page = value[prior] if prior < len(value) else empty
            self._raise_if_exc(page)
            return page
        return value


def _input_channel(input_channel: dict) -> TypeInputChannel:
    """`{"channel_id", "access_hash"}` → `InputChannel`; the from-message form
    (`from_msg`: a chat whose own key is known + a message in it that showed
    the channel) → `InputChannelFromMessage`. Mirrors `_input_user` (#84)."""
    from telethon.tl.types import InputChannel as _InputChannel
    from telethon.tl.types import InputChannelFromMessage

    from_msg = input_channel.get("from_msg")
    if from_msg is not None:
        return InputChannelFromMessage(
            peer=_input_peer_channel(from_msg),
            msg_id=from_msg["msg_id"],
            channel_id=input_channel["channel_id"],
        )
    return _InputChannel(
        channel_id=input_channel["channel_id"], access_hash=input_channel["access_hash"]
    )


def _input_peer_channel(input_channel: dict) -> TypeInputPeer:
    from telethon.tl.types import InputPeerChannel as _InputPeerChannel
    from telethon.tl.types import InputPeerChannelFromMessage

    from_msg = input_channel.get("from_msg")
    if from_msg is not None:
        return InputPeerChannelFromMessage(
            peer=_input_peer_channel(from_msg),
            msg_id=from_msg["msg_id"],
            channel_id=input_channel["channel_id"],
        )
    return _InputPeerChannel(
        channel_id=input_channel["channel_id"], access_hash=input_channel["access_hash"]
    )


# The discriminator a REPLAY gateway answers `get_users` with for an id the
# original run never got an answer for (reproject D4.1's analogue for users):
# a placeholder the collector counts as `skipped` and never records as an
# observation. Defined here, on the seam, so `RawReplayGateway.get_users`
# (Task 10) and `ProfilesCollector` agree on one name.
REPLAY_UNKNOWN_USER_KIND = "ReplayUnknownUser"

FILTER_RECENT = {"_": "channelParticipantsRecent"}
FILTER_ADMINS = {"_": "channelParticipantsAdmins"}
FILTER_BOTS = {"_": "channelParticipantsBots"}


def _input_user(ref: dict) -> TypeInputUser:
    """Spec §5's `_input_user` builder (gateway side). Case 1: a real
    `access_hash` → `InputUser`. Case 2: `from_msg` provenance →
    `InputUserFromMessage` (the server re-derives the hash from the message
    the user was seen in). Case 3 never reaches here — `store.peers
    .input_user_ref` returns `None` for it and callers skip."""
    from telethon.tl.types import InputUser, InputUserFromMessage

    from_msg = ref.get("from_msg")
    if from_msg is not None:
        return InputUserFromMessage(
            peer=_input_peer_channel(from_msg), msg_id=from_msg["msg_id"], user_id=ref["user_id"]
        )
    return InputUser(user_id=ref["user_id"], access_hash=ref["access_hash"])


def _input_peer_user(ref: dict) -> TypeInputPeer:
    from telethon.tl.types import InputPeerUser, InputPeerUserFromMessage

    from_msg = ref.get("from_msg")
    if from_msg is not None:
        return InputPeerUserFromMessage(
            peer=_input_peer_channel(from_msg), msg_id=from_msg["msg_id"], user_id=ref["user_id"]
        )
    return InputPeerUser(user_id=ref["user_id"], access_hash=ref["access_hash"])


def _participants_filter(filter: dict) -> TypeChannelParticipantsFilter:
    from telethon.tl.types import (
        ChannelParticipantsAdmins,
        ChannelParticipantsBots,
        ChannelParticipantsMentions,
        ChannelParticipantsRecent,
    )

    kind = (filter.get("_") or "").lower()
    if kind == "channelparticipantsrecent":
        return ChannelParticipantsRecent()
    if kind == "channelparticipantsadmins":
        return ChannelParticipantsAdmins()
    if kind == "channelparticipantsbots":
        return ChannelParticipantsBots()
    if kind == "channelparticipantsmentions":
        return ChannelParticipantsMentions(q=filter.get("q"), top_msg_id=filter.get("top_msg_id"))
    raise ValueError(f"unsupported participants filter: {filter.get('_')!r}")


def _largest_photo_size(sizes: list[dict]) -> str:
    """The `thumb_size` type letter of the largest real size (`photoSize` /
    `photoSizeProgressive` carry `w`/`h`; stripped/cached thumbs do not).
    Telegram's largest avatar size is conventionally `x`, the fallback."""
    best: tuple[int, str] | None = None
    for size in sizes:
        w, h, type_ = size.get("w"), size.get("h"), size.get("type")
        if (
            isinstance(w, int) and isinstance(h, int) and isinstance(type_, str)
            and (best is None or w * h > best[0])
        ):
            best = (w * h, type_)
    return best[1] if best else "x"


def _file_reference(photo: dict) -> bytes:
    """`file_reference` arrives as `bytes` live (`to_dict()`) and as base64
    text from a stored/replayed record (`store.db.dumps`)."""
    ref = photo.get("file_reference") or b""
    return ref if isinstance(ref, bytes) else base64.b64decode(ref)


class TelethonGateway:
    """The real `Gateway`: builds raw `telethon.tl.functions.*` requests, every
    one routed through `Budget.call` — no collector or gateway consumer talks
    to Telethon directly (ADR-0003).

    Telethon ships no return-type stubs for `TelegramClient.__call__` (it's
    dynamically typed on the request instance), so each response is `cast`
    to the TL response shape that request actually returns — a typing aid
    only; every cast target is a real `TLObject` verified against the
    installed layer (ADR-0001), never a runtime behavior change.

    `monotonic` and `sleep` drive the media-download stall watchdog (#110,
    `stall_watchdog.py`). They are separate from `Budget`'s clock and sleeper
    on purpose: Budget's clock is wall time (it can jump), and its sleeper may
    be a plain sync callable in tests, which would never yield to the
    download task between watchdog ticks.
    """

    def __init__(
        self,
        client: TelegramClient,
        budget: Budget,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.budget = budget
        self._monotonic = monotonic
        self._sleep = sleep
        # Set when a download attempt stalls (#110): the next download attempt
        # reconnects first, so it never reuses the wedged connection.
        self._reconnect_before_download = False

    def _watched(
        self, start: Callable[[], Awaitable[object]], progress: Callable[[], int], what: str
    ) -> Awaitable[object]:
        """One download attempt under the stall watchdog (#110), for a
        `Budget.call` factory to return. `start` builds the Telethon download
        coroutine; it is called only after any pending reconnect."""
        return self._run_watched(start, progress, what)

    async def _run_watched(
        self, start: Callable[[], Awaitable[object]], progress: Callable[[], int], what: str
    ) -> object:
        """Reconnect first if the previous download stalled, then run `start()`
        under the watchdog: no new bytes for `settings.media_stall_seconds`
        cancels it and raises `DownloadStalled`, which `Budget.call` retries as a
        transient error."""
        if self._reconnect_before_download:
            await self._reconnect(what)
        try:
            return await run_with_stall_watchdog(
                start(),
                progress=progress,
                stall_seconds=self.budget.settings.media_stall_seconds,
                what=what,
                monotonic=self._monotonic,
                sleep=self._sleep,
            )
        except DownloadStalled:
            self._reconnect_before_download = True
            raise

    async def _reconnect(self, what: str) -> None:
        """Drop every connection and connect again, through Telethon's public
        `disconnect()` / `connect()`.

        Why: cancelling a Telethon download does not return its borrowed
        exported-DC sender (Telethon 1.44 never runs the download iterator's
        `close()` on cancel), so that sender's borrow count never reaches zero
        and it is never cleaned up or reconnected. A retry on a foreign-DC file
        would reuse the same, possibly wedged, connection. `disconnect()`
        disconnects the main sender and ALL borrowed senders and forgets them;
        `connect()` re-opens the main connection with the same auth key (one
        session at a time, never two), and the next foreign-DC download exports
        a fresh sender. The session is a `StringSession` (`app.build_client`),
        whose `close()` is a no-op, so the client is reusable afterwards.

        If `connect()` raises (an `OSError`/`ConnectionError`), the flag stays
        set and the exception propagates out of this attempt, so `Budget.call`
        retries it as transient and the next attempt reconnects again.
        """
        log.warning(
            "%s: reconnecting to Telegram before the next download attempt "
            "(drops the stalled connection and every exported DC sender)", what,
        )
        # Inside a running loop `disconnect()` returns an awaitable (a shielded
        # task); it returns None only when it ran the loop itself.
        pending = self.client.disconnect()
        if pending is not None:
            await pending
        await self.client.connect()
        self._reconnect_before_download = False
        log.info("%s: reconnected", what)

    async def resolve(self, target_value: str) -> dict:
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.tl.types.contacts import ResolvedPeer

        result = cast(
            ResolvedPeer,
            await self.budget.call(
                "contacts.resolveUsername",
                lambda: self.client(ResolveUsernameRequest(username=target_value)),
            ),
        )
        return result.to_dict()

    async def channel_access_receipt(self, target_raw: str) -> dict | None:
        # Live: Step A is computed from the store by the collector and recorded.
        del target_raw
        return None

    async def get_full_channel(self, input_channel: dict) -> dict:
        from telethon.errors import ChannelInvalidError
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.types.messages import ChatFull

        from paperboy.budget import SkipAndRecord

        channel = _input_channel(input_channel)
        try:
            result = cast(
                ChatFull,
                await self.budget.call(
                    "channels.getFullChannel",
                    lambda: self.client(GetFullChannelRequest(channel=channel)),
                ),
            )
        except ChannelInvalidError as exc:
            # A stale saved key or from-message reference (message deleted, hash
            # rotated) answers CHANNEL_INVALID: an access refusal the channel
            # collector answers by trying its next route (#84, spec §2.2) — scoped
            # here, not in `classify`, for the reason errors.py gives.
            raise SkipAndRecord(str(exc)) from exc
        return result.to_dict()

    async def iter_history(
        self, input_channel: dict, *, offset_id: int, limit: int
    ) -> AsyncIterator[dict]:
        from telethon.tl.functions.messages import GetHistoryRequest
        from telethon.tl.types.messages import Messages

        peer = _input_peer_channel(input_channel)
        result = cast(
            Messages,
            await self.budget.call(
                "messages.getHistory",
                lambda: self.client(
                    GetHistoryRequest(
                        peer=peer,
                        offset_id=offset_id,
                        offset_date=None,
                        add_offset=0,
                        limit=limit,
                        max_id=0,
                        min_id=0,
                        hash=0,
                    )
                ),
            ),
        )
        for m in result.messages:
            yield m.to_dict()

    async def get_messages(self, input_channel: dict, ids: list[int]) -> list[dict]:
        from telethon.tl.functions.channels import GetMessagesRequest
        from telethon.tl.types import InputMessageID, TypeInputMessage
        from telethon.tl.types.messages import Messages

        channel = _input_channel(input_channel)
        message_ids: list[TypeInputMessage] = [InputMessageID(id=i) for i in ids]
        result = cast(
            Messages,
            await self.budget.call(
                "channels.getMessages",
                lambda: self.client(GetMessagesRequest(channel=channel, id=message_ids)),
            ),
        )
        return [m.to_dict() for m in result.messages]

    async def get_channel_difference(self, input_channel: dict, pts: int, limit: int) -> dict:
        from telethon.tl.functions.updates import GetChannelDifferenceRequest
        from telethon.tl.tlobject import TLObject
        from telethon.tl.types import ChannelMessagesFilterEmpty

        channel = _input_channel(input_channel)
        result = cast(
            TLObject,
            await self.budget.call(
                "updates.getChannelDifference",
                lambda: self.client(
                    GetChannelDifferenceRequest(
                        channel=channel,
                        filter=ChannelMessagesFilterEmpty(),
                        pts=pts,
                        limit=limit,
                        force=False,
                    )
                ),
            ),
        )
        return result.to_dict()

    async def get_self(self) -> dict:
        from telethon.tl.functions.users import GetFullUserRequest
        from telethon.tl.types import InputUserSelf
        from telethon.tl.types.users import UserFull

        result = cast(
            UserFull,
            await self.budget.call(
                "users.getFullUser",
                lambda: self.client(GetFullUserRequest(id=InputUserSelf())),
            ),
        )
        # UserFull wraps the actual User under `.users[0]`; expose the user,
        # not the full-profile wrapper, matching `resolve`/history peers —
        # but merge in `about` (bio), which only `full_user` carries and
        # `doctor`'s minimal-profile check needs.
        user_dict = result.users[0].to_dict()
        user_dict["about"] = getattr(result.full_user, "about", None)
        return user_dict

    async def get_authorizations(self) -> dict:
        from telethon.tl.functions.account import GetAuthorizationsRequest
        from telethon.tl.types.account import Authorizations

        result = cast(
            Authorizations,
            await self.budget.call(
                "account.getAuthorizations", lambda: self.client(GetAuthorizationsRequest())
            ),
        )
        return result.to_dict()

    async def get_password_state(self) -> dict:
        from telethon.tl.functions.account import GetPasswordRequest
        from telethon.tl.types.account import Password

        result = cast(
            Password,
            await self.budget.call(
                "account.getPassword", lambda: self.client(GetPasswordRequest())
            ),
        )
        return result.to_dict()

    async def get_privacy(self, key: str) -> dict:
        from telethon.tl.functions.account import GetPrivacyRequest
        from telethon.tl.types import (
            InputPrivacyKeyPhoneNumber,
            InputPrivacyKeyProfilePhoto,
            InputPrivacyKeyStatusTimestamp,
        )
        from telethon.tl.types.account import PrivacyRules

        input_keys = {
            "phone": InputPrivacyKeyPhoneNumber,
            "lastseen": InputPrivacyKeyStatusTimestamp,
            "photo": InputPrivacyKeyProfilePhoto,
        }
        if key not in input_keys:
            raise ValueError(f"unknown privacy key: {key!r}")
        input_key = input_keys[key]()
        result = cast(
            PrivacyRules,
            await self.budget.call(
                f"account.getPrivacy:{key}",
                lambda: self.client(GetPrivacyRequest(key=input_key)),
            ),
        )
        return result.to_dict()

    async def download_media(
        self, input_channel: dict, message: dict, sink: MediaSink
    ) -> bool:
        """Re-fetch the live message (`channels.getMessages`) and stream its
        media into `sink` (`file=sink`: Telethon writes each chunk to any
        object with `write`, so memory stays at one chunk however large the
        file). A fresh fetch carries a fresh `file_reference`; if the download
        still races an expiry (`FileReferenceExpiredError` isn't in
        `errors.classify`'s tables, so `Budget.call` re-raises it verbatim
        rather than converting it), re-fetch once more and retry exactly
        once. A second consecutive expiry is converted to `SkipAndRecord`
        here — skip this one file, spec §8's "no exception is swallowed"
        honored by recording *why*, not by crashing the run.

        Every attempt starts with `sink.reset()`: `Budget.call` re-invokes the
        factory after a RETRY-class error (budget.py), and the file-reference
        retry re-enters it too, so a retried download must never append to a
        partial one or hash garbage. `MediaSizeExceeded` (raised by the sink)
        is not an `OSError`, so `Budget` re-raises it without retrying.
        """
        from telethon.errors import FileReferenceExpiredError
        from telethon.tl.functions.channels import GetMessagesRequest
        from telethon.tl.types import InputMessageID, Message
        from telethon.tl.types.messages import Messages

        from paperboy.budget import SkipAndRecord

        channel = _input_channel(input_channel)
        msg_id = message["id"]

        async def _fetch_message() -> Message | None:
            result = cast(
                Messages,
                await self.budget.call(
                    "channels.getMessages",
                    lambda: self.client(
                        GetMessagesRequest(channel=channel, id=[InputMessageID(id=msg_id)])
                    ),
                ),
            )
            # `channels.getMessages` returning a non-`Message` (e.g.
            # `MessageEmpty`, for an id that's since been deleted) is
            # possible but not media-bearing; the `cast` here matches every
            # other Telethon-response cast in this module (ADR-0001) — a
            # typing aid verified against the installed layer, not a
            # runtime behavior change.
            return cast(Message, result.messages[0]) if result.messages else None

        async def _download(tl_message: Message) -> bool:
            def _attempt() -> Awaitable[object]:
                sink.reset()  # every Budget attempt starts clean (budget.py)
                # `hints.FileLike` has no protocol case for a duck-typed
                # writer, so the `Any` cast is a stub gap, not a real type
                # mismatch. Telethon returns `None` when there is nothing to
                # download (non-Photo/Document, empty size). The watchdog
                # (#110) turns a download that stops delivering bytes into a
                # retryable `TimeoutError`; the sink's byte count is progress.
                return self._watched(
                    lambda: self.client.download_media(tl_message, file=cast(Any, sink)),
                    lambda: sink.size,
                    f"upload.getFile for msg {msg_id}",
                )

            return await self.budget.call("upload.getFile", _attempt) is not None

        tl_message = await _fetch_message()
        if tl_message is None:
            return False
        try:
            return await _download(tl_message)
        except FileReferenceExpiredError:
            tl_message = await _fetch_message()
            if tl_message is None:
                return False
            try:
                return await _download(tl_message)
            except FileReferenceExpiredError as exc:
                raise SkipAndRecord(
                    f"media download skipped: file_reference expired twice for msg {msg_id}"
                ) from exc

    async def get_channel_recommendations(self, input_channel: dict) -> dict:
        from telethon.tl.functions.channels import GetChannelRecommendationsRequest
        from telethon.tl.tlobject import TLObject

        channel = _input_channel(input_channel)
        result = cast(
            TLObject,
            await self.budget.call(
                "channels.getChannelRecommendations",
                lambda: self.client(GetChannelRecommendationsRequest(channel=channel)),
            ),
        )
        return result.to_dict()

    async def check_chat_invite(self, hash_: str) -> dict:
        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.tl.tlobject import TLObject

        result = cast(
            TLObject,
            await self.budget.call(
                "messages.checkChatInvite",
                lambda: self.client(CheckChatInviteRequest(hash=hash_)),
            ),
        )
        return result.to_dict()

    async def get_sponsored_messages(self, input_channel: dict) -> dict:
        from telethon.tl.functions.messages import GetSponsoredMessagesRequest
        from telethon.tl.tlobject import TLObject

        peer = _input_peer_channel(input_channel)
        result = cast(
            TLObject,
            await self.budget.call(
                "messages.getSponsoredMessages",
                lambda: self.client(GetSponsoredMessagesRequest(peer=peer)),
            ),
        )
        return result.to_dict()

    async def join_channel(self, input_channel: dict) -> dict:
        # The single WRITE path (issue #20). Routed through Budget.call like
        # every other RPC, so PEER_FLOOD becomes a HardStop and the pacing/cap
        # apply; the caller only reaches here under an explicit --join.
        from telethon.tl.functions.channels import JoinChannelRequest
        from telethon.tl.tlobject import TLObject

        channel = _input_channel(input_channel)
        result = cast(
            TLObject,
            await self.budget.call(
                "channels.joinChannel",
                lambda: self.client(JoinChannelRequest(channel=channel)),
            ),
        )
        return result.to_dict()

    async def get_participants(
        self, input_channel: dict, filter: dict, offset: int, limit: int, hash_: int = 0
    ) -> dict:
        from telethon.tl.functions.channels import GetParticipantsRequest
        from telethon.tl.tlobject import TLObject

        channel = _input_channel(input_channel)
        tl_filter = _participants_filter(filter)
        result = cast(
            TLObject,
            await self.budget.call(
                "channels.getParticipants",
                lambda: self.client(
                    GetParticipantsRequest(
                        channel=channel, filter=tl_filter, offset=offset, limit=limit, hash=hash_
                    )
                ),
            ),
        )
        return result.to_dict()

    async def get_participant(self, input_channel: dict, participant: dict) -> dict | None:
        # USER_NOT_PARTICIPANT is a definitive ANSWER (spec §13), not a failure:
        # `errors.classify` deliberately leaves it unclassified so it reaches
        # here verbatim, and it becomes `None` for the collector.
        from telethon.errors import UserNotParticipantError
        from telethon.tl.functions.channels import GetParticipantRequest
        from telethon.tl.tlobject import TLObject

        channel = _input_channel(input_channel)
        peer = _input_peer_user(participant)
        try:
            result = cast(
                TLObject,
                await self.budget.call(
                    "channels.getParticipant",
                    lambda: self.client(GetParticipantRequest(channel=channel, participant=peer)),
                ),
            )
        except UserNotParticipantError:
            return None
        return result.to_dict()

    async def get_users(self, refs: list[dict]) -> list[dict]:
        from telethon.errors import ChannelInvalidError
        from telethon.tl.functions.users import GetUsersRequest
        from telethon.tl.tlobject import TLObject

        from paperboy.budget import SkipAndRecord

        ids = [_input_user(r) for r in refs]
        try:
            result = cast(
                list[TLObject],
                await self.budget.call(
                    "users.getUsers", lambda: self.client(GetUsersRequest(id=ids))
                ),
            )
        except ChannelInvalidError as exc:
            # A stale `inputUserFromMessage` provenance (message deleted, hash
            # rotated) answers CHANNEL_INVALID here — caught locally, not via
            # `classify` (errors.py module docstring): that classification
            # must not also apply to `channels.getFullChannel`/
            # `updates.getChannelDifference` on the collection target itself.
            raise SkipAndRecord(str(exc)) from exc
        return [u.to_dict() for u in result]

    async def get_full_user(self, ref: dict) -> dict:
        from telethon.errors import ChannelInvalidError
        from telethon.tl.functions.users import GetFullUserRequest
        from telethon.tl.types.users import UserFull

        from paperboy.budget import SkipAndRecord

        user = _input_user(ref)
        try:
            result = cast(
                UserFull,
                await self.budget.call(
                    "users.getFullUser", lambda: self.client(GetFullUserRequest(id=user))
                ),
            )
        except ChannelInvalidError as exc:
            # Same stale-provenance case as `get_users` above — scoped here,
            # not in `classify`, for the same reason.
            raise SkipAndRecord(str(exc)) from exc
        return result.to_dict()

    async def get_user_photos(self, ref: dict, *, offset: int, max_id: int, limit: int) -> dict:
        from telethon.tl.functions.photos import GetUserPhotosRequest
        from telethon.tl.tlobject import TLObject

        user = _input_user(ref)
        result = cast(
            TLObject,
            await self.budget.call(
                "photos.getUserPhotos",
                lambda: self.client(
                    GetUserPhotosRequest(user_id=user, offset=offset, max_id=max_id, limit=limit)
                ),
            ),
        )
        return result.to_dict()

    async def download_user_photo(self, photo: dict) -> bytes | None:
        from telethon.errors import FileReferenceExpiredError
        from telethon.tl.types import InputPhotoFileLocation

        from paperboy.budget import SkipAndRecord

        location = InputPhotoFileLocation(
            id=photo["id"], access_hash=photo["access_hash"],
            file_reference=_file_reference(photo),
            thumb_size=_largest_photo_size(photo.get("sizes") or []),
        )
        received = 0  # bytes of the current attempt, fed by progress_callback

        def _on_progress(current: int, _total: int) -> None:
            nonlocal received
            received = current

        def _attempt() -> Awaitable[object]:
            nonlocal received
            received = 0  # every Budget attempt starts from zero
            # `file=bytes` is Telethon's documented "return the bytes" idiom
            # (same `Any` cast as `download_media`, a stub gap). `dc_id` is
            # typed `int` in Telethon's source despite defaulting to `None`
            # (an optional DC hint) — the same kind of stub gap, cast here too.
            # Telethon calls `progress_callback(f.tell(), size)` after every
            # chunk of its in-memory buffer; the watchdog (#110) reads it.
            return self._watched(
                lambda: self.client.download_file(
                    location, file=cast(Any, bytes), dc_id=cast(Any, photo.get("dc_id")),
                    progress_callback=_on_progress,
                ),
                lambda: received,
                f"upload.getFile for photo {photo['id']}",
            )

        try:
            return cast(bytes | None, await self.budget.call("upload.getFile", _attempt))
        except FileReferenceExpiredError as exc:
            # The reference came from THIS run's getUserPhotos; a second fetch
            # would rarely help within the same pass. Skip this one avatar.
            raise SkipAndRecord(
                f"avatar download skipped: file_reference expired for photo {photo['id']}"
            ) from exc

    async def get_message_reactions_list(
        self, input_channel: dict, msg_id: int, *, offset: str | None, limit: int
    ) -> dict:
        from telethon.tl.functions.messages import GetMessageReactionsListRequest
        from telethon.tl.tlobject import TLObject

        peer = _input_peer_channel(input_channel)
        result = cast(
            TLObject,
            await self.budget.call(
                "messages.getMessageReactionsList",
                lambda: self.client(
                    GetMessageReactionsListRequest(peer=peer, id=msg_id, limit=limit, offset=offset)
                ),
            ),
        )
        return result.to_dict()
