# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=2.0.0",
#   "httpx>=0.27.0",
# ]
# ///
"""MCPX stdio MCP server for reading X (Twitter) data via TwitterAPI.io.

Launched by mcpx-gateway via `uv run --script /servers/twitterapi/server.py` and
exposed behind Caddy HTTPS + Bearer/OAuth auth at `/twitterapi/mcp`. Uses
TWITTERAPI_API_KEY from the gateway environment and logs to
`<MCPX_LOG_DIR>/servers/twitterapi.log` plus stderr.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer

SERVER_NAME = "twitterapi"
API_BASE_URL = "https://api.twitterapi.io"
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_SEARCH_QUERY_LEN = 512
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

TWEET_URL_RE = re.compile(r"(?:twitter\.com|x\.com)/[^/\s]+/status(?:es)?/(\d+)", re.IGNORECASE)
DIGITS_ONLY_RE = re.compile(r"^\d+$")


def _configure_logging() -> logging.Logger:
    logger = logging.getLogger(SERVER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stderr_handler)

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
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("File logging disabled (%s): %s", log_file, exc)

    return logger


logger = _configure_logging()
mcp = MCPServer(SERVER_NAME)
_http_client: httpx.AsyncClient | None = None


def _get_api_key() -> str:
    api_key = (os.environ.get("TWITTERAPI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            "TWITTERAPI_API_KEY is not set. "
            "Add it to mcpx.mcps.env and redeploy before calling twitterapi tools."
        )
    return api_key


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            base_url=API_BASE_URL,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={
                "Accept": "application/json",
                "User-Agent": f"mcpx-{SERVER_NAME}/1.0",
            },
        )
    return _http_client


def _normalize_username(username: str) -> str:
    cleaned = username.strip().lstrip("@").strip()
    if not cleaned:
        raise ValueError("username must be a non-empty X/Twitter handle.")
    return cleaned


def _extract_tweet_id(tweet_id_or_url: str) -> str:
    cleaned = tweet_id_or_url.strip()
    match = TWEET_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    if DIGITS_ONLY_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(
        f"Invalid tweet_id {tweet_id_or_url!r}. Provide a numeric tweet ID or an x.com/twitter.com status URL."
    )


def _first_present(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _format_user(raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("unavailable"):
        return {
            "unavailable": True,
            "reason": raw.get("unavailableReason") or raw.get("message") or "Unavailable",
            "message": raw.get("message"),
        }

    username = _first_present(raw, "userName", "screen_name", "username")
    profile_url = raw.get("url") or (f"https://x.com/{username}" if username else None)
    user: dict[str, Any] = {
        "id": raw.get("id"),
        "username": username,
        "name": raw.get("name"),
        "description": raw.get("description"),
        "location": raw.get("location"),
        "followers": _first_present(raw, "followers", "followers_count"),
        "following": _first_present(raw, "following", "following_count", "friends_count"),
        "tweets_count": _first_present(raw, "statusesCount", "statuses_count"),
        "verified": _first_present(raw, "isVerified", "verified"),
        "blue_verified": raw.get("isBlueVerified"),
        "protected": raw.get("protected"),
        "created_at": _first_present(raw, "createdAt", "created_at"),
        "url": profile_url,
    }
    if raw.get("pinnedTweetIds"):
        user["pinned_tweet_ids"] = raw["pinnedTweetIds"]
    return {k: v for k, v in user.items() if v is not None}


def _format_author_summary(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    username = _first_present(raw, "userName", "screen_name", "username")
    summary: dict[str, Any] = {
        "id": raw.get("id"),
        "username": username,
        "name": raw.get("name"),
        "followers": _first_present(raw, "followers", "followers_count"),
        "blue_verified": raw.get("isBlueVerified"),
    }
    return {k: v for k, v in summary.items() if v is not None} or None


def _format_tweet(raw: dict[str, Any], include_nested: bool = True) -> dict[str, Any]:
    metrics = {
        "likes": raw.get("likeCount"),
        "retweets": raw.get("retweetCount"),
        "replies": raw.get("replyCount"),
        "quotes": raw.get("quoteCount"),
        "views": raw.get("viewCount"),
        "bookmarks": raw.get("bookmarkCount"),
    }
    tweet: dict[str, Any] = {
        "id": raw.get("id"),
        "url": raw.get("url") or raw.get("twitterUrl"),
        "text": raw.get("text"),
        "created_at": raw.get("createdAt"),
        "lang": raw.get("lang"),
        "author": _format_author_summary(raw.get("author")),
        "metrics": {k: v for k, v in metrics.items() if v is not None},
        "is_reply": raw.get("isReply"),
        "is_retweet": raw.get("isRetweet"),
        "is_quote": raw.get("isQuote"),
        "in_reply_to_id": raw.get("inReplyToId"),
        "in_reply_to_username": raw.get("inReplyToUsername"),
        "conversation_id": raw.get("conversationId"),
    }
    if include_nested:
        quoted = raw.get("quoted_tweet")
        if isinstance(quoted, dict) and quoted.get("id"):
            tweet["quoted_tweet"] = _format_tweet(quoted, include_nested=False)
        retweeted = raw.get("retweeted_tweet")
        if isinstance(retweeted, dict) and retweeted.get("id"):
            tweet["retweeted_tweet"] = _format_tweet(retweeted, include_nested=False)
    return {k: v for k, v in tweet.items() if v is not None and v != {}}


async def _api_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    api_key = _get_api_key()
    clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
    client = _get_http_client()
    started = time.perf_counter()

    try:
        response = await client.get(path, params=clean_params, headers={"X-API-Key": api_key})
    except httpx.TimeoutException as exc:
        logger.warning("GET %s timed out after %.1fs", path, REQUEST_TIMEOUT_SECONDS)
        raise RuntimeError(f"TwitterAPI.io request to {path} timed out.") from exc
    except httpx.HTTPError as exc:
        logger.error("GET %s network error: %s", path, type(exc).__name__)
        raise RuntimeError(f"TwitterAPI.io network error on {path}: {exc}") from exc

    elapsed_ms = (time.perf_counter() - started) * 1000.0

    try:
        payload = response.json()
    except ValueError as exc:
        logger.error("GET %s returned non-JSON HTTP %d (%.1fms)", path, response.status_code, elapsed_ms)
        raise RuntimeError(
            f"TwitterAPI.io returned non-JSON response (HTTP {response.status_code}) on {path}."
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"TwitterAPI.io returned unexpected response type on {path}.")

    if response.status_code != 200:
        detail = payload.get("message") or payload.get("msg") or payload.get("error") or response.text[:200]
        logger.warning("GET %s HTTP %d (%.1fms): %s", path, response.status_code, elapsed_ms, detail)
        raise RuntimeError(f"TwitterAPI.io error (HTTP {response.status_code}): {detail}")

    if payload.get("status") == "error":
        detail = payload.get("msg") or payload.get("message") or "Unknown API error"
        logger.warning("GET %s API error (%.1fms): %s", path, elapsed_ms, detail)
        raise RuntimeError(f"TwitterAPI.io error: {detail}")

    logger.info("GET %s OK (%.1fms)", path, elapsed_ms)
    return payload


@mcp.tool()
async def search_users(query: str, cursor: str = "") -> dict[str, Any]:
    """Search X (Twitter) users by keyword and return matching user profiles.

    Args:
        query: Keyword, name, or handle to search for.
        cursor: Optional pagination cursor from a previous response's `next_cursor`.
    """
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("query must be a non-empty string.")

    payload = await _api_get(
        "/twitter/user/search",
        {"query": cleaned_query, "cursor": cursor.strip()},
    )
    raw_users = payload.get("users") or []
    users = [_format_user(u) for u in raw_users if isinstance(u, dict)]
    return {
        "query": cleaned_query,
        "count": len(users),
        "users": users,
        "has_next_page": bool(payload.get("has_next_page", False)),
        "next_cursor": payload.get("next_cursor") or "",
    }


@mcp.tool()
async def get_user(username: str) -> dict[str, Any]:
    """Get a single X (Twitter) user's profile by username (screen name).

    Args:
        username: X/Twitter handle (with or without leading '@').
    """
    handle = _normalize_username(username)
    payload = await _api_get("/twitter/user/info", {"userName": handle})
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"No user profile returned for @{handle}.")
    return _format_user(data)


@mcp.tool()
async def get_user_tweets(
    username: str = "",
    user_id: str = "",
    include_replies: bool = False,
    cursor: str = "",
) -> dict[str, Any]:
    """Get recent tweets from an X (Twitter) user, newest first (up to 20 per page).

    Provide either `username` or `user_id` (if both are supplied, `user_id` is used).

    Args:
        username: X/Twitter screen name (with or without leading '@').
        user_id: Numeric X/Twitter user ID (recommended when known).
        include_replies: Include replies in addition to original posts/retweets.
        cursor: Optional pagination cursor from a previous response's `next_cursor`.
    """
    clean_user_id = user_id.strip()
    clean_username = username.strip().lstrip("@").strip()
    if not clean_user_id and not clean_username:
        raise ValueError("Provide either username or user_id.")

    params: dict[str, Any] = {
        "includeReplies": "true" if include_replies else "false",
        "cursor": cursor.strip(),
    }
    if clean_user_id:
        params["userId"] = clean_user_id
    else:
        params["userName"] = clean_username

    payload = await _api_get("/twitter/user/last_tweets", params)
    data = payload.get("data")
    if isinstance(data, dict):
        raw_tweets = data.get("tweets") or []
        raw_pinned = data.get("pin_tweet")
    else:
        raw_tweets = payload.get("tweets") or []
        raw_pinned = None

    tweets = [_format_tweet(t) for t in raw_tweets if isinstance(t, dict)]
    result: dict[str, Any] = {
        "count": len(tweets),
        "tweets": tweets,
        "has_next_page": bool(payload.get("has_next_page", False)),
        "next_cursor": payload.get("next_cursor") or "",
    }
    if isinstance(raw_pinned, dict) and raw_pinned.get("id"):
        result["pinned_tweet"] = _format_tweet(raw_pinned)
    return result


@mcp.tool()
async def search_tweets(
    query: str,
    query_type: Literal["Latest", "Top"] = "Latest",
    cursor: str = "",
) -> dict[str, Any]:
    """Search X (Twitter) tweets using Twitter advanced search syntax (up to 20 per page).

    Useful operators: `from:username`, `OR`, `-filter:replies`, `since_time:<unix_sec>`,
    `until_time:<unix_sec>`, `since_id:<tweet_id>`. Maximum query length is 512 characters.

    Args:
        query: Search query string (max 512 chars).
        query_type: Result ordering: `"Latest"` (chronological) or `"Top"` (relevance).
        cursor: Optional pagination cursor from a previous response's `next_cursor`.
    """
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("query must be a non-empty string.")
    if len(cleaned_query) > MAX_SEARCH_QUERY_LEN:
        raise ValueError(
            f"query length ({len(cleaned_query)}) exceeds TwitterAPI.io maximum of {MAX_SEARCH_QUERY_LEN} characters."
        )

    payload = await _api_get(
        "/twitter/tweet/advanced_search",
        {
            "query": cleaned_query,
            "queryType": query_type,
            "cursor": cursor.strip(),
        },
    )
    raw_tweets = payload.get("tweets") or []
    tweets = [_format_tweet(t) for t in raw_tweets if isinstance(t, dict)]
    return {
        "query": cleaned_query,
        "query_type": query_type,
        "count": len(tweets),
        "tweets": tweets,
        "has_next_page": bool(payload.get("has_next_page", False)),
        "next_cursor": payload.get("next_cursor") or "",
    }


@mcp.tool()
async def get_tweet_replies(
    tweet_id: str,
    sort_by: Literal["Relevance", "Latest", "Likes"] = "Relevance",
    cursor: str = "",
) -> dict[str, Any]:
    """Read comments/replies on a specific tweet by tweet ID or X/Twitter status URL.

    Args:
        tweet_id: Numeric tweet ID or full x.com/twitter.com status URL.
        sort_by: Sort order for replies: `"Relevance"`, `"Latest"`, or `"Likes"`.
        cursor: Optional pagination cursor from a previous response's `next_cursor`.
    """
    resolved_id = _extract_tweet_id(tweet_id)
    payload = await _api_get(
        "/twitter/tweet/replies/v2",
        {
            "tweetId": resolved_id,
            "queryType": sort_by,
            "cursor": cursor.strip(),
        },
    )
    raw_tweets = payload.get("tweets") or []
    replies = [_format_tweet(t) for t in raw_tweets if isinstance(t, dict)]
    return {
        "tweet_id": resolved_id,
        "sort_by": sort_by,
        "count": len(replies),
        "replies": replies,
        "has_next_page": bool(payload.get("has_next_page", False)),
        "next_cursor": payload.get("next_cursor") or "",
    }


@mcp.tool()
async def get_tweet_thread(tweet_id: str, cursor: str = "") -> dict[str, Any]:
    """Read the full conversation thread context around a tweet (parent tweets and replies).

    Args:
        tweet_id: Numeric tweet ID or full x.com/twitter.com status URL (root or reply).
        cursor: Optional pagination cursor from a previous response's `next_cursor`.
    """
    resolved_id = _extract_tweet_id(tweet_id)
    payload = await _api_get(
        "/twitter/tweet/thread_context",
        {
            "tweetId": resolved_id,
            "cursor": cursor.strip(),
        },
    )
    raw_tweets = payload.get("tweets") or []
    tweets = [_format_tweet(t) for t in raw_tweets if isinstance(t, dict)]
    return {
        "tweet_id": resolved_id,
        "count": len(tweets),
        "tweets": tweets,
        "has_next_page": bool(payload.get("has_next_page", False)),
        "next_cursor": payload.get("next_cursor") or "",
    }


if __name__ == "__main__":
    logger.info("Starting %s MCP server (api_base=%s)", SERVER_NAME, API_BASE_URL)
    mcp.run(transport="stdio")
