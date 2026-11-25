from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import sqlite3
from uuid import uuid4


WHATSAPP_DAILY_LIMIT = 20
WHATSAPP_MIN_INTERVAL_SECONDS = 60
WHATSAPP_DAILY_WINDOW_SECONDS = 24 * 60 * 60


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
        self.db = sqlite3.connect(path, timeout=15)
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

    def claim(self, channel: str, keys: tuple[str, ...], now: datetime) -> str | None:
        claim_id = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM deliveries WHERE expires_at <= ?", (int(now.timestamp()),))
            if self.seen(channel, keys, now):
                return None
            self.db.executemany(
                "INSERT INTO deliveries VALUES (?, ?, ?, 'claimed', ?)",
                ((channel, _hash(key), claim_id, _expiry(key, now)) for key in dict.fromkeys(keys)),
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
            # Keep one slot for the cap notice until it has been sent.
            if (used or 0) >= limit - int(not notice_sent):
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
                "SELECT MAX(reserved_at), SUM(possibly_sent) FROM ntfy_attempts WHERE sender_hash = ?",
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


def _hash(key: str) -> str:
    return sha256(key.encode("utf-8")).hexdigest()


def _expiry(key: str, now: datetime) -> int:
    if key.startswith(("event:", "title:")):
        return int((now + timedelta(hours=36)).timestamp())
    return (2 ** 63) - 1
