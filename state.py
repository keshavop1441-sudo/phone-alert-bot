from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
import re
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import threading
from uuid import uuid4


WHATSAPP_DAILY_LIMIT = 20
WHATSAPP_MIN_INTERVAL_SECONDS = 60
WHATSAPP_DAILY_WINDOW_SECONDS = 24 * 60 * 60
RECENT_STORY_TTL_HOURS = 36
IDENTIFIED_STORY_TTL_HOURS = 72
NEWS_LIMIT_WINDOW_HOURS = 24
FEED_CACHE_TTL_DAYS = 7
NTFY_SENT_KEEP_SECONDS = 14 * 24 * 60 * 60
MEMORY_QUOTE_KEEP_DAYS = 120
SIMILAR_MIN_SHARED = 3
SIMILAR_JACCARD_THRESHOLD = 0.45
SIMILAR_OVERLAP_THRESHOLD = 0.65


_STICKY_KEY_PREFIXES = ("url:", "id:", "title:", "story:", "recap:", "reminder:")


def keys_are_repeat(keys: tuple[str, ...], known) -> bool:
    """True when every identity on the alert was already sent and no new fact was added.

    A new dollar amount or court step is a fact key. That key can pass even when the
    underlying dispute was already sent. The same article, title, or story still blocks.
    """
    if not keys:
        return False
    facts = tuple(key for key in keys if key.startswith("fact:"))
    if facts and any(not known((fact,)) for fact in facts):
        sticky = tuple(key for key in keys if key.startswith(_STICKY_KEY_PREFIXES))
        return bool(sticky) and known(sticky)
    return known(tuple(keys))


def tokens_similar(left: frozenset[str] | set[str], right: frozenset[str] | set[str]) -> bool:
    smaller = min(len(left), len(right))
    if smaller < SIMILAR_MIN_SHARED:
        return False
    shared = len(left & right)
    if shared < SIMILAR_MIN_SHARED:
        return False
    union = len(left) + len(right) - shared
    if shared / union >= SIMILAR_JACCARD_THRESHOLD:
        return True
    return shared / smaller >= SIMILAR_OVERLAP_THRESHOLD


class WhatsAppLimitError(RuntimeError):
    pass


class TelegramLimitError(RuntimeError):
    def __init__(self, reason: str, *, cap_reached: bool = False, wait_seconds: float | None = None):
        super().__init__(reason)
        self.cap_reached = cap_reached
        self.wait_seconds = wait_seconds


class NtfyLimitError(RuntimeError):
    def __init__(self, reason: str, *, cap_reached: bool = False, wait_seconds: float | None = None):
        super().__init__(reason)
        self.cap_reached = cap_reached
        self.wait_seconds = wait_seconds


