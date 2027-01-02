"""Read-only Telethon MTProto wrapper with static TL allow-list firewall.

Fits into MCPX as the authenticated user-client backend under `servers/telegram/`,
enforcing strictly read-only $0 TL calls (`receive_updates=False`, zero mutations,
no paid/Premium/Stars queries), opportunistic entity caching, and FloodWait defense.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import os
import random
from typing import Any, Literal
import urllib.parse

from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl import functions, types

from cache import TelegramCache
from formatting import extract_links_from_text, scrub_secrets
from models import (
    ChatRef,
    ChatType,
    ConfigError,
    ForwardOrigin,
    InputValidationError,
    MediaSummary,
    RateLimitError,
    SERVER_NAME,
    TelegramAuthError,
    TelegramMessage,
    TelegramServerError,
    build_message_url,
    parse_chat_target,
)
from rate_limit import INLINE_FLOOD_WAIT_MAX_SECONDS, RateLimiter

logger = logging.getLogger(SERVER_NAME)

RPC_TIMEOUT_SECONDS = 30.0

# Static MTProto TL firewall: ONLY read-only TL calls can ever cross the wire.
ALLOWED_TL_REQUESTS: frozenset[type[Any]] = frozenset(
    {
        functions.users.GetUsersRequest,
        functions.messages.GetDialogsRequest,
        functions.messages.GetDialogFiltersRequest,
        functions.messages.SearchGlobalRequest,
        functions.messages.SearchRequest,
        functions.messages.GetHistoryRequest,
        functions.messages.GetMessagesRequest,
        functions.messages.GetRepliesRequest,
        functions.channels.GetChannelsRequest,
        functions.channels.GetFullChannelRequest,
        functions.channels.GetMessagesRequest,
        functions.channels.GetChannelRecommendationsRequest,
        functions.channels.SearchPostsRequest,
        functions.contacts.SearchRequest,
        functions.contacts.ResolveUsernameRequest,
    }
)

_AUTH_FATAL_ERRORS = (
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.AuthKeyDuplicatedError,
    errors.UserDeactivatedBanError,
)


def assert_readonly_request(request: Any) -> None:
    """Reject any non-read-only, paid, or non-allow-listed MTProto TL request."""
    req_type = type(request)
    if req_type not in ALLOWED_TL_REQUESTS:
        raise TelegramServerError(
            f"Blocked disallowed MTProto request {req_type.__name__}: server is strictly read-only."
        )
    if isinstance(request, functions.users.GetUsersRequest):
        if len(request.id) != 1 or not isinstance(request.id[0], types.InputUserSelf):
            raise TelegramServerError(
                "Blocked users.GetUsersRequest for non-self peer in read-only mode."
            )
    if isinstance(request, functions.channels.SearchPostsRequest):
        # Strict $0 safeguard: allow ONLY free global #hashtag / $cashtag lookups; forbid full-text query & Stars.
        if not (request.hashtag and str(request.hashtag).strip()):
            raise TelegramServerError(
                "Blocked channels.SearchPostsRequest without a hashtag (global text post search is disabled)."
            )
        if request.query is not None or request.allow_paid_stars is not None:
            raise TelegramServerError(
                "Blocked paid/Premium parameters on channels.SearchPostsRequest ($0 read-only policy)."
            )


def _include_dms_enabled() -> bool:
    raw = (os.environ.get("TELEGRAM_INCLUDE_DMS") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _parse_proxy(proxy_url: str) -> dict[str, Any] | None:
    cleaned = (proxy_url or "").strip()
    if not cleaned:
        return None
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("socks5", "socks5h", "socks4", "http"):
        raise ConfigError(
            f"Unsupported TELEGRAM_PROXY_URL scheme {scheme!r}; use socks5://, socks4://, or http://."
        )
    if not parsed.hostname or not parsed.port:
        raise ConfigError("TELEGRAM_PROXY_URL must include hostname and port.")
    proxy_type = "socks5" if scheme == "socks5h" else scheme
    cfg: dict[str, Any] = {
        "proxy_type": proxy_type,
        "addr": parsed.hostname,
        "port": parsed.port,
        "rdns": True,
    }
    if parsed.username:
        cfg["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    cleaned = (cursor or "").strip()
    if not cleaned:
        return {}
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("cursor payload must be a JSON object")
        return parsed
    except Exception as exc:
        raise InputValidationError(f"Invalid pagination cursor: {exc}") from exc


def _extract_username(obj: Any) -> str | None:
    direct = getattr(obj, "username", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip().lower()
    collectible = getattr(obj, "usernames", None)
    if isinstance(collectible, list):
        for item in collectible:
            if getattr(item, "active", False) and getattr(item, "username", None):
                return str(item.username).strip().lower()
    return None


def _entity_to_chat_ref(
    obj: Any,
    *,
    joined: bool | None = None,
    folders: tuple[str, ...] = (),
) -> ChatRef | None:
    if isinstance(obj, types.Channel):
        peer_id = utils.get_peer_id(obj)
        chat_type: ChatType = "supergroup" if getattr(obj, "megagroup", False) else "channel"
        is_joined = joined if joined is not None else (not bool(getattr(obj, "left", False)))
        return ChatRef(
            chat_id=peer_id,
            username=_extract_username(obj),
            title=getattr(obj, "title", None),
            chat_type=chat_type,
            joined=is_joined,
            access_hash=getattr(obj, "access_hash", None),
            subscribers=getattr(obj, "participants_count", None),
            verified=bool(getattr(obj, "verified", False)),
            scam=bool(getattr(obj, "scam", False)),
            fake=bool(getattr(obj, "fake", False)),
            has_discussion=bool(getattr(obj, "has_link", False)) if chat_type == "channel" else None,
            folders=folders,
        )
    if isinstance(obj, types.Chat):
        peer_id = utils.get_peer_id(obj)
        is_joined = joined if joined is not None else (not bool(getattr(obj, "left", False)))
        return ChatRef(
            chat_id=peer_id,
            username=None,
            title=getattr(obj, "title", None),
            chat_type="group",
            joined=is_joined,
            subscribers=getattr(obj, "participants_count", None),
            folders=folders,
        )
    if isinstance(obj, types.User):
        peer_id = utils.get_peer_id(obj)
        parts = [getattr(obj, "first_name", None), getattr(obj, "last_name", None)]
        full_name = " ".join(p for p in parts if p).strip() or None
        return ChatRef(
            chat_id=peer_id,
            username=_extract_username(obj),
            title=full_name,
            chat_type="user",
            joined=bool(joined) if joined is not None else False,
            access_hash=getattr(obj, "access_hash", None),
            verified=bool(getattr(obj, "verified", False)),
            scam=bool(getattr(obj, "scam", False)),
            fake=bool(getattr(obj, "fake", False)),
        )
    return None


def _media_filter_to_tl(name: str) -> Any:
    mapping = {
        "all": types.InputMessagesFilterEmpty(),
        "links": types.InputMessagesFilterUrl(),
        "documents": types.InputMessagesFilterDocument(),
        "photos": types.InputMessagesFilterPhotos(),
        "video": types.InputMessagesFilterVideo(),
        "voice": types.InputMessagesFilterRoundVoice(),
    }
    if name not in mapping:
        raise InputValidationError(
            f"Unsupported media_filter {name!r}; expected one of: {', '.join(mapping)}."
        )
    return mapping[name]


def _peer_to_input_peer(peer_id: int, access_hash: int | None = None) -> Any:
    raw_id, peer_cls = utils.resolve_id(peer_id)
    if peer_cls is types.PeerChannel:
        if access_hash is None:
            raise TelegramServerError(
                f"Missing access_hash for channel {peer_id}; refresh joined chats or resolve username."
            )
        return types.InputPeerChannel(channel_id=raw_id, access_hash=access_hash)
    if peer_cls is types.PeerChat:
        return types.InputPeerChat(chat_id=raw_id)
    if peer_cls is types.PeerUser:
        if access_hash is None:
            raise TelegramServerError(f"Missing access_hash for user peer {peer_id}.")
        return types.InputPeerUser(user_id=raw_id, access_hash=access_hash)
    raise InputValidationError(f"Unsupported Telegram peer ID: {peer_id}")


def _input_peer_to_input_channel(peer: Any) -> types.InputChannel:
    if isinstance(peer, types.InputPeerChannel):
        return types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)
    raise InputValidationError("Target chat is not a Telegram channel or supergroup.")


def _extract_media_summary(raw_media: Any) -> MediaSummary | None:
    if raw_media is None or isinstance(raw_media, types.MessageMediaEmpty):
        return None
    if isinstance(raw_media, types.MessageMediaPhoto):
        return MediaSummary(kind="photo")
    if isinstance(raw_media, types.MessageMediaPoll):
        return MediaSummary(kind="poll")
    if isinstance(raw_media, types.MessageMediaWebPage):
        return MediaSummary(kind="webpage")
    if isinstance(raw_media, types.MessageMediaDocument):
        doc = getattr(raw_media, "document", None)
        if not isinstance(doc, types.Document):
            return MediaSummary(kind="document")
        mime_type = getattr(doc, "mime_type", None)
        size_bytes = getattr(doc, "size", None)
        filename: str | None = None
        duration_sec: int | None = None
        kind = "document"
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, types.DocumentAttributeFilename):
                filename = getattr(attr, "file_name", None)
            elif isinstance(attr, types.DocumentAttributeAudio):
                duration_sec = getattr(attr, "duration", None)
                kind = "voice" if getattr(attr, "voice", False) else "audio"
            elif isinstance(attr, types.DocumentAttributeVideo):
                duration_sec = getattr(attr, "duration", None)
                kind = "video"
            elif isinstance(attr, types.DocumentAttributeSticker):
                kind = "sticker"
        return MediaSummary(
            kind=kind,
            mime_type=mime_type,
            filename=filename,
            size_bytes=size_bytes,
            duration_sec=duration_sec,
        )
    return MediaSummary(kind="other")


class MTProtoClient:
    """Managed, lazily connected read-only Telethon user client."""

    def __init__(self, cache: TelegramCache, rate_limiter: RateLimiter) -> None:
        self._cache = cache
        self._rate_limiter = rate_limiter
        self._client: TelegramClient | None = None
        self._connect_lock = asyncio.Lock()
        self._auth_broken_reason: str | None = None
        self._self_summary: dict[str, Any] | None = None

    def is_configured(self) -> bool:
        api_id = (os.environ.get("TELEGRAM_API_ID") or "").strip()
        api_hash = (os.environ.get("TELEGRAM_API_HASH") or "").strip()
        session_str = (os.environ.get("TELEGRAM_SESSION_STRING") or "").strip()
        return bool(api_id and api_hash and session_str)

    def _read_config(self) -> tuple[int, str, StringSession, dict[str, Any] | None]:
        raw_id = (os.environ.get("TELEGRAM_API_ID") or "").strip()
        api_hash = (os.environ.get("TELEGRAM_API_HASH") or "").strip()
        session_str = (os.environ.get("TELEGRAM_SESSION_STRING") or "").strip()
        proxy_url = (os.environ.get("TELEGRAM_PROXY_URL") or "").strip()

        if not raw_id or not api_hash or not session_str:
            raise ConfigError(
                "Telegram MTProto credentials are not configured "
                "(set TELEGRAM_API_ID, TELEGRAM_API_HASH, and TELEGRAM_SESSION_STRING in the deploy environment). "
                "Anonymous public channel tools (search_public_channels, get_channel_info, get_message_context, "
                "extract_channel_leads) remain available via t.me/s/ web preview."
            )
        if not raw_id.isdigit() or int(raw_id) <= 0:
            raise ConfigError("TELEGRAM_API_ID must be a positive integer.")
        try:
            session = StringSession(session_str)
        except Exception as exc:
            raise ConfigError(
                f"Invalid TELEGRAM_SESSION_STRING ({scrub_secrets(str(exc))}). Regenerate with scripts/telegram-auth.py."
            ) from exc
        proxy = _parse_proxy(proxy_url) if proxy_url else None
        return int(raw_id), api_hash, session, proxy

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None

    async def _ensure_client(self) -> TelegramClient:
        if self._auth_broken_reason:
            raise TelegramAuthError(self._auth_broken_reason)

        async with self._connect_lock:
            if self._auth_broken_reason:
                raise TelegramAuthError(self._auth_broken_reason)
            if self._client is not None and self._client.is_connected():
                return self._client

            api_id, api_hash, session, proxy = self._read_config()
            client = TelegramClient(
                session,
                api_id,
                api_hash,
                receive_updates=False,
                flood_sleep_threshold=0,
                request_retries=1,
                connection_retries=2,
                timeout=int(RPC_TIMEOUT_SECONDS),
                proxy=proxy,
            )
            try:
                await asyncio.wait_for(client.connect(), timeout=RPC_TIMEOUT_SECONDS)
                authorized = await asyncio.wait_for(client.is_user_authorized(), timeout=RPC_TIMEOUT_SECONDS)
            except Exception as exc:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                raise TelegramAuthError(
                    f"Failed connecting Telegram MTProto client: {scrub_secrets(str(exc)) or type(exc).__name__}"
                ) from exc

            if not authorized:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                self._auth_broken_reason = (
                    "Telegram MTProto session is not authorized. "
                    "Regenerate TELEGRAM_SESSION_STRING using scripts/telegram-auth.py."
                )
                raise TelegramAuthError(self._auth_broken_reason)

            self._client = client
            logger.info("Connected read-only Telethon MTProto client (receive_updates=False)")
            return self._client

    def _cache_entities_from_response(self, resp: Any) -> dict[int, ChatRef]:
        entities_by_id: dict[int, ChatRef] = {}
        for item in getattr(resp, "chats", None) or []:
            ref = _entity_to_chat_ref(item)
            if ref and ref.chat_id is not None:
                self._cache.upsert_entity(ref)
                entities_by_id[ref.chat_id] = ref
        for item in getattr(resp, "users", None) or []:
            ref = _entity_to_chat_ref(item)
            if ref and ref.chat_id is not None:
                self._cache.upsert_entity(ref)
                entities_by_id[ref.chat_id] = ref
        return entities_by_id

    async def invoke_readonly(
        self,
        request: Any,
        *,
        bucket: str = "mtproto_global",
        timeout: float = RPC_TIMEOUT_SECONDS,
    ) -> Any:
        """Execute one allow-listed read-only TL request with serialization & FloodWait handling."""
        assert_readonly_request(request)
        client = await self._ensure_client()

        for attempt in range(2):
            try:
                async with self._rate_limiter.mtproto_slot(bucket):
                    resp = await asyncio.wait_for(client(request), timeout=timeout)
                self._cache_entities_from_response(resp)
                return resp
            except _AUTH_FATAL_ERRORS as exc:
                self._auth_broken_reason = (
                    f"MTProto session invalidated by Telegram ({type(exc).__name__}). "
                    "All MTProto calls halted; inspect the research account and rotate TELEGRAM_SESSION_STRING."
                )
                logger.critical(self._auth_broken_reason)
                await self.close()
                raise TelegramAuthError(self._auth_broken_reason) from exc
            except errors.FloodWaitError as exc:
                wait_sec = max(1, int(getattr(exc, "seconds", 30)))
                cooldown_until = self._rate_limiter.record_flood_wait(bucket, wait_sec)
                if wait_sec <= INLINE_FLOOD_WAIT_MAX_SECONDS and attempt == 0:
                    delay = wait_sec + random.uniform(1.0, 2.5)
                    logger.warning("Inline FloodWait (%ds) on %s; sleeping %.1fs", wait_sec, type(request).__name__, delay)
                    await asyncio.sleep(delay)
                    continue
                until_iso = datetime.fromtimestamp(cooldown_until, tz=timezone.utc).isoformat()
                raise RateLimitError(
                    (
                        f"Telegram FloodWait ({wait_sec}s) on '{bucket}' (cooldown until {until_iso}). "
                        "Use cached data or anonymous t.me/s/ web preview tools until cooldown clears."
                    ),
                    bucket=bucket,
                    retry_after_seconds=float(wait_sec),
                    cooldown_until_utc=until_iso,
                ) from exc
            except asyncio.TimeoutError as exc:
                raise TelegramServerError(
                    f"Telegram MTProto request {type(request).__name__} timed out after {timeout:.0f}s."
                ) from exc
            except (
                errors.UsernameNotOccupiedError,
                errors.UsernameInvalidError,
                errors.ChannelPrivateError,
                errors.ChatAdminRequiredError,
                errors.MsgIdInvalidError,
                errors.PeerIdInvalidError,
            ):
                raise
            except errors.RPCError as exc:
                raise TelegramServerError(
                    f"Telegram RPC error on {type(request).__name__}: {scrub_secrets(str(exc))}"
                ) from exc

        raise TelegramServerError(f"Telegram request {type(request).__name__} failed after FloodWait retry.")

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "mtproto_configured": self.is_configured(),
            "mtproto_connected": bool(self._client is not None and self._client.is_connected()),
            "circuit_breaker_tripped": self._auth_broken_reason is not None,
            "circuit_breaker_reason": self._auth_broken_reason,
            "include_dms": _include_dms_enabled(),
            "self_user": self._self_summary,
        }

    async def ensure_dialogs(self, *, force_refresh: bool = False) -> tuple[list[ChatRef], bool]:
        """Return joined chats (channels/supergroups/groups), using 30-min SQLite cache when fresh."""
        if not force_refresh and self._cache.dialogs_are_fresh():
            return self._cache.list_dialogs(), False

        await self._ensure_client()

        # Fetch folder filters first (if supported), then paginate dialogs.
        folder_map: dict[int, list[str]] = {}
        try:
            filters_resp = await self.invoke_readonly(
                functions.messages.GetDialogFiltersRequest(),
                bucket="mtproto_global",
            )
            for flt in getattr(filters_resp, "filters", None) or []:
                if not isinstance(flt, (types.DialogFilter, types.DialogFilterChatlist)):
                    continue
                raw_title = getattr(flt, "title", "")
                folder_name = str(getattr(raw_title, "text", raw_title) or "").strip()
                if not folder_name:
                    continue
                for peer_list in (
                    getattr(flt, "pinned_peers", None) or [],
                    getattr(flt, "include_peers", None) or [],
                ):
                    for peer in peer_list:
                        pid = utils.get_peer_id(peer)
                        folder_map.setdefault(pid, [])
                        if folder_name not in folder_map[pid]:
                            folder_map[pid].append(folder_name)
        except Exception as exc:
            logger.warning("Unable to load dialog folders (continuing without folder tags): %s", exc)

        include_dms = _include_dms_enabled()
        chats_by_id: dict[int, ChatRef] = {}
        offset_date: datetime | None = None
        offset_id = 0
        offset_peer: Any = types.InputPeerEmpty()

        # Paginate up to 5 pages (500 dialogs) with 5-min refresh budget on page 1.
        for page in range(5):
            bucket = "dialogs_refresh" if page == 0 else "mtproto_global"
            resp = await self.invoke_readonly(
                functions.messages.GetDialogsRequest(
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_peer=offset_peer,
                    limit=100,
                    hash=0,
                    exclude_pinned=False,
                    folder_id=None,
                ),
                bucket=bucket,
            )
            dialogs = getattr(resp, "dialogs", None) or []
            raw_chats = {utils.get_peer_id(c): c for c in (getattr(resp, "chats", None) or [])}
            raw_users = {utils.get_peer_id(u): u for u in (getattr(resp, "users", None) or [])}
            msgs_by_id = {m.id: m for m in (getattr(resp, "messages", None) or [])}

            for dlg in dialogs:
                pid = utils.get_peer_id(dlg.peer)
                ent = raw_chats.get(pid) or raw_users.get(pid)
                if ent is None:
                    continue
                if isinstance(ent, types.User) and not include_dms:
                    continue
                folders = tuple(folder_map.get(pid, ()))
                ref = _entity_to_chat_ref(ent, joined=True, folders=folders)
                if ref and ref.chat_id is not None:
                    chats_by_id[ref.chat_id] = ref

            if len(dialogs) < 100:
                break
            last_dlg = dialogs[-1]
            last_pid = utils.get_peer_id(last_dlg.peer)
            last_ent = raw_chats.get(last_pid) or raw_users.get(last_pid)
            if last_ent is None:
                break
            offset_peer = utils.get_input_peer(last_ent)
            offset_id = int(getattr(last_dlg, "top_message", 0) or 0)
            last_msg = msgs_by_id.get(offset_id)
            offset_date = getattr(last_msg, "date", None)

        ordered = list(chats_by_id.values())
        self._cache.save_dialogs(ordered)
        return self._cache.list_dialogs(), True

    async def resolve_chat(
        self,
        chat_ref: str,
        *,
        allow_network_resolve: bool = True,
    ) -> tuple[Any, ChatRef]:
        """Resolve `@username`, `t.me/...`, or numeric `chat_id` into `(InputPeer, ChatRef)`."""
        kind, val = parse_chat_target(chat_ref)
        if kind == "id":
            chat_id = int(val)
            cached = self._cache.get_entity_by_id(chat_id)
            if cached is None and not self._cache.dialogs_are_fresh():
                await self.ensure_dialogs()
                cached = self._cache.get_entity_by_id(chat_id)
            if cached is None:
                raise InputValidationError(
                    f"Unknown chat_id {chat_id}. Join or resolve its @username first, or inspect via t.me/."
                )
            return _peer_to_input_peer(chat_id, cached.access_hash), cached

        username = str(val)
        neg_reason = self._cache.get_negative_username(username)
        if neg_reason is not None:
            raise InputValidationError(f"@{username} could not be resolved recently ({neg_reason}).")

        cached = self._cache.get_entity_by_username(username)
        if cached is not None and (cached.access_hash is not None or cached.chat_type == "group"):
            return _peer_to_input_peer(cached.chat_id, cached.access_hash), cached  # type: ignore[arg-type]

        if not allow_network_resolve:
            raise InputValidationError(
                f"@{username} is not in the local entity cache and network resolution was skipped."
            )

        try:
            resolved = await self.invoke_readonly(
                functions.contacts.ResolveUsernameRequest(username=username),
                bucket="resolve_username",
            )
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError) as exc:
            self._cache.mark_negative_username(username, type(exc).__name__)
            raise InputValidationError(f"Telegram username @{username} does not exist.") from exc

        entities = self._cache_entities_from_response(resolved)
        target_pid = utils.get_peer_id(resolved.peer)
        ref = entities.get(target_pid)
        if ref is None:
            raise InputValidationError(f"Could not resolve @{username} to a valid Telegram entity.")
        if ref.chat_type == "user" and not _include_dms_enabled():
            raise InputValidationError(
                f"@{username} is a user/bot account rather than a channel or group (DMs are disabled)."
            )
        return _peer_to_input_peer(target_pid, ref.access_hash), ref

    def _convert_messages(
        self,
        raw_messages: list[Any],
        entities_by_id: dict[int, ChatRef],
        *,
        default_chat: ChatRef | None = None,
        exclude_dms: bool = True,
    ) -> list[TelegramMessage]:
        converted: list[TelegramMessage] = []
        for raw in raw_messages:
            if not isinstance(raw, types.Message):
                continue
            peer_id = utils.get_peer_id(raw.peer_id) if raw.peer_id is not None else None
            chat_ref = (
                entities_by_id.get(peer_id)
                or (self._cache.get_entity_by_id(peer_id) if peer_id is not None else None)
                or default_chat
            )
            if chat_ref is None:
                continue
            if exclude_dms and chat_ref.chat_type == "user":
                continue

            sender_id: int | None = None
            sender_username: str | None = None
            sender_name: str | None = None
            if raw.from_id is not None:
                sender_id = utils.get_peer_id(raw.from_id)
                sender_ent = entities_by_id.get(sender_id) or self._cache.get_entity_by_id(sender_id)
                if sender_ent:
                    sender_username = sender_ent.username
                    sender_name = sender_ent.title

            text = raw.message or ""
            entity_urls: list[str] = []
            for ent in getattr(raw, "entities", None) or []:
                if isinstance(ent, types.MessageEntityTextUrl) and getattr(ent, "url", None):
                    entity_urls.append(str(ent.url))
            links = extract_links_from_text(text, extra_urls=entity_urls)

            fwd_origin: ForwardOrigin | None = None
            fwd = getattr(raw, "fwd_from", None)
            if isinstance(fwd, types.MessageFwdHeader):
                f_chat_id = utils.get_peer_id(fwd.from_id) if fwd.from_id is not None else None
                f_ent = (
                    (entities_by_id.get(f_chat_id) or self._cache.get_entity_by_id(f_chat_id))
                    if f_chat_id is not None
                    else None
                )
                orig_post_id = getattr(fwd, "channel_post", None)
                orig_url: str | None = None
                if f_ent is not None and orig_post_id:
                    orig_url = build_message_url(f_ent, orig_post_id)
                elif f_ent is not None:
                    orig_url = f_ent.canonical_url
                elif f_chat_id is not None and orig_post_id and str(abs(f_chat_id)).startswith("100"):
                    internal_id = str(abs(f_chat_id))[3:]
                    orig_url = f"https://t.me/c/{internal_id}/{orig_post_id}"
                orig_date = fwd.date.astimezone(timezone.utc).isoformat() if getattr(fwd, "date", None) else None
                fwd_origin = ForwardOrigin(
                    from_chat_id=f_chat_id,
                    from_username=f_ent.username if f_ent else None,
                    from_title=f_ent.title if f_ent else None,
                    original_post_id=orig_post_id,
                    original_url=orig_url,
                    original_date=orig_date,
                    hidden_sender_name=getattr(fwd, "from_name", None),
                )

            reply_to_id: int | None = None
            topic_id: int | None = None
            reply_hdr = getattr(raw, "reply_to", None)
            if isinstance(reply_hdr, types.MessageReplyHeader):
                reply_to_id = getattr(reply_hdr, "reply_to_msg_id", None)
                if getattr(reply_hdr, "forum_topic", False):
                    topic_id = getattr(reply_hdr, "reply_to_top_id", None) or reply_to_id

            replies_count: int | None = None
            if isinstance(getattr(raw, "replies", None), types.MessageReplies):
                replies_count = getattr(raw.replies, "replies", None)

            reactions_total: int | None = None
            if isinstance(getattr(raw, "reactions", None), types.MessageReactions):
                reactions_total = sum(
                    int(getattr(rc, "count", 0) or 0)
                    for rc in (getattr(raw.reactions, "results", None) or [])
                )

            date_iso = (
                raw.date.astimezone(timezone.utc).isoformat()
                if getattr(raw, "date", None)
                else ""
            )
            media = _extract_media_summary(getattr(raw, "media", None))
            msg_url = build_message_url(chat_ref, int(raw.id))

            converted.append(
                TelegramMessage(
                    chat=chat_ref,
                    message_id=int(raw.id),
                    date=date_iso,
                    url=msg_url,
                    text=text,
                    sender_id=sender_id,
                    sender_username=sender_username,
                    sender_name=sender_name,
                    is_channel_post=bool(getattr(raw, "post", False)),
                    views=getattr(raw, "views", None),
                    forwards=getattr(raw, "forwards", None),
                    replies=replies_count,
                    reactions_total=reactions_total,
                    reply_to_id=reply_to_id,
                    topic_id=topic_id,
                    forward_origin=fwd_origin,
                    media=media,
                    links=links,
                    source="mtproto",
                )
            )
        return converted

    async def get_channel_info(self, chat_ref: str) -> ChatRef:
        """Fetch full channel/supergroup profile via MTProto (24h SQLite full-info cache)."""
        kind, val = parse_chat_target(chat_ref)
        if kind == "id":
            cached_full = self._cache.get_entity_by_id(int(val), require_full_info=True)
        else:
            cached_full = self._cache.get_entity_by_username(str(val), require_full_info=True)
        if cached_full is not None and cached_full.bio is not None:
            return cached_full

        input_peer, basic_ref = await self.resolve_chat(chat_ref)
        if not isinstance(input_peer, types.InputPeerChannel):
            return basic_ref

        try:
            full_resp = await self.invoke_readonly(
                functions.channels.GetFullChannelRequest(
                    channel=_input_peer_to_input_channel(input_peer)
                ),
                bucket="mtproto_global",
            )
        except errors.ChannelPrivateError as exc:
            raise TelegramServerError(
                f"Cannot access private channel {chat_ref!r} without membership."
            ) from exc

        entities = self._cache_entities_from_response(full_resp)
        full_chat = getattr(full_resp, "full_chat", None)
        merged = entities.get(basic_ref.chat_id or -1, basic_ref)
        linked_id = getattr(full_chat, "linked_chat_id", None)
        if linked_id is not None and linked_id > 0:
            linked_id = int(f"-100{linked_id}")
        enriched = ChatRef(
            chat_id=merged.chat_id,
            username=merged.username,
            title=merged.title,
            chat_type=merged.chat_type,
            joined=self._cache.is_joined(chat_id=merged.chat_id, username=merged.username),
            access_hash=merged.access_hash,
            subscribers=getattr(full_chat, "participants_count", None) or merged.subscribers,
            bio=getattr(full_chat, "about", None),
            verified=merged.verified,
            scam=merged.scam,
            fake=merged.fake,
            has_discussion=bool(linked_id) if merged.chat_type == "channel" else merged.has_discussion,
            linked_chat_id=linked_id,
            folders=basic_ref.folders,
        )
        self._cache.upsert_entity(enriched, is_full_info=True)
        return enriched

    async def search_global(
        self,
        query: str,
        *,
        scope: Literal["all", "channels", "groups"] = "all",
        media_filter: str = "all",
        min_date: datetime | None = None,
        max_date: datetime | None = None,
        limit: int = 30,
        cursor: str = "",
    ) -> tuple[list[TelegramMessage], str]:
        """Run `messages.SearchGlobalRequest` across joined chats."""
        cur = _decode_cursor(cursor)
        offset_rate = int(cur.get("offset_rate", 0) or 0)
        offset_id = int(cur.get("offset_id", 0) or 0)
        offset_peer: Any = types.InputPeerEmpty()
        if cur.get("offset_peer_id") is not None:
            pid = int(cur["offset_peer_id"])
            cached = self._cache.get_entity_by_id(pid)
            if cached and (cached.access_hash is not None or cached.chat_type == "group"):
                offset_peer = _peer_to_input_peer(pid, cached.access_hash)

        resp = await self.invoke_readonly(
            functions.messages.SearchGlobalRequest(
                q=query,
                filter=_media_filter_to_tl(media_filter),
                min_date=min_date,
                max_date=max_date,
                offset_rate=offset_rate,
                offset_peer=offset_peer,
                offset_id=offset_id,
                limit=max(1, min(limit, 50)),
                broadcasts_only=(scope == "channels"),
                groups_only=(scope == "groups"),
                users_only=False,
                folder_id=None,
            ),
            bucket="search",
        )
        entities = self._cache_entities_from_response(resp)
        raw_msgs = list(getattr(resp, "messages", None) or [])
        messages = self._convert_messages(
            raw_msgs,
            entities,
            exclude_dms=(not _include_dms_enabled()),
        )

        next_cursor = ""
        if raw_msgs and len(raw_msgs) >= limit:
            last = raw_msgs[-1]
            last_pid = utils.get_peer_id(last.peer_id) if getattr(last, "peer_id", None) else None
            next_rate = getattr(resp, "next_rate", None)
            if next_rate is None and getattr(last, "date", None):
                next_rate = int(last.date.timestamp())
            if last_pid is not None and next_rate is not None:
                next_cursor = _encode_cursor(
                    {
                        "offset_rate": int(next_rate),
                        "offset_id": int(last.id),
                        "offset_peer_id": int(last_pid),
                    }
                )
        return messages, next_cursor

    async def search_chat(
        self,
        chat_ref: str,
        *,
        query: str = "",
        media_filter: str = "all",
        min_date: datetime | None = None,
        max_date: datetime | None = None,
        limit: int = 40,
        cursor: str = "",
    ) -> tuple[ChatRef, list[TelegramMessage], str]:
        """Run `messages.SearchRequest` or `messages.GetHistoryRequest` inside one chat."""
        input_peer, chat_obj = await self.resolve_chat(chat_ref)
        cur = _decode_cursor(cursor)
        offset_id = int(cur.get("offset_id", 0) or 0)
        use_search = bool(query.strip()) or media_filter != "all"

        try:
            if use_search:
                resp = await self.invoke_readonly(
                    functions.messages.SearchRequest(
                        peer=input_peer,
                        q=query.strip(),
                        filter=_media_filter_to_tl(media_filter),
                        min_date=min_date,
                        max_date=max_date,
                        offset_id=offset_id,
                        add_offset=0,
                        limit=max(1, min(limit, 100)),
                        max_id=0,
                        min_id=0,
                        hash=0,
                    ),
                    bucket="search",
                )
            else:
                resp = await self.invoke_readonly(
                    functions.messages.GetHistoryRequest(
                        peer=input_peer,
                        offset_id=offset_id,
                        offset_date=max_date,
                        add_offset=0,
                        limit=max(1, min(limit, 100)),
                        max_id=0,
                        min_id=0,
                        hash=0,
                    ),
                    bucket="mtproto_global",
                )
        except errors.ChannelPrivateError as exc:
            raise TelegramServerError(
                f"Cannot read {chat_ref!r}: channel/group is private and account is not a member."
            ) from exc

        entities = self._cache_entities_from_response(resp)
        raw_msgs = list(getattr(resp, "messages", None) or [])
        messages = self._convert_messages(
            raw_msgs,
            entities,
            default_chat=chat_obj,
            exclude_dms=False,
        )
        if min_date is not None or max_date is not None:
            messages = _filter_messages_by_date(messages, min_date, max_date)

        next_cursor = ""
        if raw_msgs and len(raw_msgs) >= limit:
            next_cursor = _encode_cursor({"offset_id": int(raw_msgs[-1].id)})
        return chat_obj, messages, next_cursor

    async def get_message_context(
        self,
        chat_ref: str,
        message_id: int,
        *,
        before: int = 5,
        after: int = 5,
    ) -> tuple[ChatRef, list[TelegramMessage]]:
        """Fetch target message plus `before`/`after` surrounding messages via GetHistoryRequest."""
        input_peer, chat_obj = await self.resolve_chat(chat_ref)
        total_wanted = before + 1 + after
        # Start from `message_id + 1` with negative add_offset to bracket target cleanly.
        try:
            resp = await self.invoke_readonly(
                functions.messages.GetHistoryRequest(
                    peer=input_peer,
                    offset_id=message_id + 1,
                    offset_date=None,
                    add_offset=-after,
                    limit=max(total_wanted + 4, 15),
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
                bucket="mtproto_global",
            )
        except errors.ChannelPrivateError as exc:
            raise TelegramServerError(
                f"Cannot read context in private chat {chat_ref!r}."
            ) from exc

        entities = self._cache_entities_from_response(resp)
        msgs = self._convert_messages(
            list(getattr(resp, "messages", None) or []),
            entities,
            default_chat=chat_obj,
            exclude_dms=False,
        )
        msgs.sort(key=lambda m: m.message_id)
        exact_idx = next((i for i, m in enumerate(msgs) if m.message_id == message_id), None)
        if exact_idx is None:
            # Verify whether message exists via direct fetch if add_offset skipped sparse IDs.
            lower_resp = await self.invoke_readonly(
                functions.messages.GetHistoryRequest(
                    peer=input_peer,
                    offset_id=message_id + 1,
                    offset_date=None,
                    add_offset=0,
                    limit=before + 2,
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
                bucket="mtproto_global",
            )
            entities.update(self._cache_entities_from_response(lower_resp))
            older = self._convert_messages(
                list(getattr(lower_resp, "messages", None) or []),
                entities,
                default_chat=chat_obj,
                exclude_dms=False,
            )
            by_id = {m.message_id: m for m in msgs}
            for m in older:
                by_id[m.message_id] = m
            msgs = sorted(by_id.values(), key=lambda m: m.message_id)
            exact_idx = next((i for i, m in enumerate(msgs) if m.message_id == message_id), None)
            if exact_idx is None:
                raise InputValidationError(
                    f"Message {message_id} was not found in {chat_ref!r} (deleted or invalid ID)."
                )

        start = max(0, exact_idx - before)
        end = min(len(msgs), exact_idx + after + 1)
        return chat_obj, msgs[start:end]

    async def get_post_comments(
        self,
        chat_ref: str,
        message_id: int,
        *,
        limit: int = 20,
        cursor: str = "",
    ) -> tuple[ChatRef, list[TelegramMessage], str, bool]:
        """Fetch discussion comments on a post via `messages.GetRepliesRequest`."""
        input_peer, chat_obj = await self.resolve_chat(chat_ref)
        cur = _decode_cursor(cursor)
        offset_id = int(cur.get("offset_id", 0) or 0)
        try:
            resp = await self.invoke_readonly(
                functions.messages.GetRepliesRequest(
                    peer=input_peer,
                    msg_id=message_id,
                    offset_id=offset_id,
                    offset_date=None,
                    add_offset=0,
                    limit=max(1, min(limit, 50)),
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
                bucket="mtproto_global",
            )
        except errors.MsgIdInvalidError:
            return chat_obj, [], "", False
        except errors.RPCError as exc:
            text = str(exc)
            if "MSG_ID_INVALID" in text or "BROADCAST_REQUIRED" in text or "CHAT_INVALID" in text:
                return chat_obj, [], "", False
            raise

        entities = self._cache_entities_from_response(resp)
        raw_msgs = list(getattr(resp, "messages", None) or [])
        comments = self._convert_messages(raw_msgs, entities, exclude_dms=False)
        next_cursor = ""
        if raw_msgs and len(raw_msgs) >= limit:
            next_cursor = _encode_cursor({"offset_id": int(raw_msgs[-1].id)})
        return chat_obj, comments, next_cursor, True

    async def discover_channels(self, query: str, *, limit: int = 10) -> list[ChatRef]:
        """Search Telegram public channels & supergroups via `contacts.SearchRequest`."""
        resp = await self.invoke_readonly(
            functions.contacts.SearchRequest(
                q=query,
                limit=max(1, min(limit, 25)),
            ),
            bucket="search",
        )
        results: list[ChatRef] = []
        seen: set[int] = set()
        for raw in getattr(resp, "chats", None) or []:
            ref = _entity_to_chat_ref(raw)
            if ref is None or ref.chat_id is None or ref.chat_id in seen:
                continue
            seen.add(ref.chat_id)
            joined = self._cache.is_joined(chat_id=ref.chat_id, username=ref.username)
            results.append(
                ChatRef(
                    chat_id=ref.chat_id,
                    username=ref.username,
                    title=ref.title,
                    chat_type=ref.chat_type,
                    joined=joined,
                    access_hash=ref.access_hash,
                    subscribers=ref.subscribers,
                    verified=ref.verified,
                    scam=ref.scam,
                    fake=ref.fake,
                    has_discussion=ref.has_discussion,
                )
            )
        return results

    async def get_similar_channels(self, chat_ref: str = "") -> tuple[list[ChatRef], bool]:
        """Fetch similar public channels via free-tier `channels.GetChannelRecommendationsRequest`."""
        input_channel: types.InputChannel | None = None
        if chat_ref.strip():
            peer, _ = await self.resolve_chat(chat_ref)
            input_channel = _input_peer_to_input_channel(peer)

        resp = await self.invoke_readonly(
            functions.channels.GetChannelRecommendationsRequest(channel=input_channel),
            bucket="mtproto_global",
        )
        raw_chats = list(getattr(resp, "chats", None) or [])
        total_available = getattr(resp, "count", None)
        truncated_by_free_tier = bool(
            isinstance(resp, types.messages.ChatsSlice)
            and total_available is not None
            and total_available > len(raw_chats)
        )
        results: list[ChatRef] = []
        for raw in raw_chats:
            ref = _entity_to_chat_ref(raw)
            if ref is None:
                continue
            joined = self._cache.is_joined(chat_id=ref.chat_id, username=ref.username)
            results.append(
                ChatRef(
                    chat_id=ref.chat_id,
                    username=ref.username,
                    title=ref.title,
                    chat_type=ref.chat_type,
                    joined=joined,
                    access_hash=ref.access_hash,
                    subscribers=ref.subscribers,
                    verified=ref.verified,
                    scam=ref.scam,
                    fake=ref.fake,
                    has_discussion=ref.has_discussion,
                )
            )
        return results, truncated_by_free_tier

    async def search_public_hashtags(
        self,
        hashtag: str,
        *,
        limit: int = 20,
        cursor: str = "",
    ) -> tuple[list[TelegramMessage], str]:
        """$0 global search across ALL public channels by exact `#hashtag` / `$cashtag`."""
        cleaned_tag = hashtag.strip().lstrip("#").strip()
        if not cleaned_tag:
            raise InputValidationError("hashtag must not be empty.")
        if any(ch.isspace() for ch in cleaned_tag):
            raise InputValidationError("hashtag must be a single tag without spaces.")

        cur = _decode_cursor(cursor)
        offset_rate = int(cur.get("offset_rate", 0) or 0)
        offset_id = int(cur.get("offset_id", 0) or 0)
        offset_peer: Any = types.InputPeerEmpty()
        if cur.get("offset_peer_id") is not None:
            pid = int(cur["offset_peer_id"])
            cached = self._cache.get_entity_by_id(pid)
            if cached and cached.access_hash is not None:
                offset_peer = _peer_to_input_peer(pid, cached.access_hash)

        resp = await self.invoke_readonly(
            functions.channels.SearchPostsRequest(
                hashtag=cleaned_tag,
                query=None,
                offset_rate=offset_rate,
                offset_peer=offset_peer,
                offset_id=offset_id,
                limit=max(1, min(limit, 50)),
                allow_paid_stars=None,
            ),
            bucket="search",
        )
        entities = self._cache_entities_from_response(resp)
        raw_msgs = list(getattr(resp, "messages", None) or [])
        messages = self._convert_messages(raw_msgs, entities, exclude_dms=True)

        next_cursor = ""
        if raw_msgs and len(raw_msgs) >= limit:
            last = raw_msgs[-1]
            last_pid = utils.get_peer_id(last.peer_id) if getattr(last, "peer_id", None) else None
            next_rate = getattr(resp, "next_rate", None)
            if next_rate is None and getattr(last, "date", None):
                next_rate = int(last.date.timestamp())
            if last_pid is not None and next_rate is not None:
                next_cursor = _encode_cursor(
                    {
                        "offset_rate": int(next_rate),
                        "offset_id": int(last.id),
                        "offset_peer_id": int(last_pid),
                    }
                )
        return messages, next_cursor


def _filter_messages_by_date(
    messages: list[TelegramMessage],
    min_date: datetime | None,
    max_date: datetime | None,
) -> list[TelegramMessage]:
    if min_date is None and max_date is None:
        return messages
    kept: list[TelegramMessage] = []
    for msg in messages:
        if not msg.date:
            continue
        try:
            dt = datetime.fromisoformat(msg.date.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if min_date is not None and dt < min_date:
            continue
        if max_date is not None and dt > max_date:
            continue
        kept.append(msg)
    return kept
