# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.0.0",
#   "httpx>=0.27.0",
#   "beautifulsoup4>=4.12.0",
#   "telethon>=1.43.0",
#   "python-socks[asyncio]>=2.4.0",
# ]
# ///
"""MCPX stdio MCP server for strictly read-only $0 Telegram intelligence research.

Launched by mcpx-gateway via `uv run --script /servers/telegram/server.py` and
exposed behind Caddy HTTPS + Bearer/OAuth auth at `/telegram/mcp`. Combines
anonymous `t.me/s/` reading with read-only MTProto and logs to `<MCPX_LOG_DIR>/servers/telegram.log`.
"""

from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from cache import TelegramCache
from formatting import TRUST_BOUNDARY, format_chat, format_message, scrub_secrets
from models import (
    ChatRef,
    InputValidationError,
    RateLimitError,
    SERVER_NAME,
    SearchPlan,
    TelegramMessage,
    TelegramServerError,
    WebPreviewUnavailableError,
    normalize_username,
    parse_chat_target,
    parse_iso_datetime,
    parse_message_link,
)
from mtproto import MTProtoClient
from query_engine import (
    dedupe_reposts as dedupe_repost_messages,
    extract_concepts,
    plan_server_anchors,
    score_and_rank_messages,
)
from rate_limit import RateLimiter
from web_preview import WebPreviewClient

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
MAX_LIMIT = 50
MAX_LIST_CHATS_LIMIT = 200
MAX_CONTEXT_WINDOW = 20
MAX_PUBLIC_CHANNELS = 6
MAX_ANCHOR_QUERIES = 4
MAX_DISCOVER_QUERIES = 3
MAX_LEAD_SAMPLE = 100