class AlertState:
    """Record one delivery attempt per matching event key and destination."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                channel TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                status TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (channel, key_hash)
            )
            """
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS deliveries_claim ON deliveries(claim_id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS deliveries_expires ON deliveries(expires_at)")
        self.db.commit()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.db.close()

    def seen(self, channel: str, keys: tuple[str, ...], now: datetime) -> bool:
        hashes = tuple(_hash(key) for key in keys)
        if not hashes:
            raise ValueError("Every alert requires a deduplication key.")
        slots = ",".join("?" for _ in hashes)
        return self.db.execute(
            f"SELECT 1 FROM deliveries WHERE channel = ? AND key_hash IN ({slots}) AND expires_at > ?",
            (channel, *hashes, int(now.timestamp())),
        ).fetchone() is not None

    def seen_report(self, channel: str, keys: tuple[str, ...], now: datetime) -> bool:
        """Remember an alternate article only when a specific story was previously sent or possibly sent."""
        if not any(key.startswith(("story:", "recap:")) for key in keys):
            return self.seen(channel, keys, now)
        identities = {_hash(key): key for key in keys}
        slots = ",".join("?" for _ in identities)
        stamp = int(now.timestamp())
        rows = self.db.execute(
            f"SELECT key_hash, status FROM deliveries WHERE channel = ? AND key_hash IN ({slots}) AND expires_at > ?",
            (channel, *identities, stamp),
        ).fetchall()
        if not rows:
            return False
        known = dict(rows)
        anchor = next((
            digest for digest, status in rows
            if status in {"sent", "uncertain"} and identities[digest].startswith(("story:", "recap:"))
        ), None)
        if anchor:
            missing = [
                (digest, _expiry(key, now), channel, anchor, stamp)
                for digest, key in identities.items() if digest not in known and key.startswith(("url:", "id:"))
            ]
            if missing:
                with self.db:
                    self.db.executemany(
                        """INSERT OR IGNORE INTO deliveries (channel, key_hash, claim_id, status, expires_at)
                           SELECT channel, ?, claim_id, status, ? FROM deliveries
                           WHERE channel = ? AND key_hash = ? AND expires_at > ? AND status IN ('sent', 'uncertain')""",
                        missing,
                    )
        return True

    def _release_claim_statuses(self, channel: str, keys: tuple[str, ...], now: datetime) -> list[str]:
        hashes = {_hash(key) for key in keys}
        slots = ",".join("?" for _ in hashes)
        return [status for (status,) in self.db.execute(
            f"SELECT status FROM deliveries WHERE channel = ? AND key_hash IN ({slots}) AND expires_at > ?",
            (channel, *hashes, int(now.timestamp())),
        )]

    def all_seen(self, channel: str, keys: tuple[str, ...], now: datetime) -> bool:
        return bool(keys) and len(self._release_claim_statuses(channel, keys, now)) == len(set(keys))

    def claim(
        self, channel: str, keys: tuple[str, ...], now: datetime, *, daily_news_limit: int | None = None,
        superseded_by: tuple[str, ...] = (), covered_releases: tuple[str, ...] = (),
        entity: str = "", entity_day_limit: int | None = None,
    ) -> str | None:
        claim_id = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM deliveries WHERE expires_at <= ?", (int(now.timestamp()),))
            if keys_are_repeat(keys, lambda subset: bool(subset) and self.seen(channel, subset, now)):
                return None
            if superseded_by and self.seen(channel, superseded_by, now):
                return None
            if covered_releases:
                statuses = self._release_claim_statuses(channel, covered_releases, now)
                if "claimed" in statuses or len(statuses) == len(set(covered_releases)):
                    return None
            if daily_news_limit is not None:
                if self.news_limit_reached(channel, now, daily_news_limit):
                    return None
                if entity and entity_day_limit is not None and self.news_entity_count(channel, entity, now) >= entity_day_limit:
                    return None
                self.db.execute("DELETE FROM news_claims WHERE expires_at <= ?", (int(now.timestamp()),))
                expires_at = int((now + timedelta(hours=NEWS_LIMIT_WINDOW_HOURS)).timestamp())
                self.db.execute(
                    "INSERT INTO news_claims (claim_id, channel, expires_at, entity) VALUES (?, ?, ?, ?)",
                    (claim_id, channel, expires_at, entity),
                )
            self.db.executemany(
                "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, 'claimed', ?)",
                ((channel, _hash(key), claim_id, _expiry(key, now)) for key in dict.fromkeys(keys + covered_releases)),
            )
        return claim_id

    def complete(self, claim_id: str, *, uncertain: bool = False) -> None:
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET status = ? WHERE claim_id = ?",
                ("uncertain" if uncertain else "sent", claim_id),
            )

    def release(self, claim_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM deliveries WHERE claim_id = ?", (claim_id,))
            self._news_claims_table()
            self.db.execute("DELETE FROM news_claims WHERE claim_id = ?", (claim_id,))

    def _news_claims_table(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS news_claims (
                claim_id TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            )"""
        )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(news_claims)")}
        if "entity" not in columns:
            self.db.execute("ALTER TABLE news_claims ADD COLUMN entity TEXT NOT NULL DEFAULT ''")

    def news_limit_reached(self, channel: str, now: datetime, limit: int) -> bool:
        self._news_claims_table()
        (used,) = self.db.execute(
            "SELECT COUNT(*) FROM news_claims WHERE channel = ? AND expires_at > ?",
            (channel, int(now.timestamp())),
        ).fetchone()
        return used >= limit

    def news_entity_count(self, channel: str, entity: str, now: datetime) -> int:
        self._news_claims_table()
        (used,) = self.db.execute(
            "SELECT COUNT(*) FROM news_claims WHERE channel = ? AND entity = ? AND expires_at > ?",
            (channel, entity, int(now.timestamp())),
        ).fetchone()
        return int(used or 0)

    def news_usage(self, channel: str, now: datetime) -> tuple[int, float | None]:
        """How many ordinary alerts are still inside the rolling day, and hours since the latest."""
        self._news_claims_table()
        used, latest = self.db.execute(
            "SELECT COUNT(*), MAX(expires_at) FROM news_claims WHERE channel = ? AND expires_at > ?",
            (channel, int(now.timestamp())),
        ).fetchone()
        if not used or latest is None:
            return 0, None
        claimed_at = int(latest) - NEWS_LIMIT_WINDOW_HOURS * 3600
        quiet_hours = max(0.0, now.timestamp() - claimed_at) / 3600
        return int(used), quiet_hours

    def news_last_claimed_at(self, channel: str, now: datetime) -> datetime | None:
        """UTC time of the newest ordinary alert still inside the rolling day."""
        self._news_claims_table()
        row = self.db.execute(
            "SELECT MAX(expires_at) FROM news_claims WHERE channel = ? AND expires_at > ?",
            (channel, int(now.timestamp())),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        claimed_at = int(row[0]) - NEWS_LIMIT_WINDOW_HOURS * 3600
        return datetime.fromtimestamp(claimed_at, timezone.utc)

    def reserve_whatsapp_attempt(self, sender_id: str, now: float) -> str:
        attempt = uuid4().hex
        sender_hash = _hash(sender_id)
        cutoff = now - WHATSAPP_DAILY_WINDOW_SECONDS
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_attempts (
                    id TEXT PRIMARY KEY,
                    sender_hash TEXT NOT NULL,
                    reserved_at REAL NOT NULL,
                    possibly_sent INTEGER NOT NULL
                )
                """
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS whatsapp_attempts_sender ON whatsapp_attempts(sender_hash, reserved_at)"
            )
            self.db.execute("DELETE FROM whatsapp_attempts WHERE reserved_at <= ?", (cutoff,))
            latest, used = self.db.execute(
                "SELECT MAX(reserved_at), SUM(possibly_sent) FROM whatsapp_attempts WHERE sender_hash = ?",
                (sender_hash,),
            ).fetchone()
            if latest is not None and now - latest < WHATSAPP_MIN_INTERVAL_SECONDS:
                raise WhatsAppLimitError("WhatsApp permits one send attempt per 60 seconds.")
            if (used or 0) >= WHATSAPP_DAILY_LIMIT:
                raise WhatsAppLimitError("WhatsApp's local limit of 20 possible sends per rolling 24 hours is reached.")
            self.db.execute("INSERT INTO whatsapp_attempts VALUES (?, ?, ?, 1)", (attempt, sender_hash, now))
        return attempt

    def reject_whatsapp_attempt(self, attempt: str) -> None:
        with self.db:
            self.db.execute("UPDATE whatsapp_attempts SET possibly_sent = 0 WHERE id = ?", (attempt,))

    def _telegram_tables(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS telegram_attempts (
                id TEXT PRIMARY KEY,
                sender_hash TEXT NOT NULL,
                reserved_at REAL NOT NULL,
                possibly_sent INTEGER NOT NULL,
                is_notice INTEGER NOT NULL DEFAULT 0
            )"""
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS telegram_attempts_sender ON telegram_attempts(sender_hash, reserved_at)"
        )

    def reserve_telegram_attempt(self, sender_id: str, now: float, spacing: int, limit: int) -> str:
        attempt = uuid4().hex
        sender_hash = _hash(sender_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._telegram_tables()
            self.db.execute("DELETE FROM telegram_attempts WHERE reserved_at <= ?", (now - 86400,))
            latest, used, notice_sent = self.db.execute(
                """SELECT MAX(reserved_at), SUM(possibly_sent), MAX(is_notice * possibly_sent)
                   FROM telegram_attempts WHERE sender_hash = ?""", (sender_hash,)
            ).fetchone()
            if latest is not None and now - latest < spacing:
                raise TelegramLimitError("Telegram send spacing is active.", wait_seconds=latest + spacing - now)
            # Keep one slot for the cap notice until it has been sent (when limit > 1).
            if (used or 0) >= limit - int(limit > 1 and not notice_sent):
                raise TelegramLimitError("Telegram daily cap reached.", cap_reached=True)
            self.db.execute("INSERT INTO telegram_attempts VALUES (?, ?, ?, 1, 0)", (attempt, sender_hash, now))
        return attempt

    def reject_telegram_attempt(self, attempt: str) -> None:
        with self.db:
            self.db.execute("UPDATE telegram_attempts SET possibly_sent = 0 WHERE id = ?", (attempt,))

    def claim_telegram_cap_notice(self, sender_id: str, now: float, spacing: int, limit: int) -> str | None:
        claim = uuid4().hex
        sender_hash = _hash(sender_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._telegram_tables()
            latest, used, notice_sent = self.db.execute(
                """SELECT MAX(reserved_at), SUM(possibly_sent), MAX(is_notice * possibly_sent)
                   FROM telegram_attempts WHERE sender_hash = ? AND reserved_at > ?""",
                (sender_hash, now - 86400),
            ).fetchone()
            if notice_sent or (used or 0) >= limit or (latest is not None and now - latest < spacing):
                return None
            self.db.execute("INSERT INTO telegram_attempts VALUES (?, ?, ?, 1, 1)", (claim, sender_hash, now))
        return claim

    def reject_telegram_cap_notice(self, claim: str) -> None:
        self.reject_telegram_attempt(claim)

    def _telegram_messages_table(self) -> None:
        # The chat is stored only as a hash; deletes use the configured chat ID.
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS telegram_messages (
                chat_hash TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                group_key TEXT NOT NULL,
                sent_at REAL NOT NULL,
                deleted_at REAL,
                PRIMARY KEY (chat_hash, message_id)
            )"""
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS telegram_messages_group ON telegram_messages(chat_hash, group_key)"
        )

    def record_telegram_message(self, chat_id: str, message_id: int, group_key: str, now: float) -> None:
        with self._lock, self.db:
            self._telegram_messages_table()
            self.db.execute(
                "INSERT OR IGNORE INTO telegram_messages VALUES (?, ?, ?, ?, NULL)",
                (_hash(chat_id), int(message_id), group_key, now),
            )

    def telegram_group_messages(self, chat_id: str, message_id: int) -> list[int]:
        """Undeleted messages sent with the same alert, or just this one when it is unknown."""
        with self._lock, self.db:
            self._telegram_messages_table()
            chat_hash = _hash(chat_id)
            row = self.db.execute(
                "SELECT group_key FROM telegram_messages WHERE chat_hash = ? AND message_id = ?",
                (chat_hash, int(message_id)),
            ).fetchone()
            if row is None:
                return [int(message_id)]
            ids = [mid for (mid,) in self.db.execute(
                """SELECT message_id FROM telegram_messages
                   WHERE chat_hash = ? AND group_key = ? AND deleted_at IS NULL ORDER BY message_id""",
                (chat_hash, row[0]),
            )]
            return ids or [int(message_id)]

    def telegram_messages_due(self, chat_id: str, sent_before: float, limit: int) -> list[tuple[int, float]]:
        with self._lock, self.db:
            self._telegram_messages_table()
            return [(int(mid), float(sent)) for mid, sent in self.db.execute(
                """SELECT message_id, sent_at FROM telegram_messages
                   WHERE chat_hash = ? AND deleted_at IS NULL AND sent_at <= ?
                   ORDER BY sent_at LIMIT ?""",
                (_hash(chat_id), sent_before, max(0, int(limit))),
            )]

    def mark_telegram_deleted(self, chat_id: str, message_ids, now: float) -> None:
        with self._lock, self.db:
            self._telegram_messages_table()
            chat_hash = _hash(chat_id)
            self.db.executemany(
                "UPDATE telegram_messages SET deleted_at = ? WHERE chat_hash = ? AND message_id = ? AND deleted_at IS NULL",
                ((now, chat_hash, int(mid)) for mid in message_ids),
            )
            # Telegram cannot delete bot messages after 48 hours, so old rows have no further use.
            self.db.execute("DELETE FROM telegram_messages WHERE sent_at <= ?", (now - 7 * 86400,))

    def telegram_update_offset(self) -> int:
        with self._lock, self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = self.db.execute("SELECT value FROM bot_settings WHERE key = 'telegram_update_offset'").fetchone()
        try:
            return int(row[0]) if row else 0
        except ValueError:
            return 0

    def set_telegram_update_offset(self, offset: int) -> None:
        with self._lock, self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self.db.execute(
                "INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('telegram_update_offset', ?)",
                (str(int(offset)),),
            )

    def _ntfy_tables(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS ntfy_attempts (
                id TEXT PRIMARY KEY,
                sender_hash TEXT NOT NULL,
                reserved_at REAL NOT NULL,
                possibly_sent INTEGER NOT NULL
            )"""
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS ntfy_attempts_sender ON ntfy_attempts(sender_hash, reserved_at)"
        )

    def reserve_ntfy_attempt(self, target: str, now: float, spacing: int, limit: int) -> str:
        attempt = uuid4().hex
        sender_hash = _hash(target)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._ntfy_tables()
            self.db.execute("DELETE FROM ntfy_attempts WHERE reserved_at <= ?", (now - 86400,))
            latest, used = self.db.execute(
                "SELECT MAX(reserved_at), SUM(possibly_sent) FROM ntfy_attempts WHERE sender_hash = ? AND possibly_sent = 1",
                (sender_hash,),
            ).fetchone()
            if latest is not None and now - latest < spacing:
                raise NtfyLimitError("ntfy send spacing is active.", wait_seconds=latest + spacing - now)
            if (used or 0) >= limit:
                raise NtfyLimitError("ntfy 24-hour send cap reached.", cap_reached=True)
            self.db.execute("INSERT INTO ntfy_attempts VALUES (?, ?, ?, 1)", (attempt, sender_hash, now))
        return attempt

    def reject_ntfy_attempt(self, attempt: str) -> None:
        with self.db:
            self.db.execute("UPDATE ntfy_attempts SET possibly_sent = 0 WHERE id = ?", (attempt,))

    def _ntfy_sent_table(self) -> None:
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS ntfy_sent (
                seq_id TEXT PRIMARY KEY,
                topic_hash TEXT NOT NULL,
                sent_at REAL NOT NULL,
                deleted_at REAL
            )"""
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS ntfy_sent_pending ON ntfy_sent(topic_hash, deleted_at, sent_at)"
        )
        # An earlier version kept sent alerts in ntfy_sent_messages; fold them in so they still get deleted.
        legacy = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ntfy_sent_messages'"
        ).fetchone()
        if legacy:
            self.db.execute(
                "INSERT OR IGNORE INTO ntfy_sent (seq_id, topic_hash, sent_at, deleted_at) "
                "SELECT sequence_id, sender_hash, sent_at, NULL FROM ntfy_sent_messages"
            )
            self.db.execute("DROP TABLE ntfy_sent_messages")

    def record_ntfy_sent(self, seq_id: str, topic_url: str, sent_at: float) -> None:
        """Remember a published ntfy sequence ID so the alert can be deleted from the phone later."""
        with self._lock, self.db:
            self._ntfy_sent_table()
            self.db.execute(
                "INSERT OR REPLACE INTO ntfy_sent VALUES (?, ?, ?, NULL)", (seq_id, _hash(topic_url), sent_at)
            )
            # ntfy keeps messages for hours, not weeks: drop rows whose delete never succeeded after a week.
            self.db.execute("DELETE FROM ntfy_sent WHERE sent_at <= ?", (sent_at - NTFY_SENT_KEEP_SECONDS,))

    def forget_ntfy_sent(self, seq_id: str) -> None:
        with self._lock, self.db:
            self._ntfy_sent_table()
            self.db.execute("DELETE FROM ntfy_sent WHERE seq_id = ?", (seq_id,))

    def ntfy_due_for_delete(self, topic_url: str, cutoff: float, limit: int) -> list[str]:
        """Sequence IDs on this topic sent at or before cutoff and not yet deleted, oldest first."""
        with self._lock, self.db:
            self._ntfy_sent_table()
            rows = self.db.execute(
                "SELECT seq_id FROM ntfy_sent WHERE topic_hash = ? AND deleted_at IS NULL AND sent_at <= ? "
                "ORDER BY sent_at LIMIT ?",
                (_hash(topic_url), cutoff, max(0, limit)),
            ).fetchall()
        return [row[0] for row in rows]

    def mark_ntfy_deleted(self, seq_id: str, deleted_at: float) -> None:
        with self._lock, self.db:
            self._ntfy_sent_table()
            self.db.execute("UPDATE ntfy_sent SET deleted_at = ? WHERE seq_id = ?", (deleted_at, seq_id))
            # Keep deleted rows for a week (a reused ID would revive a deleted alert), then drop them.
            self.db.execute(
                "DELETE FROM ntfy_sent WHERE deleted_at IS NOT NULL AND deleted_at <= ?", (deleted_at - 7 * 86400,)
            )
            self.db.execute("DELETE FROM ntfy_sent WHERE sent_at <= ?", (deleted_at - NTFY_SENT_KEEP_SECONDS,))

    def telegram_baseline(self) -> datetime | None:
        self.db.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = self.db.execute("SELECT value FROM bot_settings WHERE key = 'telegram_baseline'").fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def seed_telegram(self, alerts, now: datetime) -> bool:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            if self.db.execute("SELECT 1 FROM bot_settings WHERE key = 'telegram_baseline'").fetchone():
                return False
            for alert in alerts:
                self.db.executemany(
                    "INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, 'seeded', ?)",
                    (("telegram", _hash(key), "baseline", _expiry(key, now)) for key in set(alert.keys)),
                )
            self.db.execute("INSERT INTO bot_settings VALUES ('telegram_baseline', ?)", (now.isoformat(),))
        return True

    def _recent_stories_tables(self) -> None:
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS recent_stories (
                channel TEXT NOT NULL,
                entity TEXT NOT NULL,
                tokens TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (channel, entity, tokens)
            )
            """
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS recent_stories_lookup ON recent_stories(channel, entity, expires_at)"
        )

    def seen_similar(
        self, channel: str, entity: str, tokens: Iterable[str], now: datetime
    ) -> bool:
        token_set = frozenset(tokens)
        now_ts = int(now.timestamp())
        with self.db:
            self._recent_stories_tables()
            self.db.execute("DELETE FROM recent_stories WHERE expires_at <= ?", (now_ts,))
        if len(token_set) < SIMILAR_MIN_SHARED:
            return False
        rows = self.db.execute(
            "SELECT tokens FROM recent_stories WHERE channel = ? AND entity = ? AND expires_at > ?",
            (channel, entity, now_ts),
        ).fetchall()
        for (raw,) in rows:
            try:
                loaded = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(loaded, list):
                continue
            existing = frozenset(str(token) for token in loaded)
            if tokens_similar(token_set, existing):
                return True
        return False

    def record_story(
        self, channel: str, entity: str, tokens: Iterable[str], now: datetime
    ) -> None:
        token_set = frozenset(tokens)
        if len(token_set) < SIMILAR_MIN_SHARED:
            return
        now_ts = int(now.timestamp())
        expires_at = int((now + timedelta(hours=RECENT_STORY_TTL_HOURS)).timestamp())
        serialized = json.dumps(sorted(token_set))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._recent_stories_tables()
            self.db.execute("DELETE FROM recent_stories WHERE expires_at <= ?", (now_ts,))
            self.db.execute(
                "INSERT OR REPLACE INTO recent_stories VALUES (?, ?, ?, ?)",
                (channel, entity, serialized, expires_at),
            )

    def _feed_cache_tables(self) -> None:
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS feed_http_cache (
                url_hash TEXT PRIMARY KEY,
                etag TEXT NOT NULL,
                last_modified TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                content_type TEXT NOT NULL DEFAULT ''
            )
            """
        )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(feed_http_cache)")}
        if "body" not in columns:
            self.db.execute("ALTER TABLE feed_http_cache ADD COLUMN body TEXT NOT NULL DEFAULT ''")
        if "content_type" not in columns:
            self.db.execute("ALTER TABLE feed_http_cache ADD COLUMN content_type TEXT NOT NULL DEFAULT ''")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS feed_http_cache_expires ON feed_http_cache(expires_at)"
        )

    def get_feed_cache(self, url: str) -> tuple[str, str]:
        etag, lm, _body, _ct = self.get_feed_cache_entry(url)
        return (etag, lm)

    def get_feed_cache_entry(self, url: str, now: datetime | None = None) -> tuple[str, str, str, str]:
        url_hash = _hash(url)
        with self._lock:
            with self.db:
                self._feed_cache_tables()
            if now is not None:
                row = self.db.execute(
                    "SELECT etag, last_modified, body, content_type FROM feed_http_cache WHERE url_hash = ? AND expires_at > ?",
                    (url_hash, int(now.timestamp())),
                ).fetchone()
            else:
                row = self.db.execute(
                    "SELECT etag, last_modified, body, content_type FROM feed_http_cache WHERE url_hash = ?",
                    (url_hash,),
                ).fetchone()
        if not row:
            return ("", "", "", "")
        return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""), str(row[3] or ""))

    def set_feed_cache(
        self, url: str, etag: str, last_modified: str, now: datetime,
        *, body: str = "", content_type: str = "",
    ) -> None:
        etag_clean = (etag or "").strip()
        lm_clean = (last_modified or "").strip()
        body_clean = (body or "") if len(body or "") <= 512 * 1024 else ""
        ct_clean = (content_type or "").strip()[:120]
        now_ts = int(now.timestamp())
        expires_at = int((now + timedelta(days=FEED_CACHE_TTL_DAYS)).timestamp())
        url_hash = _hash(url)
        with self._lock:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._feed_cache_tables()
                self.db.execute("DELETE FROM feed_http_cache WHERE expires_at <= ?", (now_ts,))
                if etag_clean or lm_clean:
                    self.db.execute(
                        "INSERT OR REPLACE INTO feed_http_cache (url_hash, etag, last_modified, updated_at, expires_at, body, content_type) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (url_hash, etag_clean, lm_clean, now_ts, expires_at, body_clean, ct_clean),
                    )
                else:
                    self.db.execute("DELETE FROM feed_http_cache WHERE url_hash = ?", (url_hash,))

    def _memory_tables(self) -> None:
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_quotes (
                series TEXT NOT NULL,
                as_of TEXT NOT NULL,
                average TEXT NOT NULL,
                PRIMARY KEY (series, as_of)
            )
            """
        )

    def remember_memory_quote(self, series: str, as_of: str, average: str) -> None:
        """Store one published benchmark. The first quote for a day is the baseline."""
        if not series or not _iso_day(as_of) or not average:
            return
        with self._lock:
            with self.db:
                self._memory_tables()
                self.db.execute(
                    "INSERT OR IGNORE INTO memory_quotes (series, as_of, average) VALUES (?, ?, ?)",
                    (series[:180], as_of, average[:40]),
                )
                # Lookbacks reach 28 days; older quotes are never read again.
                cutoff = (datetime.now(timezone.utc).date() - timedelta(days=MEMORY_QUOTE_KEEP_DAYS)).isoformat()
                self.db.execute("DELETE FROM memory_quotes WHERE as_of < ?", (cutoff,))

    def memory_quote_before(self, series: str, as_of: str, min_days: int) -> tuple[str, str] | None:
        """Return the newest stored average at least min_days before as_of."""
        if not series or not _iso_day(as_of):
            return None
        cutoff = (date.fromisoformat(as_of) - timedelta(days=min_days)).isoformat()
        with self._lock:
            self._memory_tables()
            row = self.db.execute(
                """
                SELECT as_of, average FROM memory_quotes
                WHERE series = ? AND as_of <= ?
                ORDER BY as_of DESC LIMIT 1
                """,
                (series[:180], cutoff),
            ).fetchone()
        return (row[0], row[1]) if row else None


def _iso_day(value: str) -> bool:
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _hash(key: str) -> str:
    return sha256(key.encode("utf-8")).hexdigest()


def _expiry(key: str, now: datetime) -> int:
    if key.startswith("story:"):
        return int((now + timedelta(hours=IDENTIFIED_STORY_TTL_HOURS)).timestamp())
    if key.startswith("recap:"):
        return int((now + timedelta(hours=NEWS_LIMIT_WINDOW_HOURS)).timestamp())
    if key.startswith(("event:", "title:")):
        return int((now + timedelta(hours=RECENT_STORY_TTL_HOURS)).timestamp())
    return (2 ** 63) - 1
