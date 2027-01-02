"""Anonymous `https://t.me/s/<username>` web-preview fetcher and HTML parser.

Fits into MCPX as the zero-risk, zero-cost public channel reader under
`servers/telegram/`, reading public channel headers, messages, views, forwards,
and media flags over HTTPS without spending MTProto rate limits.
"""

from __future__ import annotations

import logging
import re
from typing import Any
import urllib.parse

from bs4 import BeautifulSoup, Tag
import httpx

from cache import TelegramCache
from formatting import extract_links_from_text
from models import (
    ChatRef,
    ForwardOrigin,
    MediaSummary,
    SERVER_NAME,
    TelegramMessage,
    WebPreviewUnavailableError,
    normalize_username,
)
from rate_limit import RateLimiter

logger = logging.getLogger(SERVER_NAME)

WEB_PREVIEW_BASE = "https://t.me/s/"
REQUEST_TIMEOUT_SECONDS = 20.0
ALLOWED_REDIRECT_HOSTS = frozenset({"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"})
_COMPACT_COUNT_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmbKMB])?\s*$")
_POST_HREF_RE = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/(\d+)", re.IGNORECASE)


def parse_compact_count(raw: str | None) -> int | None:
    """Parse human-readable counters such as `'8.94M'`, `'15.5K'`, or `'1 234'`."""
    if not raw:
        return None
    cleaned = raw.replace(",", "").replace(" ", "").strip()
    match = _COMPACT_COUNT_RE.match(cleaned)
    if not match:
        digits = re.sub(r"[^\d]", "", cleaned)
        return int(digits) if digits else None
    val = float(match.group(1))
    suffix = (match.group(2) or "").upper()
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(suffix, 1)
    return int(round(val * mult))


def _extract_text_preserving_breaks(node: Tag | None) -> tuple[str, list[str]]:
    if node is None:
        return "", []
    hrefs: list[str] = []
    for anchor in node.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        if href:
            hrefs.append(href)
    # Replace <br> elements with newlines on a lightweight string clone.
    for br in node.find_all("br"):
        br.replace_with("\n")
    raw_text = node.get_text()
    lines = [line.rstrip() for line in raw_text.splitlines()]
    return "\n".join(lines).strip(), hrefs


def _parse_channel_header(soup: BeautifulSoup, username: str, joined: bool) -> ChatRef | None:
    info = soup.select_one(".tgme_channel_info")
    if info is None:
        return None
    title_el = info.select_one(".tgme_channel_info_header_title")
    bio_el = info.select_one(".tgme_channel_info_description")
    verified = bool(info.select_one(".verified-icon"))
    scam = bool(info.select_one(".scam-icon, .tgme_channel_info_header_scam"))

    subscribers: int | None = None
    for counter in info.select(".tgme_channel_info_counter"):
        counter_text = counter.get_text(" ", strip=True)
        if "subscriber" in counter_text.lower() or "member" in counter_text.lower():
            value_el = counter.select_one(".counter_value")
            subscribers = parse_compact_count(value_el.get_text(strip=True) if value_el else counter_text)
            break

    return ChatRef(
        chat_id=None,
        username=username,
        title=title_el.get_text(" ", strip=True) if title_el else username,
        chat_type="channel",
        joined=joined,
        subscribers=subscribers,
        bio=bio_el.get_text(" ", strip=True) if bio_el else None,
        verified=verified,
        scam=scam,
    )


def _detect_media(msg_el: Tag) -> MediaSummary | None:
    if msg_el.select_one(".tgme_widget_message_document_title, .tgme_widget_message_document_wrap"):
        doc_title = msg_el.select_one(".tgme_widget_message_document_title")
        doc_extra = msg_el.select_one(".tgme_widget_message_document_extra")
        return MediaSummary(
            kind="document",
            filename=doc_title.get_text(" ", strip=True) if doc_title else None,
            mime_type=doc_extra.get_text(" ", strip=True) if doc_extra else None,
        )
    if msg_el.select_one(".tgme_widget_message_voice_player, .tgme_widget_message_voice_duration"):
        return MediaSummary(kind="voice")
    if msg_el.select_one(".tgme_widget_message_roundvideo_player"):
        return MediaSummary(kind="video", mime_type="video/round_note")
    if msg_el.select_one(".tgme_widget_message_video_player, .tgme_widget_message_video"):
        return MediaSummary(kind="video")
    if msg_el.select_one(".tgme_widget_message_photo_wrap, .tgme_widget_message_photo"):
        return MediaSummary(kind="photo")
    if msg_el.select_one(".tgme_widget_message_poll"):
        return MediaSummary(kind="poll")
    if msg_el.select_one(".tgme_widget_message_sticker"):
        return MediaSummary(kind="sticker")
    if msg_el.select_one(".tgme_widget_message_link_preview"):
        return MediaSummary(kind="webpage")
    return None