def _configure_logging() -> logging.Logger:
    log = logging.getLogger(SERVER_NAME)
    log.setLevel(logging.INFO)
    log.propagate = False

    if log.handlers:
        return log

    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    log.addHandler(stderr_handler)

    log_dir = Path((os.environ.get("MCPX_LOG_DIR") or "").strip() or "/var/log/mcpx")
    log_file = log_dir / "servers" / f"{SERVER_NAME}.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)
    except OSError as exc:
        log.warning("File logging disabled (%s): %s", log_file, exc)

    # Silence verbose third-party transport logs to prevent trace flooding or credential leaks.
    for noisy in ("telethon", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return log


logger = _configure_logging()

_cache = TelegramCache()
_rate_limiter = RateLimiter(_cache)
_web = WebPreviewClient(_cache, _rate_limiter)
_mtproto = MTProtoClient(_cache, _rate_limiter)


@asynccontextmanager
async def _lifespan(_server: MCPServer):
    try:
        yield
    finally:
        await _web.close()
        await _mtproto.close()
        _cache.close()


mcp = MCPServer(SERVER_NAME, lifespan=_lifespan)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _raise_tool_error(action: str, exc: Exception) -> None:
    if isinstance(exc, ToolError):
        raise exc
    if isinstance(exc, TelegramServerError):
        detail = scrub_secrets(str(exc))
        logger.warning("%s failed (%s): %s", action, type(exc).__name__, detail)
        raise ToolError(detail) from exc
    detail = scrub_secrets(str(exc)) or type(exc).__name__
    logger.exception("%s unexpected error (%s)", action, type(exc).__name__)
    raise ToolError(f"{action} failed: {detail}") from exc


def _filter_by_dates(
    messages: list[TelegramMessage],
    min_dt: datetime | None,
    max_dt: datetime | None,
) -> list[TelegramMessage]:
    if min_dt is None and max_dt is None:
        return messages
    out: list[TelegramMessage] = []
    for msg in messages:
        if not msg.date:
            continue
        parsed = parse_iso_datetime(msg.date)
        if parsed is None:
            continue
        if min_dt is not None and parsed < min_dt:
            continue
        if max_dt is not None and parsed > max_dt:
            continue
        out.append(msg)
    return out


def _filter_web_media(messages: list[TelegramMessage], media_filter: str) -> list[TelegramMessage]:
    if media_filter == "all":
        return messages
    out: list[TelegramMessage] = []
    for msg in messages:
        if media_filter == "links":
            if (msg.links and (msg.links.external_urls or msg.links.tme_handles)) or (
                msg.media and msg.media.kind == "webpage"
            ):
                out.append(msg)
        elif media_filter == "documents":
            if msg.media and msg.media.kind == "document":
                out.append(msg)
        elif media_filter == "photos":
            if msg.media and msg.media.kind == "photo":
                out.append(msg)
        elif media_filter == "video":
            if msg.media and msg.media.kind == "video":
                out.append(msg)
        elif media_filter == "voice":
            if msg.media and msg.media.kind in ("voice", "audio"):
                out.append(msg)
    return out


def _oldest_dt_in_messages(messages: list[TelegramMessage]) -> datetime | None:
    oldest: datetime | None = None
    for msg in messages:
        if not msg.date:
            continue
        try:
            dt = parse_iso_datetime(msg.date)
        except InputValidationError:
            continue
        if dt is not None and (oldest is None or dt < oldest):
            oldest = dt
    return oldest


def _can_try_web(chat: str, source: Literal["auto", "web", "mtproto"]) -> tuple[bool, str | None]:
    if source == "mtproto":
        return False, None
    kind, val = parse_chat_target(chat)
    if kind != "username":
        if source == "web":
            raise InputValidationError(
                "Web preview (`source='web'`) requires a public @username or t.me/<username> URL, not a numeric chat_id."
            )
        return False, None
    username = str(val)
    if source == "auto" and _cache.is_joined(username=username) and _mtproto.is_configured():
        return False, username
    return True, username


@mcp.tool()
async def get_status() -> dict[str, Any]:
    """Return read-only status, MTProto configuration, SQLite cache stats, and rate-limit headroom."""
    return {
        "server": SERVER_NAME,
        "read_only": True,
        "paid_features_enabled": False,
        "web_preview_enabled": True,
        "mtproto": _mtproto.status_snapshot(),
        "cache": _cache.get_stats(),
        "rate_limits": _rate_limiter.get_budget_status(),
    }


@mcp.tool()
async def list_joined_chats(
    query: str = "",
    chat_type: Literal["channels_and_groups", "channels", "groups", "all"] = "channels_and_groups",
    folder: str = "",
    refresh: bool = False,
    limit: int = 50,
    cursor: str = "",
) -> dict[str, Any]:
    """List joined Telegram channels, supergroups, and groups with folder tags (cached 30m).

    Excludes 1:1 DMs unless `TELEGRAM_INCLUDE_DMS=true` is configured.

    Args:
        query: Optional filter matching chat title, @username, or numeric ID.
        chat_type: Filter by `channels_and_groups`, `channels`, `groups`, or `all`.
        folder: Optional Telegram folder name filter (case-insensitive substring).
        refresh: Set True to force a fresh MTProto dialog sync (rate-limited to 1/5min).
        limit: Page size (clamped 1..200).
        cursor: Pagination offset from previous response's `next_cursor`.
    """
    try:
        clamped_limit = _clamp(limit, 1, MAX_LIST_CHATS_LIMIT)
        offset = 0
        if cursor.strip():
            if not cursor.strip().isdigit():
                raise InputValidationError(f"Invalid cursor {cursor!r}; expected numeric offset.")
            offset = int(cursor.strip())

        chats, refreshed = await _mtproto.ensure_dialogs(force_refresh=refresh)

        q_norm = query.strip().lower().lstrip("@")
        folder_norm = folder.strip().lower()
        filtered: list[ChatRef] = []
        for ch in chats:
            if chat_type == "channels_and_groups" and ch.chat_type not in ("channel", "supergroup", "group"):
                continue
            if chat_type == "channels" and ch.chat_type != "channel":
                continue
            if chat_type == "groups" and ch.chat_type not in ("supergroup", "group"):
                continue
            if folder_norm and not any(folder_norm in f.lower() for f in ch.folders):
                continue
            if q_norm:
                haystack = " ".join(
                    part for part in (ch.title or "", ch.username or "", str(ch.chat_id or "")) if part
                ).lower()
                if q_norm not in haystack:
                    continue
            filtered.append(ch)

        page = filtered[offset : offset + clamped_limit]
        next_offset = offset + len(page)
        has_next = next_offset < len(filtered)
        return {
            "count": len(page),
            "total_matching": len(filtered),
            "refreshed_from_telegram": refreshed,
            "chats": [format_chat(ch) for ch in page],
            "has_next_page": has_next,
            "next_cursor": str(next_offset) if has_next else "",
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("list_joined_chats", exc)
        raise


@mcp.tool()
async def search_joined_messages(
    query: str = "",
    anchor_queries: list[str] | None = None,
    filter_terms: list[str] | None = None,
    scope: Literal["all", "channels", "groups"] = "all",
    media_filter: Literal["all", "links", "documents", "photos", "video", "voice"] = "all",
    since: str = "",
    until: str = "",
    expand_hebrew: bool = True,
    dedupe_reposts: bool = True,
    limit: int = 20,
    cursor: str = "",
) -> dict[str, Any]:
    """Free-language search across joined Telegram channels and groups with Hebrew normalization & repost dedup.

    Extracts concept stems from natural-language queries, runs bounded anchor queries (<=4 RPCs)
    when needed to overcome Telegram's prefix-only matching, scores multi-concept coverage locally,
    and collapses duplicate copy-paste reposts into the primary source.

    Args:
        query: Natural-language or keyword query (Hebrew, English, or mixed).
        anchor_queries: Optional explicit search variants (max 4) overriding auto anchor expansion.
        filter_terms: Optional extra concept terms to prioritize/require during local reranking.
        scope: `all`, `channels` (broadcasts only), or `groups`.
        media_filter: `all`, `links`, `documents`, `photos`, `video`, or `voice`.
        since: Optional ISO-8601 start date/datetime (UTC if tz omitted).
        until: Optional ISO-8601 end date/datetime (UTC if tz omitted).
        expand_hebrew: Automatically expand sharpest Hebrew anchor across key proclitics (`ה/ב/ל`).
        dedupe_reposts: Collapse verbatim reposts into primary/earliest post with `also_posted_in`.
        limit: Max results returned (clamped 1..50).
        cursor: Pagination cursor (supported on single-anchor / unfiltered queries).
    """
    try:
        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        min_dt = parse_iso_datetime(since, end_of_day=False)
        max_dt = parse_iso_datetime(until, end_of_day=True)
        cleaned_query = query.strip()

        if anchor_queries is not None and len(anchor_queries) > MAX_ANCHOR_QUERIES:
            raise InputValidationError(
                f"anchor_queries exceeds maximum of {MAX_ANCHOR_QUERIES} variants to protect account rate limits."
            )
        if not cleaned_query and not anchor_queries and media_filter == "all":
            raise InputValidationError("Provide query, anchor_queries, or a non-'all' media_filter.")

        concepts = extract_concepts(cleaned_query, filter_terms=filter_terms)
        rpc_count = 0
        notes: list[str] = []

        # Exact server cursor pagination path when paging a single query.
        if cursor.strip() or (not cleaned_query and not anchor_queries):
            single_q = (anchor_queries[0] if anchor_queries else cleaned_query) if (cleaned_query or anchor_queries) else ""
            raw_msgs, next_cursor = await _mtproto.search_global(
                single_q,
                scope=scope,
                media_filter=media_filter,
                min_date=min_dt,
                max_date=max_dt,
                limit=clamped_limit,
                cursor=cursor,
            )
            rpc_count = 1
            ranked = (
                score_and_rank_messages(raw_msgs, concepts, require_any_match=False)
                if concepts
                else raw_msgs
            )
            if dedupe_reposts and len(ranked) > 1:
                ranked = dedupe_repost_messages(ranked)
            plan = SearchPlan(
                mode_used="server_paginated",
                anchors_sent=[single_q] if single_q else [],
                filter_terms=concepts,
                rpc_count=rpc_count,
                notes=notes,
            )
            return {
                "query": cleaned_query,
                "scope": scope,
                "media_filter": media_filter,
                "search_plan": plan.to_dict(),
                "count": len(ranked[:clamped_limit]),
                "messages": [format_message(m) for m in ranked[:clamped_limit]],
                "has_next_page": bool(next_cursor),
                "next_cursor": next_cursor,
                "_trust_boundary": TRUST_BOUNDARY,
            }

        anchors, concepts = plan_server_anchors(
            cleaned_query,
            anchor_queries=anchor_queries,
            filter_terms=filter_terms,
            expand_hebrew=expand_hebrew,
            max_queries=MAX_ANCHOR_QUERIES,
        )
        if not anchors:
            anchors = [cleaned_query]

        per_anchor_limit = min(50, max(clamped_limit * 2, 30))
        merged: dict[tuple[int | None, int], TelegramMessage] = {}
        single_cursor = ""
        for idx, anchor in enumerate(anchors):
            page_msgs, next_cur = await _mtproto.search_global(
                anchor,
                scope=scope,
                media_filter=media_filter,
                min_date=min_dt,
                max_date=max_dt,
                limit=per_anchor_limit,
                cursor="",
            )
            rpc_count += 1
            if idx == 0 and len(anchors) == 1:
                single_cursor = next_cur
            for m in page_msgs:
                key = (m.chat.chat_id, m.message_id)
                if key not in merged:
                    merged[key] = m

        candidates = list(merged.values())
        if concepts:
            ranked = score_and_rank_messages(
                candidates,
                concepts,
                require_any_match=(not anchor_queries),
            )
            if not ranked and candidates:
                notes.append("Telegram matched internally outside stripped stems; returning unranked candidate pool.")
                ranked = score_and_rank_messages(candidates, concepts, require_any_match=False)
        else:
            ranked = candidates

        if dedupe_reposts and len(ranked) > 1:
            ranked = dedupe_repost_messages(ranked)

        final_msgs = ranked[:clamped_limit]
        has_next = bool(single_cursor) and len(anchors) == 1
        if len(anchors) > 1:
            notes.append("Multi-anchor union ranked locally; refine with anchor_queries or `until` to go deeper.")

        plan = SearchPlan(
            mode_used="server_anchor_rerank",
            anchors_sent=anchors,
            filter_terms=concepts,
            rpc_count=rpc_count,
            notes=notes,
        )
        return {
            "query": cleaned_query,
            "scope": scope,
            "media_filter": media_filter,
            "search_plan": plan.to_dict(),
            "count": len(final_msgs),
            "messages": [format_message(m) for m in final_msgs],
            "has_next_page": has_next,
            "next_cursor": single_cursor if has_next else "",
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("search_joined_messages", exc)
        raise


@mcp.tool()
async def search_chat_messages(
    chat: str,
    query: str = "",
    anchor_queries: list[str] | None = None,
    filter_terms: list[str] | None = None,
    mode: Literal["auto", "window", "server"] = "auto",
    media_filter: Literal["all", "links", "documents", "photos", "video", "voice"] = "all",
    since: str = "",
    until: str = "",
    expand_hebrew: bool = True,
    limit: int = 20,
    cursor: str = "",
    source: Literal["auto", "web", "mtproto"] = "auto",
) -> dict[str, Any]:
    """Search or browse inside one joined or public unjoined Telegram chat/channel.

    In `window` mode, fetches the latest ~60-80 messages in 1-3 requests and runs full
    Hebrew/multilingual morphological matching locally (catching all proclitics/inflections).
    In `server` mode, runs anchor queries against Telegram history for deeper archival recall.
    For unjoined public channels, `source="auto"` uses anonymous `t.me/s/` web preview first.

    Args:
        chat: `@username`, `https://t.me/<username>`, or numeric `chat_id`.
        query: Optional natural-language or keyword query (leave empty to browse recent posts).
        anchor_queries: Optional explicit search variants (max 4) for `server` mode.
        filter_terms: Optional extra concept terms for local multi-concept reranking.
        mode: `auto` (window + automatic server fallback), `window` (recent scan), or `server` (deep history).
        media_filter: `all`, `links`, `documents`, `photos`, `video`, or `voice`.
        since: Optional ISO-8601 start date/datetime.
        until: Optional ISO-8601 end date/datetime.
        expand_hebrew: Expand Hebrew anchor prefixes in `server` mode.
        limit: Max messages returned (clamped 1..50).
        cursor: Pagination cursor (MTProto or web `before` post ID).
        source: `auto`, `web` (anonymous `t.me/s/`), or `mtproto`.
    """
    try:
        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        min_dt = parse_iso_datetime(since, end_of_day=False)
        max_dt = parse_iso_datetime(until, end_of_day=True)
        cleaned_query = query.strip()

        if anchor_queries is not None and len(anchor_queries) > MAX_ANCHOR_QUERIES:
            raise InputValidationError(
                f"anchor_queries exceeds maximum of {MAX_ANCHOR_QUERIES} variants."
            )

        concepts = extract_concepts(cleaned_query, filter_terms=filter_terms)
        try_web, web_user = _can_try_web(chat, source)

        # Avoid web path when explicit MTProto cursor or non-web media filter requires MTProto,
        # except simple integer `before` cursors work on web too.
        web_before: int | None = None
        if cursor.strip():
            if cursor.strip().isdigit() and try_web:
                web_before = int(cursor.strip())
            elif try_web and source == "auto":
                try_web = False

        notes: list[str] = []
        web_requests = 0
        rpc_count = 0

        if try_web and web_user is not None:
            try:
                effective_mode = mode
                if mode == "auto" and anchor_queries:
                    effective_mode = "server"

                if not cleaned_query and not anchor_queries:
                    chat_info, raw_msgs, next_before, http_calls = await _web.fetch_recent_window(
                        web_user,
                        max_messages=max(clamped_limit, 40),
                        before=web_before,
                        max_pages=2 if web_before is None else 1,
                    )
                    web_requests += http_calls
                    filtered = _filter_web_media(_filter_by_dates(raw_msgs, min_dt, max_dt), media_filter)
                    final_msgs = filtered[:clamped_limit]
                    plan = SearchPlan(
                        mode_used="web_browse",
                        filter_terms=concepts,
                        web_requests=web_requests,
                        notes=notes,
                    )
                    return {
                        "chat": format_chat(chat_info),
                        "query": "",
                        "search_plan": plan.to_dict(),
                        "count": len(final_msgs),
                        "messages": [format_message(m) for m in final_msgs],
                        "has_next_page": next_before is not None,
                        "next_cursor": str(next_before) if next_before is not None else "",
                        "_trust_boundary": TRUST_BOUNDARY,
                    }

                candidates_by_id: dict[int, TelegramMessage] = {}
                anchors_sent: list[str] = []
                chat_info: ChatRef | None = None
                next_before_out: int | None = None

                if effective_mode in ("auto", "window"):
                    chat_info, win_msgs, next_before_out, http_calls = await _web.fetch_recent_window(
                        web_user,
                        max_messages=60,
                        before=web_before,
                        max_pages=3 if web_before is None else 1,
                    )
                    web_requests += http_calls
                    for m in _filter_web_media(_filter_by_dates(win_msgs, min_dt, max_dt), media_filter):
                        candidates_by_id[m.message_id] = m

                need_server_search = effective_mode == "server"
                if effective_mode == "auto":
                    win_ranked = score_and_rank_messages(
                        list(candidates_by_id.values()),
                        concepts,
                        require_any_match=True,
                    )
                    oldest_dt = _oldest_dt_in_messages(list(candidates_by_id.values()))
                    window_misses_since = bool(min_dt and oldest_dt and min_dt < oldest_dt)
                    if not win_ranked or window_misses_since:
                        need_server_search = True
                        if window_misses_since:
                            notes.append("Requested `since` predates recent web window; queried archive via ?q=.")

                if need_server_search:
                    anchors, concepts = plan_server_anchors(
                        cleaned_query,
                        anchor_queries=anchor_queries,
                        filter_terms=filter_terms,
                        expand_hebrew=expand_hebrew,
                        max_queries=MAX_ANCHOR_QUERIES,
                    )
                    anchors_sent = anchors or ([cleaned_query] if cleaned_query else [])
                    for anchor in anchors_sent:
                        c_info, q_msgs, next_b, http_calls = await _web.fetch_recent_window(
                            web_user,
                            max_messages=40,
                            query=anchor,
                            before=web_before,
                            max_pages=2,
                        )
                        web_requests += http_calls
                        chat_info = c_info
                        if next_before_out is None:
                            next_before_out = next_b
                        for m in _filter_web_media(_filter_by_dates(q_msgs, min_dt, max_dt), media_filter):
                            candidates_by_id.setdefault(m.message_id, m)

                assert chat_info is not None
                all_cands = list(candidates_by_id.values())
                ranked = (
                    score_and_rank_messages(all_cands, concepts, require_any_match=(not anchor_queries))
                    if concepts
                    else sorted(all_cands, key=lambda m: m.message_id, reverse=True)
                )
                if concepts and not ranked and all_cands and anchors_sent:
                    ranked = score_and_rank_messages(all_cands, concepts, require_any_match=False)
                    notes.append("Returned preview matches outside strict stem set.")

                mode_label = (
                    "web_window+server"
                    if (effective_mode == "auto" and need_server_search)
                    else ("web_server" if effective_mode == "server" else "web_window")
                )
                plan = SearchPlan(
                    mode_used=mode_label,
                    anchors_sent=anchors_sent,
                    filter_terms=concepts,
                    web_requests=web_requests,
                    notes=notes,
                )
                return {
                    "chat": format_chat(chat_info),
                    "query": cleaned_query,
                    "search_plan": plan.to_dict(),
                    "count": len(ranked[:clamped_limit]),
                    "messages": [format_message(m) for m in ranked[:clamped_limit]],
                    "has_next_page": next_before_out is not None and not anchors_sent,
                    "next_cursor": str(next_before_out) if (next_before_out is not None and not anchors_sent) else "",
                    "_trust_boundary": TRUST_BOUNDARY,
                }
            except WebPreviewUnavailableError as web_exc:
                if source == "web":
                    raise
                if not _mtproto.is_configured():
                    raise WebPreviewUnavailableError(
                        f"{web_exc} (MTProto fallback is unavailable because TELEGRAM_SESSION_STRING is not configured.)"
                    ) from web_exc
                notes.append(f"t.me/s/ unavailable ({web_exc}); fell back to MTProto.")

        # MTProto execution path.
        if cursor.strip() or (not cleaned_query and not anchor_queries):
            chat_obj, raw_msgs, next_cur = await _mtproto.search_chat(
                chat,
                query=(anchor_queries[0] if anchor_queries else cleaned_query),
                media_filter=media_filter,
                min_date=min_dt,
                max_date=max_dt,
                limit=clamped_limit,
                cursor=cursor,
            )
            rpc_count += 1
            ranked = (
                score_and_rank_messages(raw_msgs, concepts, require_any_match=False)
                if concepts
                else raw_msgs
            )
            plan = SearchPlan(
                mode_used="mtproto_paginated",
                anchors_sent=[cleaned_query] if cleaned_query else [],
                filter_terms=concepts,
                rpc_count=rpc_count,
                web_requests=web_requests,
                notes=notes,
            )
            return {
                "chat": format_chat(chat_obj),
                "query": cleaned_query,
                "search_plan": plan.to_dict(),
                "count": len(ranked[:clamped_limit]),
                "messages": [format_message(m) for m in ranked[:clamped_limit]],
                "has_next_page": bool(next_cur),
                "next_cursor": next_cur,
                "_trust_boundary": TRUST_BOUNDARY,
            }

        effective_mode = "server" if (mode == "auto" and anchor_queries) else mode
        chat_obj: ChatRef | None = None
        candidates_by_id = {}
        anchors_sent = []
        single_cursor = ""

        if effective_mode in ("auto", "window") and media_filter == "all":
            chat_obj, win_msgs, _ = await _mtproto.search_chat(
                chat,
                query="",
                media_filter="all",
                min_date=min_dt,
                max_date=max_dt,
                limit=80,
                cursor="",
            )
            rpc_count += 1
            for m in win_msgs:
                candidates_by_id[m.message_id] = m

        need_server = effective_mode == "server" or media_filter != "all"
        if effective_mode == "auto" and not need_server:
            win_ranked = score_and_rank_messages(
                list(candidates_by_id.values()),
                concepts,
                require_any_match=True,
            )
            oldest_dt = _oldest_dt_in_messages(list(candidates_by_id.values()))
            if not win_ranked or (min_dt and oldest_dt and min_dt < oldest_dt):
                need_server = True

        if need_server:
            anchors, concepts = plan_server_anchors(
                cleaned_query,
                anchor_queries=anchor_queries,
                filter_terms=filter_terms,
                expand_hebrew=expand_hebrew,
                max_queries=MAX_ANCHOR_QUERIES,
            )
            anchors_sent = anchors or ([cleaned_query] if cleaned_query else [])
            for idx, anchor in enumerate(anchors_sent or [""]):
                c_obj, s_msgs, s_cur = await _mtproto.search_chat(
                    chat,
                    query=anchor,
                    media_filter=media_filter,
                    min_date=min_dt,
                    max_date=max_dt,
                    limit=min(50, max(clamped_limit * 2, 30)),
                    cursor="",
                )
                rpc_count += 1
                chat_obj = c_obj
                if idx == 0 and len(anchors_sent) <= 1:
                    single_cursor = s_cur
                for m in s_msgs:
                    candidates_by_id.setdefault(m.message_id, m)

        assert chat_obj is not None
        all_cands = list(candidates_by_id.values())
        ranked = (
            score_and_rank_messages(all_cands, concepts, require_any_match=(not anchor_queries))
            if concepts
            else sorted(all_cands, key=lambda m: m.message_id, reverse=True)
        )
        if concepts and not ranked and all_cands and anchors_sent:
            ranked = score_and_rank_messages(all_cands, concepts, require_any_match=False)
            notes.append("Returned MTProto matches outside strict stem set.")

        plan = SearchPlan(
            mode_used="mtproto_window+server" if (effective_mode == "auto" and need_server) else f"mtproto_{effective_mode}",
            anchors_sent=anchors_sent,
            filter_terms=concepts,
            rpc_count=rpc_count,
            web_requests=web_requests,
            notes=notes,
        )
        has_next = bool(single_cursor) and len(anchors_sent) <= 1
        return {
            "chat": format_chat(chat_obj),
            "query": cleaned_query,
            "search_plan": plan.to_dict(),
            "count": len(ranked[:clamped_limit]),
            "messages": [format_message(m) for m in ranked[:clamped_limit]],
            "has_next_page": has_next,
            "next_cursor": single_cursor if has_next else "",
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("search_chat_messages", exc)
        raise


@mcp.tool()
async def search_public_channels(
    channels: list[str],
    query: str = "",
    filter_terms: list[str] | None = None,
    mode: Literal["auto", "window", "server"] = "auto",
    since: str = "",
    until: str = "",
    expand_hebrew: bool = True,
    dedupe_reposts: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Free ($0) anonymous free-language search across 1-6 unjoined public Telegram channels via `t.me/s/`.

    Uses zero MTProto quota and zero risk to the research account. Combines recent window scans
    and/or `?q=` archive searches across the specified channels with Hebrew-aware local reranking
    and cross-channel copy-paste repost deduplication.

    Args:
        channels: List of 1-6 public `@username`s or `t.me/<username>` links.
        query: Natural-language or keyword query (leave empty to pull combined recent posts).
        filter_terms: Optional extra concept terms for local multi-concept reranking.
        mode: `auto` (recent window + `?q=` fallback), `window` (recent ~40 posts/channel), or `server` (`?q=`).
        since: Optional ISO-8601 start date/datetime.
        until: Optional ISO-8601 end date/datetime.
        expand_hebrew: Expand sharpest Hebrew anchor in `server` fallback mode.
        dedupe_reposts: Collapse verbatim reposts across channels into `also_posted_in`.
        limit: Max combined messages returned (clamped 1..50).
    """
    try:
        if not channels:
            raise InputValidationError("channels must contain 1 to 6 public channel handles.")
        normalized_channels: list[str] = []
        seen_ch: set[str] = set()
        for raw in channels:
            norm = normalize_username(raw)
            if norm not in seen_ch:
                seen_ch.add(norm)
                normalized_channels.append(norm)
        if len(normalized_channels) > MAX_PUBLIC_CHANNELS:
            raise InputValidationError(
                f"Too many channels ({len(normalized_channels)}); max is {MAX_PUBLIC_CHANNELS} per call."
            )

        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        min_dt = parse_iso_datetime(since, end_of_day=False)
        max_dt = parse_iso_datetime(until, end_of_day=True)
        cleaned_query = query.strip()

        max_anchors = 4 if len(normalized_channels) <= 2 else 2
        anchors, concepts = plan_server_anchors(
            cleaned_query,
            filter_terms=filter_terms,
            expand_hebrew=expand_hebrew,
            max_queries=max_anchors,
        )
        window_pages = 3 if len(normalized_channels) <= 2 else 2

        collected: list[TelegramMessage] = []
        channel_errors: list[dict[str, str]] = []
        searched_chats: list[dict[str, Any]] = []
        web_requests = 0
        anchors_actually_sent: list[str] = []

        for username in normalized_channels:
            per_ch_msgs: dict[int, TelegramMessage] = {}
            ch_info: ChatRef | None = None
            try:
                if mode in ("auto", "window") or not cleaned_query:
                    ch_info, win_msgs, _, calls = await _web.fetch_recent_window(
                        username,
                        max_messages=window_pages * 20,
                        max_pages=window_pages,
                    )
                    web_requests += calls
                    for m in _filter_by_dates(win_msgs, min_dt, max_dt):
                        per_ch_msgs[m.message_id] = m

                need_archive = (mode == "server" and bool(cleaned_query))
                if mode == "auto" and cleaned_query:
                    win_hits = score_and_rank_messages(
                        list(per_ch_msgs.values()),
                        concepts,
                        require_any_match=True,
                    )
                    oldest_dt = _oldest_dt_in_messages(list(per_ch_msgs.values()))
                    if not win_hits or (min_dt and oldest_dt and min_dt < oldest_dt):
                        need_archive = True

                if need_archive:
                    for anchor in anchors or [cleaned_query]:
                        if anchor not in anchors_actually_sent:
                            anchors_actually_sent.append(anchor)
                        ch_info, q_msgs, _, calls = await _web.fetch_recent_window(
                            username,
                            max_messages=40,
                            query=anchor,
                            max_pages=2,
                        )
                        web_requests += calls
                        for m in _filter_by_dates(q_msgs, min_dt, max_dt):
                            per_ch_msgs.setdefault(m.message_id, m)

                if ch_info is not None:
                    searched_chats.append(format_chat(ch_info))
                collected.extend(per_ch_msgs.values())
            except TelegramServerError as exc:
                channel_errors.append({"channel": f"@{username}", "error": scrub_secrets(str(exc))})

        if not searched_chats and channel_errors:
            raise WebPreviewUnavailableError(
                "All requested channels failed web preview lookup: "
                + "; ".join(f"{e['channel']}: {e['error']}" for e in channel_errors)
            )

        if concepts:
            ranked = score_and_rank_messages(collected, concepts, require_any_match=True)
            notes: list[str] = []
            if not ranked and collected and anchors_actually_sent:
                ranked = score_and_rank_messages(collected, concepts, require_any_match=False)
                notes.append("Returned ?q= archive candidates outside strict stem matches.")
        else:
            ranked = sorted(collected, key=lambda m: m.date or "", reverse=True)
            notes = []

        if dedupe_reposts and len(ranked) > 1:
            ranked = dedupe_repost_messages(ranked)

        final_msgs = ranked[:clamped_limit]
        plan = SearchPlan(
            mode_used=f"public_web_{mode}",
            anchors_sent=anchors_actually_sent,
            filter_terms=concepts,
            web_requests=web_requests,
            notes=notes,
        )
        result: dict[str, Any] = {
            "query": cleaned_query,
            "channels_searched": searched_chats,
            "search_plan": plan.to_dict(),
            "count": len(final_msgs),
            "messages": [format_message(m) for m in final_msgs],
            "_trust_boundary": TRUST_BOUNDARY,
        }
        if channel_errors:
            result["channel_errors"] = channel_errors
        return result
    except Exception as exc:
        _raise_tool_error("search_public_channels", exc)
        raise


@mcp.tool()
async def get_message_context(
    chat: str,
    message_id: int | None = None,
    before: int = 5,
    after: int = 5,
    source: Literal["auto", "web", "mtproto"] = "auto",
) -> dict[str, Any]:
    """Read a specific Telegram message together with surrounding `before` and `after` posts.

    Accepts either `(chat, message_id)` or a full `https://t.me/<channel>/<id>` link in `chat`.

    Args:
        chat: `@username`, `t.me/.../<id>` URL, or numeric `chat_id`.
        message_id: Message ID (optional when `chat` is a full `t.me/.../<id>` post URL).
        before: Number of older messages before target (clamped 0..20).
        after: Number of newer messages after target (clamped 0..20).
        source: `auto`, `web`, or `mtproto`.
    """
    try:
        resolved_chat, resolved_msg_id = parse_message_link(chat, message_id)
        clamped_before = _clamp(before, 0, MAX_CONTEXT_WINDOW)
        clamped_after = _clamp(after, 0, MAX_CONTEXT_WINDOW)
        try_web, web_user = _can_try_web(resolved_chat, source)

        if try_web and web_user is not None:
            try:
                chat_info, ctx_msgs, _ = await _web.fetch_message_context(
                    web_user,
                    resolved_msg_id,
                    before=clamped_before,
                    after=clamped_after,
                )
                return {
                    "chat": format_chat(chat_info),
                    "target_message_id": resolved_msg_id,
                    "source": "web_preview",
                    "count": len(ctx_msgs),
                    "messages": [format_message(m, max_chars=2500) for m in ctx_msgs],
                    "_trust_boundary": TRUST_BOUNDARY,
                }
            except WebPreviewUnavailableError as web_exc:
                if source == "web":
                    raise
                if not _mtproto.is_configured():
                    raise WebPreviewUnavailableError(
                        f"{web_exc} (MTProto fallback requires TELEGRAM_SESSION_STRING.)"
                    ) from web_exc

        chat_info, ctx_msgs = await _mtproto.get_message_context(
            resolved_chat,
            resolved_msg_id,
            before=clamped_before,
            after=clamped_after,
        )
        return {
            "chat": format_chat(chat_info),
            "target_message_id": resolved_msg_id,
            "source": "mtproto",
            "count": len(ctx_msgs),
            "messages": [format_message(m, max_chars=2500) for m in ctx_msgs],
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("get_message_context", exc)
        raise


@mcp.tool()
async def get_post_comments(
    chat: str,
    message_id: int | None = None,
    limit: int = 20,
    cursor: str = "",
) -> dict[str, Any]:
    """Fetch discussion comments / thread replies for a Telegram channel post or forum topic.

    Returns a non-fatal `comments_available: false` status when the channel has no linked
    discussion group. Accepts a full `https://t.me/<channel>/<id>` link in `chat`.

    Args:
        chat: `@username`, `t.me/.../<id>` URL, or numeric `chat_id`.
        message_id: Post ID (optional if encoded in `chat` URL).
        limit: Max comments per page (clamped 1..50).
        cursor: Optional pagination cursor from previous `next_cursor`.
    """
    try:
        resolved_chat, resolved_msg_id = parse_message_link(chat, message_id)
        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        chat_obj, comments, next_cur, available = await _mtproto.get_post_comments(
            resolved_chat,
            resolved_msg_id,
            limit=clamped_limit,
            cursor=cursor,
        )
        result: dict[str, Any] = {
            "chat": format_chat(chat_obj),
            "post_id": resolved_msg_id,
            "comments_available": available,
            "count": len(comments),
            "comments": [format_message(c) for c in comments],
            "has_next_page": bool(next_cur),
            "next_cursor": next_cur,
            "_trust_boundary": TRUST_BOUNDARY,
        }
        if not available:
            result["note"] = "Channel post has no linked discussion group or replies are disabled."
        return result
    except Exception as exc:
        _raise_tool_error("get_post_comments", exc)
        raise


@mcp.tool()
async def get_channel_info(
    chat: str,
    source: Literal["auto", "web", "mtproto"] = "auto",
) -> dict[str, Any]:
    """Get profile metadata for a Telegram channel or group (title, bio, subscribers, flags, canonical URL).

    Uses anonymous `t.me/s/` web preview first for unjoined public `@username`s when `source="auto"`.

    Args:
        chat: `@username`, `https://t.me/<username>`, or numeric `chat_id`.
        source: `auto`, `web`, or `mtproto`.
    """
    try:
        try_web, web_user = _can_try_web(chat, source)
        if try_web and web_user is not None:
            try:
                info = await _web.fetch_channel_info(web_user)
                return {
                    "source": "web_preview",
                    "chat": format_chat(info, include_bio=True),
                    "_trust_boundary": TRUST_BOUNDARY,
                }
            except WebPreviewUnavailableError as web_exc:
                if source == "web":
                    raise
                if not _mtproto.is_configured():
                    raise WebPreviewUnavailableError(
                        f"{web_exc} (MTProto fallback requires TELEGRAM_SESSION_STRING.)"
                    ) from web_exc

        info = await _mtproto.get_channel_info(chat)
        return {
            "source": "mtproto",
            "chat": format_chat(info, include_bio=True),
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("get_channel_info", exc)
        raise


@mcp.tool()
async def discover_channels(
    query: str = "",
    queries: list[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search Telegram's public global directory for public channels and supergroups.

    Supports up to 3 keyword variants (e.g., Hebrew + English) executed serially and merged.
    Discovered channels are returned strictly for human review (never auto-joined).

    Args:
        query: Single topic, organization, or handle keyword.
        queries: Optional list of 1-3 keyword variants (e.g., `["כנסת", "Knesset"]`).
        limit: Max results per variant / final capped count (clamped 1..25).
    """
    try:
        clamped_limit = _clamp(limit, 1, 25)
        variants: list[str] = []
        seen_q: set[str] = set()
        for raw in (queries or ([query] if query.strip() else [])):
            cleaned = str(raw).strip()
            if cleaned and cleaned.lower() not in seen_q:
                seen_q.add(cleaned.lower())
                variants.append(cleaned)
        if not variants:
            raise InputValidationError("Provide a non-empty `query` or `queries` list.")
        if len(variants) > MAX_DISCOVER_QUERIES:
            raise InputValidationError(
                f"Too many discovery queries ({len(variants)}); max is {MAX_DISCOVER_QUERIES}."
            )

        merged: dict[int, ChatRef] = {}
        hit_counts: Counter[int] = Counter()
        for variant in variants:
            found = await _mtproto.discover_channels(variant, limit=clamped_limit)
            for ch in found:
                if ch.chat_id is None:
                    continue
                hit_counts[ch.chat_id] += 1
                if ch.chat_id not in merged:
                    merged[ch.chat_id] = ch

        ordered = sorted(
            merged.values(),
            key=lambda c: (hit_counts[c.chat_id or 0], c.subscribers or 0),
            reverse=True,
        )[:clamped_limit]

        return {
            "queries": variants,
            "count": len(ordered),
            "channels": [format_chat(ch) for ch in ordered],
            "note": "Read-only mode: review discovered channels and approve manually before joining.",
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("discover_channels", exc)
        raise


@mcp.tool()
async def get_similar_channels(
    chat: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Find similarly themed public channels via Telegram's free subscriber-overlap recommendations.

    Args:
        chat: Seed public channel (`@username`, `t.me/...`, or `chat_id`). Leave empty for
            recommendations across all channels the research account has joined.
        limit: Max similar channels to return (clamped 1..50).
    """
    try:
        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        channels, truncated_free = await _mtproto.get_similar_channels(chat.strip())
        sliced = channels[:clamped_limit]
        return {
            "seed_chat": chat.strip() or "(joined_account_channels)",
            "truncated_by_free_tier": truncated_free,
            "count": len(sliced),
            "channels": [format_chat(ch) for ch in sliced],
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("get_similar_channels", exc)
        raise


@mcp.tool()
async def extract_channel_leads(
    chat: str,
    sample_messages: int = 50,
    source: Literal["auto", "web", "mtproto"] = "auto",
) -> dict[str, Any]:
    """Surface channel leads from recent posts: ranked `fwd_from` primary sources, `t.me/` mentions, and invite links.

    Uses zero extra `resolveUsername` RPCs; reads unjoined public channels anonymously via
    `t.me/s/` when `source="auto"`.

    Args:
        chat: Target channel/group (`@username`, `t.me/...`, or `chat_id`).
        sample_messages: Number of recent posts to inspect (clamped 1..100).
        source: `auto`, `web`, or `mtproto`.
    """
    try:
        clamped_sample = _clamp(sample_messages, 1, MAX_LEAD_SAMPLE)
        try_web, web_user = _can_try_web(chat, source)

        chat_info: ChatRef
        messages: list[TelegramMessage]
        used_source: str

        if try_web and web_user is not None:
            try:
                chat_info, messages, _, _ = await _web.fetch_recent_window(
                    web_user,
                    max_messages=clamped_sample,
                    max_pages=min(5, (clamped_sample + 19) // 20),
                )
                used_source = "web_preview"
            except WebPreviewUnavailableError as web_exc:
                if source == "web":
                    raise
                if not _mtproto.is_configured():
                    raise WebPreviewUnavailableError(
                        f"{web_exc} (MTProto fallback requires TELEGRAM_SESSION_STRING.)"
                    ) from web_exc
                chat_info, messages, _ = await _mtproto.search_chat(chat, query="", limit=clamped_sample)
                used_source = "mtproto"
        else:
            chat_info, messages, _ = await _mtproto.search_chat(chat, query="", limit=clamped_sample)
            used_source = "mtproto"

        self_username = (chat_info.username or "").lower()
        fwd_counts: Counter[str] = Counter()
        fwd_meta: dict[str, dict[str, Any]] = {}
        mention_counts: Counter[str] = Counter()
        invite_counts: Counter[str] = Counter()

        for msg in messages:
            if msg.forward_origin is not None:
                fwd = msg.forward_origin
                key = (
                    f"u:{fwd.from_username.lower()}"
                    if fwd.from_username
                    else (f"id:{fwd.from_chat_id}" if fwd.from_chat_id else f"name:{fwd.from_title or fwd.hidden_sender_name or 'unknown'}")
                )
                fwd_counts[key] += 1
                if key not in fwd_meta:
                    fwd_meta[key] = {
                        k: v
                        for k, v in {
                            "from_chat_id": fwd.from_chat_id,
                            "from_username": fwd.from_username,
                            "from_title": fwd.from_title or fwd.hidden_sender_name,
                            "sample_original_url": fwd.original_url,
                            "already_joined": _cache.is_joined(
                                chat_id=fwd.from_chat_id,
                                username=fwd.from_username,
                            ),
                        }.items()
                        if v is not None
                    }

            if msg.links:
                for handle in msg.links.tme_handles:
                    clean_h = handle.lstrip("@").lower()
                    if clean_h and clean_h != self_username:
                        mention_counts[f"@{clean_h}"] += 1
                for invite in msg.links.tme_invites:
                    invite_counts[invite] += 1

        forwarded_sources = [
            {**fwd_meta[key], "forward_count": count}
            for key, count in fwd_counts.most_common(25)
        ]
        mentioned_handles = [
            {
                "username": handle.lstrip("@"),
                "url": f"https://t.me/{handle.lstrip('@')}",
                "mention_count": count,
                "already_joined": _cache.is_joined(username=handle.lstrip("@")),
            }
            for handle, count in mention_counts.most_common(30)
        ]
        invite_links = [
            {
                "invite_url": url,
                "mention_count": count,
                "requires_human_approval": True,
            }
            for url, count in invite_counts.most_common(20)
        ]

        return {
            "chat": format_chat(chat_info),
            "source": used_source,
            "messages_inspected": len(messages),
            "forwarded_sources": forwarded_sources,
            "mentioned_handles": mentioned_handles,
            "invite_links": invite_links,
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("extract_channel_leads", exc)
        raise


@mcp.tool()
async def search_public_hashtags(
    hashtag: str,
    limit: int = 20,
    cursor: str = "",
) -> dict[str, Any]:
    """Free ($0) global search across ALL public Telegram channels by exact `#hashtag` or `$cashtag`.

    Includes unjoined public channels across Telegram without Telegram Premium or Stars.

    Args:
        hashtag: Exact tag to search (with or without leading `#`, e.g. `"בחירות"` or `"$TON"`).
        limit: Max posts per page (clamped 1..50).
        cursor: Optional pagination cursor from previous `next_cursor`.
    """
    try:
        clamped_limit = _clamp(limit, 1, MAX_LIMIT)
        msgs, next_cur = await _mtproto.search_public_hashtags(
            hashtag,
            limit=clamped_limit,
            cursor=cursor,
        )
        return {
            "hashtag": hashtag.strip().lstrip("#"),
            "count": len(msgs),
            "messages": [format_message(m) for m in msgs],
            "has_next_page": bool(next_cur),
            "next_cursor": next_cur,
            "_trust_boundary": TRUST_BOUNDARY,
        }
    except Exception as exc:
        _raise_tool_error("search_public_hashtags", exc)
        raise


if __name__ == "__main__":
    logger.info(
        "Starting %s MCP server (read_only=true, mtproto_configured=%s)",
        SERVER_NAME,
        _mtproto.is_configured(),
    )
    mcp.run(transport="stdio")
