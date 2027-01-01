"""Domain models, validators, and backend protocol for the MCPX telegram server.

Fits into MCPX as the shared data layer under `servers/telegram/`, separating
normalized chats, messages, forward provenance, and search metadata from the
live MTProto / `t.me/s/` backends so a Phase 2 local index plugs in cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any, Literal, Protocol
import urllib.parse

SERVER_NAME = "telegram"

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
INT_ID_RE = re.compile(r"^-?\d+$")

_RESERVED_TME_SEGMENTS = frozenset(
    {
        "s",
        "c",
        "addstickers",
        "addemoji",
        "addlist",
        "addtheme",
        "boost",
        "invoice",
        "joinchat",
        "login",
        "proxy",
        "share",
        "socks",
        "iv",
        "bg",
        "nft",
    }
)


class TelegramServerError(Exception):
    """Base error mapped cleanly to MCP ToolError at the server boundary."""


class ConfigError(TelegramServerError):
    """Raised when required configuration or credentials are missing/invalid."""


class InputValidationError(TelegramServerError):
    """Raised when caller parameters fail boundary or SSRF validation."""


class RateLimitError(TelegramServerError):
    """Raised when MCPX rate limits or Telegram FloodWait prevent an RPC."""

    def __init__(
        self,
        message: str,
        *,
        bucket: str = "",
        retry_after_seconds: float | None = None,
        cooldown_until_utc: str | None = None,
    ) -> None:
        super().__init__(message)
        self.bucket = bucket
        self.retry_after_seconds = retry_after_seconds
        self.cooldown_until_utc = cooldown_until_utc


class TelegramAuthError(TelegramServerError):
    """Raised when the MTProto session is revoked, expired, or unauthenticated."""


class WebPreviewUnavailableError(TelegramServerError):
    """Raised when `t.me/s/` preview is disabled, absent, or non-channel."""


ChatType = Literal["channel", "supergroup", "group", "user", "unknown"]
MessageSource = Literal["mtproto", "web_preview"]


@dataclass(frozen=True)
class ChatRef:
    """Normalized representation of a Telegram channel, supergroup, group, or user."""

    chat_id: int | None = None
    username: str | None = None
    title: str | None = None
    chat_type: ChatType = "unknown"
    joined: bool = False
    access_hash: int | None = None
    subscribers: int | None = None
    bio: str | None = None
    verified: bool = False
    scam: bool = False
    fake: bool = False
    has_discussion: bool | None = None
    linked_chat_id: int | None = None
    folders: tuple[str, ...] = ()

    @property
    def canonical_url(self) -> str | None:
        if self.username:
            return f"https://t.me/{self.username}"
        if self.chat_id is not None and self.chat_type in ("channel", "supergroup"):
            raw_id = str(abs(self.chat_id))
            internal_id = raw_id[3:] if raw_id.startswith("100") and len(raw_id) > 3 else raw_id
            return f"https://t.me/c/{internal_id}"
        return None


@dataclass(frozen=True)
class ForwardOrigin:
    """Original source metadata when a post was forwarded from another channel/user."""

    from_chat_id: int | None = None
    from_username: str | None = None
    from_title: str | None = None
    original_post_id: int | None = None
    original_url: str | None = None
    original_date: str | None = None
    hidden_sender_name: str | None = None


@dataclass(frozen=True)
class MediaSummary:
    """Read-only metadata summary for uninspected attached media or documents."""

    kind: str
    mime_type: str | None = None
    filename: str | None = None
    size_bytes: int | None = None
    duration_sec: int | None = None
    unread_notice: str = "Media not downloaded (read-only metadata mode)"


@dataclass(frozen=True)
class ExtractedLinks:
    """Links and Telegram handles passively extracted from post text/entities."""

    tme_handles: list[str] = field(default_factory=list)
    tme_invites: list[str] = field(default_factory=list)
    external_urls: list[str] = field(default_factory=list)


@dataclass
class TelegramMessage:
    """Normalized Telegram message with provenance, engagement, and search scoring."""

    chat: ChatRef
    message_id: int
    date: str
    url: str | None
    text: str
    sender_id: int | None = None
    sender_username: str | None = None
    sender_name: str | None = None
    is_channel_post: bool = False
    views: int | None = None
    forwards: int | None = None
    replies: int | None = None
    reactions_total: int | None = None
    reply_to_id: int | None = None
    topic_id: int | None = None
    forward_origin: ForwardOrigin | None = None
    media: MediaSummary | None = None
    links: ExtractedLinks | None = None
    source: MessageSource = "mtproto"
    match_info: dict[str, Any] | None = None
    also_posted_in: list[str] = field(default_factory=list)
    duplicate_count: int = 0


@dataclass(frozen=True)
class SearchPlan:
    """Transparent record of how a free-language search query was executed."""

    mode_used: str
    anchors_sent: list[str] = field(default_factory=list)
    filter_terms: list[str] = field(default_factory=list)
    rpc_count: int = 0
    web_requests: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode_used": self.mode_used,
            "anchors_sent": self.anchors_sent,
            "filter_terms": self.filter_terms,
            "rpc_count": self.rpc_count,
            "web_requests": self.web_requests,
            "notes": self.notes,
        }


class SearchBackend(Protocol):
    """Phase 2 extension seam for plugging in a local FTS5 / vector index backend."""

    async def get_channel_info(self, chat_ref: str) -> ChatRef: ...

    async def search_chat(
        self,
        chat_ref: str,
        query: str,
        *,
        limit: int = 20,
    ) -> list[TelegramMessage]: ...


def _extract_tme_path(raw: str) -> list[str] | None:
    cleaned = raw.strip()
    if "://" in cleaned or cleaned.startswith(("t.me/", "telegram.me/", "telegram.dog/")):
        if "://" not in cleaned:
            cleaned = f"https://{cleaned}"
        parsed = urllib.parse.urlsplit(cleaned)
        host = (parsed.hostname or "").lower()
        if host not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"):
            raise InputValidationError(
                f"Unsupported host {host!r}; only Telegram t.me URLs, @usernames, or numeric chat IDs are allowed."
            )
        return [seg for seg in parsed.path.split("/") if seg]
    return None


def normalize_username(raw: str) -> str:
    """Validate and normalize a public Telegram @username or t.me/<username> link."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise InputValidationError("Channel username must not be empty.")

    segments = _extract_tme_path(cleaned)
    if segments is not None:
        if not segments:
            raise InputValidationError(f"Missing channel username in URL: {raw!r}")
        if segments[0].startswith("+") or segments[0].lower() == "joinchat":
            raise InputValidationError(
                "Private invite links (t.me/+...) cannot be resolved or auto-joined in read-only mode."
            )
        if segments[0].lower() == "s":
            if len(segments) < 2:
                raise InputValidationError(f"Missing channel username in preview URL: {raw!r}")
            candidate = segments[1]
        elif segments[0].lower() == "c":
            raise InputValidationError(
                f"Private t.me/c/... links do not have a public @username; pass the numeric chat ID instead ({raw!r})."
            )
        elif segments[0].lower() in _RESERVED_TME_SEGMENTS:
            raise InputValidationError(f"Unsupported Telegram link type: {raw!r}")
        else:
            candidate = segments[0]
    else:
        candidate = cleaned.lstrip("@").strip()

    if not USERNAME_RE.fullmatch(candidate):
        raise InputValidationError(
            f"Invalid Telegram username {raw!r}. Must be 4-32 chars matching ^[A-Za-z][A-Za-z0-9_]{{3,31}}$."
        )
    return candidate.lower()