def _parse_forward(msg_el: Tag) -> ForwardOrigin | None:
    fwd_el = msg_el.select_one(".tgme_widget_message_forwarded_from, .tgme_widget_message_forwarded_from_name")
    if fwd_el is None:
        return None
    title = fwd_el.get_text(" ", strip=True)
    link_el = fwd_el if fwd_el.name == "a" else fwd_el.select_one("a[href]")
    href = str(link_el.get("href") or "") if link_el else ""
    from_user: str | None = None
    orig_id: int | None = None
    orig_url: str | None = None
    if href:
        match = _POST_HREF_RE.search(href)
        if match:
            from_user = match.group(1).lower()
            orig_id = int(match.group(2))
            orig_url = f"https://t.me/{from_user}/{orig_id}"
        else:
            try:
                from_user = normalize_username(href)
                orig_url = f"https://t.me/{from_user}"
            except Exception:
                pass
    return ForwardOrigin(
        from_username=from_user,
        from_title=title or None,
        original_post_id=orig_id,
        original_url=orig_url,
    )


def _parse_messages(soup: BeautifulSoup, chat: ChatRef) -> list[TelegramMessage]:
    parsed: list[TelegramMessage] = []
    for msg_el in soup.select(".tgme_widget_message[data-post]"):
        data_post = str(msg_el.get("data-post") or "")
        if "/" not in data_post:
            continue
        post_part = data_post.rsplit("/", 1)[1]
        if not post_part.isdigit():
            continue
        msg_id = int(post_part)

        date_el = msg_el.select_one(".tgme_widget_message_date time[datetime]")
        date_str = str(date_el.get("datetime") or "").strip() if date_el else ""

        views_el = msg_el.select_one(".tgme_widget_message_views")
        views = parse_compact_count(views_el.get_text(strip=True)) if views_el else None

        reply_el = msg_el.select_one(".tgme_widget_message_reply[href]")
        reply_to_id: int | None = None
        if reply_el:
            rm = _POST_HREF_RE.search(str(reply_el.get("href") or ""))
            if rm:
                reply_to_id = int(rm.group(2))

        text_el = msg_el.select_one(".tgme_widget_message_text")
        text, hrefs = _extract_text_preserving_breaks(text_el)
        link_preview_a = msg_el.select_one(".tgme_widget_message_link_preview[href]")
        if link_preview_a:
            hrefs.append(str(link_preview_a.get("href") or ""))

        media = _detect_media(msg_el)
        fwd = _parse_forward(msg_el)
        links = extract_links_from_text(text, extra_urls=hrefs)

        parsed.append(
            TelegramMessage(
                chat=chat,
                message_id=msg_id,
                date=date_str,
                url=f"https://t.me/{chat.username}/{msg_id}",
                text=text,
                is_channel_post=True,
                views=views,
                reply_to_id=reply_to_id,
                forward_origin=fwd,
                media=media,
                links=links,
                source="web_preview",
            )
        )

    # Telegram renders oldest-first; return newest-first consistently across tools.
    parsed.sort(key=lambda m: m.message_id, reverse=True)
    return parsed


