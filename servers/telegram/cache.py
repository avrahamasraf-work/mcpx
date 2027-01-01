"""Persistent SQLite cache and in-memory LRU page cache for MCPX telegram.

Fits into MCPX as the lightweight state store under `/var/lib/mcpx-telegram`
for `servers/telegram/`, caching entity `access_hash` metadata, joined dialog
snapshots, negative username lookups, and persisted FloodWait/rate-limit windows.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from models import ChatRef, ChatType, SERVER_NAME

logger = logging.getLogger(SERVER_NAME)

DEFAULT_DATA_DIR = "/var/lib/mcpx-telegram"
FALLBACK_DATA_DIR = "/tmp/mcpx-telegram-cache"

ENTITY_TTL_SECONDS = 7 * 24 * 3600
FULL_INFO_TTL_SECONDS = 24 * 3600
DIALOGS_TTL_SECONDS = 30 * 60
NEGATIVE_USERNAME_TTL_SECONDS = 15 * 60
WEB_PAGE_CACHE_TTL_SECONDS = 5 * 60
# ponytail: keep up to 64 parsed t.me/s/ pages in RAM (~2-4 MB max) to fit e2-micro.
WEB_PAGE_CACHE_MAX_ENTRIES = 64


@dataclass(frozen=True)
class CachedWebPage:
    """Short-lived in-memory cache record for one parsed `t.me/s/` response."""

    chat: ChatRef
    messages: tuple[Any, ...]
    next_before: int | None
    fetched_at: float


def resolve_data_dir() -> Path:
    """Resolve writable state directory without ever writing inside `/servers`."""
    configured = (os.environ.get("TELEGRAM_DATA_DIR") or "").strip() or DEFAULT_DATA_DIR
    candidate = Path(configured)
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        os.chmod(candidate, 0o700)
        probe = candidate / ".write-probe"
        probe.touch()
        probe.unlink()
        return candidate
    except OSError as exc:
        fallback = Path(FALLBACK_DATA_DIR)
        fallback.mkdir(parents=True, exist_ok=True)
        os.chmod(fallback, 0o700)
        logger.warning(
            "TELEGRAM_DATA_DIR (%s) is not writable (%s); using fallback %s",
            candidate,
            exc,
            fallback,
        )
        return fallback


class TelegramCache:
    """Lightweight SQLite + in-memory cache holding zero message archives or auth keys."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir if data_dir is not None else resolve_data_dir()
        if data_dir is not None:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.data_dir, 0o700)
            except OSError:
                pass
        self.db_path = self.data_dir / "cache.sqlite3"
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        self._init_schema()
        self._web_pages: OrderedDict[tuple[str, str, int | None], CachedWebPage] = OrderedDict()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS entities (
                    peer_id INTEGER PRIMARY KEY,
                    peer_type TEXT NOT NULL,
                    access_hash INTEGER,
                    username_lower TEXT,
                    title TEXT,
                    joined INTEGER NOT NULL DEFAULT 0,
                    subscribers INTEGER,
                    bio TEXT,
                    has_discussion INTEGER,
                    linked_chat_id INTEGER,
                    verified INTEGER NOT NULL DEFAULT 0,
                    scam INTEGER NOT NULL DEFAULT 0,
                    fake INTEGER NOT NULL DEFAULT 0,
                    full_info_at REAL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entities_username ON entities(username_lower)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dialogs (
                    chat_id INTEGER PRIMARY KEY,
                    username_lower TEXT,
                    title TEXT,
                    chat_type TEXT NOT NULL,
                    folders_json TEXT NOT NULL DEFAULT '[]',
                    unread_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS negative_usernames (
                    username_lower TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_state (
                    bucket TEXT PRIMARY KEY,
                    window_json TEXT NOT NULL DEFAULT '[]',
                    cooldown_until REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def close(self) -> None:
        self._conn.close()

    def _row_to_chat_ref(self, row: sqlite3.Row) -> ChatRef:
        has_disc = None if row["has_discussion"] is None else bool(row["has_discussion"])
        return ChatRef(
            chat_id=int(row["peer_id"]),
            username=row["username_lower"],
            title=row["title"],
            chat_type=row["peer_type"],  # type: ignore[arg-type]
            joined=bool(row["joined"]),
            access_hash=int(row["access_hash"]) if row["access_hash"] is not None else None,
            subscribers=int(row["subscribers"]) if row["subscribers"] is not None else None,
            bio=row["bio"],
            verified=bool(row["verified"]),
            scam=bool(row["scam"]),
            fake=bool(row["fake"]),
            has_discussion=has_disc,
            linked_chat_id=int(row["linked_chat_id"]) if row["linked_chat_id"] is not None else None,
        )

    def upsert_entity(self, chat: ChatRef, *, is_full_info: bool = False) -> None:
        if chat.chat_id is None:
            return
        now = time.time()
        username_lower = chat.username.lower() if chat.username else None
        full_info_at = now if is_full_info else None
        has_disc_int = None if chat.has_discussion is None else int(chat.has_discussion)

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO entities (
                    peer_id, peer_type, access_hash, username_lower, title, joined,
                    subscribers, bio, has_discussion, linked_chat_id,
                    verified, scam, fake, full_info_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(peer_id) DO UPDATE SET
                    peer_type = COALESCE(NULLIF(excluded.peer_type, 'unknown'), entities.peer_type),
                    access_hash = COALESCE(excluded.access_hash, entities.access_hash),
                    username_lower = COALESCE(excluded.username_lower, entities.username_lower),
                    title = COALESCE(excluded.title, entities.title),
                    joined = CASE WHEN excluded.joined = 1 THEN 1 ELSE entities.joined END,
                    subscribers = COALESCE(excluded.subscribers, entities.subscribers),
                    bio = COALESCE(excluded.bio, entities.bio),
                    has_discussion = COALESCE(excluded.has_discussion, entities.has_discussion),
                    linked_chat_id = COALESCE(excluded.linked_chat_id, entities.linked_chat_id),
                    verified = CASE WHEN excluded.verified = 1 THEN 1 ELSE entities.verified END,
                    scam = CASE WHEN excluded.scam = 1 THEN 1 ELSE entities.scam END,
                    fake = CASE WHEN excluded.fake = 1 THEN 1 ELSE entities.fake END,
                    full_info_at = COALESCE(excluded.full_info_at, entities.full_info_at),
                    updated_at = excluded.updated_at
                """,
                (
                    chat.chat_id,
                    chat.chat_type,
                    chat.access_hash,
                    username_lower,
                    chat.title,
                    int(chat.joined),
                    chat.subscribers,
                    chat.bio,
                    has_disc_int,
                    chat.linked_chat_id,
                    int(chat.verified),
                    int(chat.scam),
                    int(chat.fake),
                    full_info_at,
                    now,
                ),
            )
            if username_lower:
                self._conn.execute(
                    "DELETE FROM negative_usernames WHERE username_lower = ?",
                    (username_lower,),
                )

    def get_entity_by_username(
        self,
        username: str,
        *,
        require_full_info: bool = False,
    ) -> ChatRef | None:
        cleaned = username.strip().lstrip("@").lower()
        now = time.time()
        row = self._conn.execute(
            "SELECT * FROM entities WHERE username_lower = ? ORDER BY updated_at DESC LIMIT 1",
            (cleaned,),
        ).fetchone()
        if row is None:
            return None
        if (now - float(row["updated_at"])) > ENTITY_TTL_SECONDS:
            return None
        if require_full_info:
            full_at = row["full_info_at"]
            if full_at is None or (now - float(full_at)) > FULL_INFO_TTL_SECONDS:
                return None
        return self._row_to_chat_ref(row)

    def get_entity_by_id(
        self,
        peer_id: int,
        *,
        require_full_info: bool = False,
    ) -> ChatRef | None:
        now = time.time()
        row = self._conn.execute(
            "SELECT * FROM entities WHERE peer_id = ?",
            (peer_id,),
        ).fetchone()
        if row is None:
            return None
        if (now - float(row["updated_at"])) > ENTITY_TTL_SECONDS:
            return None
        if require_full_info:
            full_at = row["full_info_at"]
            if full_at is None or (now - float(full_at)) > FULL_INFO_TTL_SECONDS:
                return None
        return self._row_to_chat_ref(row)

    def is_joined(self, *, chat_id: int | None = None, username: str | None = None) -> bool:
        if chat_id is not None:
            row = self._conn.execute(
                "SELECT 1 FROM dialogs WHERE chat_id = ? LIMIT 1",
                (chat_id,),
            ).fetchone()
            if row is not None:
                return True
            ent = self._conn.execute(
                "SELECT joined FROM entities WHERE peer_id = ?",
                (chat_id,),
            ).fetchone()
            return bool(ent and ent["joined"])
        if username:
            cleaned = username.strip().lstrip("@").lower()
            row = self._conn.execute(
                "SELECT 1 FROM dialogs WHERE username_lower = ? LIMIT 1",
                (cleaned,),
            ).fetchone()
            if row is not None:
                return True
            ent = self._conn.execute(
                "SELECT joined FROM entities WHERE username_lower = ?",
                (cleaned,),
            ).fetchone()
            return bool(ent and ent["joined"])
        return False

    def save_dialogs(self, chats: list[ChatRef]) -> None:
        now = time.time()
        with self._conn:
            self._conn.execute("DELETE FROM dialogs")
            # Clear stale joined flags on entities before re-marking live joined set.
            self._conn.execute("UPDATE entities SET joined = 0")
            for chat in chats:
                if chat.chat_id is None:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO dialogs (
                        chat_id, username_lower, title, chat_type, folders_json, unread_count, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chat.chat_id,
                        chat.username.lower() if chat.username else None,
                        chat.title,
                        chat.chat_type,
                        json.dumps(list(chat.folders)),
                        0,
                        now,
                    ),
                )
            self._conn.execute(
                """
                INSERT INTO meta (key, value) VALUES ('dialogs_synced_at', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(now),),
            )
        for chat in chats:
            self.upsert_entity(chat)

    def dialogs_age_seconds(self) -> float | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'dialogs_synced_at'"
        ).fetchone()
        if row is None:
            return None
        try:
            synced_at = float(row["value"])
        except ValueError:
            return None
        return max(0.0, time.time() - synced_at)

    def dialogs_are_fresh(self, ttl_seconds: float = DIALOGS_TTL_SECONDS) -> bool:
        age = self.dialogs_age_seconds()
        return age is not None and age <= ttl_seconds

    def list_dialogs(self) -> list[ChatRef]:
        rows = self._conn.execute(
            """
            SELECT d.*, e.access_hash, e.subscribers, e.has_discussion, e.linked_chat_id,
                   e.verified, e.scam, e.fake
            FROM dialogs d
            LEFT JOIN entities e ON e.peer_id = d.chat_id
            ORDER BY d.chat_id
            """
        ).fetchall()
        result: list[ChatRef] = []
        for row in rows:
            folders_raw = json.loads(row["folders_json"] or "[]")
            chat_type: ChatType = row["chat_type"]
            result.append(
                ChatRef(
                    chat_id=int(row["chat_id"]),
                    username=row["username_lower"],
                    title=row["title"],
                    chat_type=chat_type,
                    joined=True,
                    access_hash=int(row["access_hash"]) if row["access_hash"] is not None else None,
                    subscribers=int(row["subscribers"]) if row["subscribers"] is not None else None,
                    verified=bool(row["verified"]) if row["verified"] is not None else False,
                    scam=bool(row["scam"]) if row["scam"] is not None else False,
                    fake=bool(row["fake"]) if row["fake"] is not None else False,
                    has_discussion=(
                        None if row["has_discussion"] is None else bool(row["has_discussion"])
                    ),
                    linked_chat_id=(
                        int(row["linked_chat_id"]) if row["linked_chat_id"] is not None else None
                    ),
                    folders=tuple(str(f) for f in folders_raw),
                )
            )
        return result

    def get_negative_username(self, username: str) -> str | None:
        cleaned = username.strip().lstrip("@").lower()
        row = self._conn.execute(
            "SELECT reason, expires_at FROM negative_usernames WHERE username_lower = ?",
            (cleaned,),
        ).fetchone()
        if row is None:
            return None
        if time.time() > float(row["expires_at"]):
            with self._conn:
                self._conn.execute(
                    "DELETE FROM negative_usernames WHERE username_lower = ?",
                    (cleaned,),
                )
            return None
        return str(row["reason"])

    def mark_negative_username(
        self,
        username: str,
        reason: str,
        ttl_seconds: float = NEGATIVE_USERNAME_TTL_SECONDS,
    ) -> None:
        cleaned = username.strip().lstrip("@").lower()
        expires_at = time.time() + ttl_seconds
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO negative_usernames (username_lower, reason, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(username_lower) DO UPDATE SET
                    reason = excluded.reason,
                    expires_at = excluded.expires_at
                """,
                (cleaned, reason[:240], expires_at),
            )

    def load_rate_state(self, bucket: str) -> tuple[list[float], float]:
        row = self._conn.execute(
            "SELECT window_json, cooldown_until FROM rate_state WHERE bucket = ?",
            (bucket,),
        ).fetchone()
        if row is None:
            return [], 0.0
        try:
            timestamps = [float(x) for x in json.loads(row["window_json"] or "[]")]
        except (ValueError, TypeError):
            timestamps = []
        return timestamps, float(row["cooldown_until"] or 0.0)

    def save_rate_state(self, bucket: str, timestamps: list[float], cooldown_until: float) -> None:
        now = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO rate_state (bucket, window_json, cooldown_until, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(bucket) DO UPDATE SET
                    window_json = excluded.window_json,
                    cooldown_until = excluded.cooldown_until,
                    updated_at = excluded.updated_at
                """,
                (bucket, json.dumps(timestamps), cooldown_until, now),
            )

    def get_web_page(
        self,
        username: str,
        query: str = "",
        before: int | None = None,
    ) -> CachedWebPage | None:
        key = (username.lower(), query.strip(), before)
        entry = self._web_pages.get(key)
        if entry is None:
            return None
        if (time.monotonic() - entry.fetched_at) > WEB_PAGE_CACHE_TTL_SECONDS:
            self._web_pages.pop(key, None)
            return None
        self._web_pages.move_to_end(key)
        return entry

    def put_web_page(
        self,
        username: str,
        query: str,
        before: int | None,
        chat: ChatRef,
        messages: list[Any],
        next_before: int | None,
    ) -> None:
        key = (username.lower(), query.strip(), before)
        self._web_pages[key] = CachedWebPage(
            chat=chat,
            messages=tuple(messages),
            next_before=next_before,
            fetched_at=time.monotonic(),
        )
        self._web_pages.move_to_end(key)
        while len(self._web_pages) > WEB_PAGE_CACHE_MAX_ENTRIES:
            self._web_pages.popitem(last=False)

    def get_stats(self) -> dict[str, Any]:
        ent_count = int(self._conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0])
        dlg_count = int(self._conn.execute("SELECT COUNT(*) FROM dialogs").fetchone()[0])
        neg_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM negative_usernames WHERE expires_at > ?",
                (time.time(),),
            ).fetchone()[0]
        )
        age = self.dialogs_age_seconds()
        return {
            "data_dir": str(self.data_dir),
            "entities_cached": ent_count,
            "dialogs_cached": dlg_count,
            "dialogs_age_seconds": round(age, 1) if age is not None else None,
            "dialogs_fresh": self.dialogs_are_fresh(),
            "negative_usernames_active": neg_count,
            "web_pages_cached": len(self._web_pages),
        }