def parse_chat_target(raw: str) -> tuple[str, int | str]:
    """Parse `@username`, `t.me/...`, or numeric `chat_id` into `('id', int)` or `('username', str)`."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise InputValidationError("chat must not be empty.")
    if INT_ID_RE.fullmatch(cleaned):
        return ("id", int(cleaned))

    segments = _extract_tme_path(cleaned)
    if segments is not None:
        if not segments:
            raise InputValidationError(f"Missing chat target in URL: {raw!r}")
        if segments[0].lower() == "c" and len(segments) >= 2 and segments[1].isdigit():
            internal_id = segments[1]
            return ("id", int(f"-100{internal_id}"))
    return ("username", normalize_username(cleaned))


def parse_message_link(chat: str, message_id: int | None = None) -> tuple[str, int]:
    """Resolve `(chat_target, message_id)` from explicit params or a `t.me/.../<id>` link."""
    cleaned = (chat or "").strip()
    if not cleaned:
        raise InputValidationError("chat must not be empty.")

    segments = _extract_tme_path(cleaned)
    parsed_chat = cleaned
    parsed_msg_id = message_id

    if segments is not None:
        if not segments:
            raise InputValidationError(f"Missing chat/message in URL: {chat!r}")
        head = segments[0].lower()
        if head == "s" and len(segments) >= 2:
            parsed_chat = normalize_username(segments[1])
            if len(segments) >= 3 and segments[2].isdigit():
                parsed_msg_id = int(segments[2]) if parsed_msg_id is None else parsed_msg_id
        elif head == "c" and len(segments) >= 2 and segments[1].isdigit():
            parsed_chat = f"-100{segments[1]}"
            if len(segments) >= 3 and segments[2].isdigit():
                parsed_msg_id = int(segments[2]) if parsed_msg_id is None else parsed_msg_id
        elif head in _RESERVED_TME_SEGMENTS or head.startswith("+"):
            raise InputValidationError(f"Unsupported Telegram link format: {chat!r}")
        else:
            parsed_chat = normalize_username(segments[0])
            if len(segments) >= 2 and segments[1].isdigit():
                parsed_msg_id = int(segments[1]) if parsed_msg_id is None else parsed_msg_id

    if parsed_msg_id is None or parsed_msg_id <= 0:
        raise InputValidationError(
            "message_id must be a positive integer (or included in a t.me/<channel>/<id> link)."
        )
    return (parsed_chat, int(parsed_msg_id))


def parse_iso_datetime(value: str, *, end_of_day: bool = False) -> datetime | None:
    """Parse an ISO-8601 date (`YYYY-MM-DD`) or datetime string into UTC `datetime`."""
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    is_date_only = len(normalized) == 10 and normalized[4] == "-" and normalized[7] == "-"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise InputValidationError(
            f"Invalid ISO-8601 date/datetime {value!r}. Expected e.g. '2026-12-01' or '2026-12-01T12:00:00Z'."
        ) from exc

    if is_date_only and end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_message_url(chat: ChatRef, message_id: int) -> str | None:
    """Build canonical `https://t.me/...` post link from normalized chat & message ID."""
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    if chat.chat_id is not None and chat.chat_type in ("channel", "supergroup"):
        raw_id = str(abs(chat.chat_id))
        internal_id = raw_id[3:] if raw_id.startswith("100") and len(raw_id) > 3 else raw_id
        return f"https://t.me/c/{internal_id}/{message_id}"
    return None