class WebPreviewClient:
    """Rate-limited, SSRF-hardened anonymous reader for `https://t.me/s/<username>`."""

    def __init__(self, cache: TelegramCache, rate_limiter: RateLimiter) -> None:
        self._cache = cache
        self._rate_limiter = rate_limiter
        self._http: httpx.AsyncClient | None = None

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT_SECONDS,
                follow_redirects=False,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "he,en-US;q=0.9,en;q=0.8",
                },
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    async def _get_html(self, url: str) -> str:
        client = self._get_http()
        current_url = url
        for _ in range(3):
            async with self._rate_limiter.web_slot():
                try:
                    resp = await client.get(current_url)
                except httpx.TimeoutException as exc:
                    raise WebPreviewUnavailableError(
                        f"Timed out fetching public preview {current_url}."
                    ) from exc
                except httpx.HTTPError as exc:
                    raise WebPreviewUnavailableError(
                        f"Network error fetching public preview: {type(exc).__name__}"
                    ) from exc

            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location", "")
                joined_url = urllib.parse.urljoin(current_url, loc)
                parsed = urllib.parse.urlsplit(joined_url)
                if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_REDIRECT_HOSTS:
                    raise WebPreviewUnavailableError(
                        f"Blocked unsafe redirect from Telegram preview to host {parsed.hostname!r}."
                    )
                current_url = joined_url
                continue

            if resp.status_code == 429:
                raise WebPreviewUnavailableError(
                    "Telegram public web preview rate-limited this request (HTTP 429). Retry shortly."
                )
            if resp.status_code != 200:
                raise WebPreviewUnavailableError(
                    f"Telegram public web preview returned HTTP {resp.status_code}."
                )
            return resp.text

        raise WebPreviewUnavailableError("Too many redirects fetching Telegram public preview.")

    async def fetch_channel_page(
        self,
        username_or_url: str,
        *,
        query: str = "",
        before: int | None = None,
    ) -> tuple[ChatRef, list[TelegramMessage], int | None, bool]:
        """Fetch one `t.me/s/` page. Returns `(chat, messages_newest_first, next_before, from_cache)`."""
        username = normalize_username(username_or_url)
        cleaned_query = query.strip()

        cached = self._cache.get_web_page(username, cleaned_query, before)
        if cached is not None:
            return cached.chat, list(cached.messages), cached.next_before, True

        params: dict[str, Any] = {}
        if cleaned_query:
            params["q"] = cleaned_query
        if before is not None and before > 0:
            params["before"] = before
        target_url = f"{WEB_PREVIEW_BASE}{username}"
        if params:
            target_url = f"{target_url}?{urllib.parse.urlencode(params)}"

        html = await self._get_html(target_url)
        soup = BeautifulSoup(html, "html.parser")
        joined = self._cache.is_joined(username=username)
        chat = _parse_channel_header(soup, username, joined)
        if chat is None:
            raise WebPreviewUnavailableError(
                f"Public web preview is unavailable for @{username} "
                "(channel does not exist, disabled web preview, or is a supergroup/user)."
            )

        messages = _parse_messages(soup, chat)
        more_el = soup.select_one("a.js-messages_more[href], a.tme_messages_more[href]")
        next_before: int | None = None
        if more_el:
            more_href = str(more_el.get("href") or "")
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(more_href).query)
            raw_before = (qs.get("before") or [""])[0]
            if raw_before.isdigit():
                next_before = int(raw_before)

        self._cache.put_web_page(username, cleaned_query, before, chat, messages, next_before)
        return chat, messages, next_before, False

    async def fetch_channel_info(self, username_or_url: str) -> ChatRef:
        chat, _, _, _ = await self.fetch_channel_page(username_or_url)
        return chat

    async def fetch_recent_window(
        self,
        username_or_url: str,
        *,
        max_messages: int = 60,
        query: str = "",
        before: int | None = None,
        max_pages: int = 3,
    ) -> tuple[ChatRef, list[TelegramMessage], int | None, int]:
        """Fetch up to `max_pages` pages (~20 posts/page) from `t.me/s/`, returning newest-first."""
        collected: list[TelegramMessage] = []
        seen_ids: set[int] = set()
        cursor_before = before
        chat_info: ChatRef | None = None
        http_calls = 0

        for _ in range(max_pages):
            chat, page_msgs, next_before, from_cache = await self.fetch_channel_page(
                username_or_url,
                query=query,
                before=cursor_before,
            )
            if not from_cache:
                http_calls += 1
            chat_info = chat
            for msg in page_msgs:
                if msg.message_id not in seen_ids:
                    seen_ids.add(msg.message_id)
                    collected.append(msg)
            cursor_before = next_before
            if len(collected) >= max_messages or cursor_before is None or not page_msgs:
                break

        assert chat_info is not None
        collected.sort(key=lambda m: m.message_id, reverse=True)
        return chat_info, collected[:max_messages], cursor_before, http_calls

    async def fetch_message_context(
        self,
        username_or_url: str,
        message_id: int,
        *,
        before: int = 5,
        after: int = 5,
    ) -> tuple[ChatRef, list[TelegramMessage], int]:
        """Fetch a target message and surrounding window via `t.me/s/<user>?before=...`."""
        username = normalize_username(username_or_url)
        anchor_before = message_id + after + 15
        chat_info, msgs, next_before, http_calls = await self.fetch_recent_window(
            username,
            max_messages=60,
            before=anchor_before,
            max_pages=2,
        )
        # If target wasn't inside that slice (sparse IDs or deleted gaps), fetch one page centered closer.
        if not any(m.message_id == message_id for m in msgs):
            _, older_msgs, _, extra_calls = await self.fetch_recent_window(
                username,
                max_messages=40,
                before=message_id + 2,
                max_pages=1,
            )
            http_calls += extra_calls
            by_id = {m.message_id: m for m in msgs}
            for m in older_msgs:
                by_id.setdefault(m.message_id, m)
            msgs = sorted(by_id.values(), key=lambda m: m.message_id)
        else:
            msgs = sorted(msgs, key=lambda m: m.message_id)

        # Slice around message_id (or nearest position if exact message was deleted).
        exact_idx = next((idx for idx, m in enumerate(msgs) if m.message_id == message_id), None)
        if exact_idx is None:
            raise WebPreviewUnavailableError(
                f"Message {message_id} was not found in public web preview for @{username}."
            )
        start = max(0, exact_idx - before)
        end = min(len(msgs), exact_idx + after + 1)
        return chat_info, msgs[start:end], http_calls
