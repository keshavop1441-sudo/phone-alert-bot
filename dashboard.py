#!/usr/bin/env python3
"""Local Chrome dashboard server for News Alert Bot (backed by private ntfy.sh stream)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import socket
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit, urlunsplit

from dotenv import load_dotenv
import requests

import config as _config


ROOT = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_DB_PATH = ROOT / "dashboard-alerts.sqlite3"
DEFAULT_HTML_PATH = ROOT / "dashboard.html"
DEFAULT_LOG_PATH = ROOT / "dashboard.log"
DEFAULT_KEEP_HOURS = 24.0
PRUNE_RETENTION_DAYS = 7
SSE_QUEUE_MAX = 128
SSE_KEEPALIVE_SECONDS = 20.0
STREAM_READ_TIMEOUT = 75.0
POLL_TIMEOUT = 15.0
DELETE_TIMEOUT = 8.0

LOG = logging.getLogger("news-dashboard")

_SAFE_TITLE_SEP = " · "
_LEGACY_HEADING_RE = re.compile(r"^(?:[^\w\s]+\s*)?(?:CRITICAL|HIGH|MEDIUM|LOW)\s*\[([^\]]+)\]\s*\|\s*(.+)$", re.I)


def sanitize_http_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        return ""
    return raw


def parse_alert_title(title: str, tags: list[str] | None = None) -> tuple[str, str]:
    """Extract (entity, category) from an ntfy alert title."""
    clean = " ".join((title or "").split())
    if not clean:
        return ("News Alert", "GENERAL")
    if _SAFE_TITLE_SEP in clean:
        entity, category = clean.rsplit(_SAFE_TITLE_SEP, 1)
        entity = entity.strip()
        category = category.strip().upper()
        if entity and category:
            return (entity, category)
    match = _LEGACY_HEADING_RE.match(clean)
    if match:
        category = match.group(1).strip().upper()
        entity = match.group(2).strip()
        if entity and category:
            return (entity, category)
    if tags:
        for tag in tags:
            if tag and tag not in {"rotating_light", "zap"}:
                return (clean, tag.upper())
    return (clean, "NEWS")


def build_ntfy_json_url(topic_url: str, *, since: str = "all", poll: bool = False) -> str:
    parsed = urlsplit(topic_url.strip())
    base_path = parsed.path.rstrip("/")
    if not base_path:
        raise ValueError("NTFY_URL must include a topic path.")
    params: dict[str, str] = {"since": since or "all"}
    if poll:
        params["poll"] = "1"
    return urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}/json", urlencode(params), ""))


def build_ntfy_delete_url(topic_url: str, sequence_id: str) -> str:
    parsed = urlsplit(topic_url.strip())
    base_path = parsed.path.rstrip("/")
    if not base_path or not sequence_id:
        raise ValueError("NTFY_URL and sequence_id are required.")
    return urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}/{quote(sequence_id, safe='')}", "", ""))


def load_dashboard_config(env_path: Path | None = None) -> dict[str, Any]:
    load_dotenv(env_path or (ROOT / ".env"), override=False)
    ntfy_url = (os.getenv("NTFY_URL") or "").strip()
    ntfy_token = (os.getenv("NTFY_TOKEN") or "").strip()
    if ntfy_url and (not _config._safe_service_url(ntfy_url) or not urlsplit(ntfy_url).path.strip("/")):
        raise ValueError("NTFY_URL must be an HTTPS URL with a topic path.")

    def _int_env(name: str, default: int, lo: int, hi: int) -> int:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default
        try:
            val = int(raw)
        except ValueError:
            return default
        return max(lo, min(hi, val))

    def _float_env(name: str, default: float, lo: float, hi: float) -> float:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default
        try:
            val = float(raw)
        except ValueError:
            return default
        return max(lo, min(hi, val))

    db_raw = (os.getenv("DASHBOARD_DB_PATH") or "").strip()
    db_path = Path(db_raw) if db_raw else DEFAULT_DB_PATH
    if not db_path.is_absolute():
        db_path = ROOT / db_path

    return {
        "host": DEFAULT_HOST,
        "port": _int_env("DASHBOARD_PORT", DEFAULT_PORT, 1024, 65535),
        "ntfy_url": ntfy_url,
        "ntfy_token": ntfy_token,
        "keep_hours": _float_env("DASHBOARD_KEEP_HOURS", DEFAULT_KEEP_HOURS, 1.0, 168.0),
        "db_path": db_path,
    }


class DashboardStore:
    """Thread-safe SQLite store for cached alerts and local read/dismiss state."""

    def __init__(self, db_path: Path, *, keep_hours: float = DEFAULT_KEEP_HOURS) -> None:
        self.db_path = Path(db_path)
        self.keep_hours = keep_hours
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock, self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.execute(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    id TEXT PRIMARY KEY,
                    sequence_id TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    received_at REAL NOT NULL,
                    title TEXT NOT NULL,
                    entity TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    click_url TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 3,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    read_at REAL,
                    dismissed_at REAL,
                    deleted_remotely_at REAL
                )
                """
            )
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sent_at ON alerts(sent_at DESC)")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_seq ON alerts(sequence_id)")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(alerts)")}
            if "dashboard_deleted" not in columns:
                self.db.execute(
                    "ALTER TABLE alerts ADD COLUMN dashboard_deleted INTEGER NOT NULL DEFAULT 0"
                )

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def __enter__(self) -> "DashboardStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def upsert_ntfy_message(self, payload: dict[str, Any], *, now: float | None = None) -> tuple[dict[str, Any] | None, bool]:
        """Store an incoming ntfy message event. Returns (alert_dict, is_new)."""
        if not isinstance(payload, dict) or payload.get("event") != "message":
            return (None, False)
        msg_id = str(payload.get("id") or "").strip()
        if not msg_id:
            return (None, False)
        clock = time.time() if now is None else float(now)
        raw_time = payload.get("time")
        try:
            sent_at = float(raw_time) if raw_time is not None else clock
        except (TypeError, ValueError):
            sent_at = clock
        sequence_id = str(payload.get("sequence_id") or msg_id).strip() or msg_id
        title = str(payload.get("title") or "").strip()
        message = str(payload.get("message") or "").strip()
        if not title and not message:
            return (None, False)
        raw_tags = payload.get("tags")
        tags = [str(t).strip() for t in raw_tags if isinstance(t, str) and t.strip()] if isinstance(raw_tags, list) else []
        try:
            priority = max(1, min(5, int(payload.get("priority", 3))))
        except (TypeError, ValueError):
            priority = 3
        click_url = sanitize_http_url(payload.get("click"))
        entity, category = parse_alert_title(title, tags)
        tags_json = json.dumps(tags, ensure_ascii=False)

        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT id, dismissed_at, read_at, deleted_remotely_at FROM alerts WHERE id = ? OR (sequence_id != '' AND sequence_id = ?)",
                (msg_id, sequence_id),
            ).fetchone()
            if existing is not None:
                self.db.execute(
                    """
                    UPDATE alerts
                    SET title = ?, entity = ?, category = ?, message = ?, click_url = ?, priority = ?, tags_json = ?
                    WHERE id = ?
                    """,
                    (title, entity, category, message, click_url, priority, tags_json, existing["id"]),
                )
                row = self.db.execute("SELECT * FROM alerts WHERE id = ?", (existing["id"],)).fetchone()
                return (self._row_to_dict(row, clock), False)

            self.db.execute(
                """
                INSERT INTO alerts (
                    id, sequence_id, sent_at, received_at, title, entity, category,
                    message, click_url, priority, tags_json, read_at, dismissed_at, deleted_remotely_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
                """,
                (
                    msg_id, sequence_id, sent_at, clock, title, entity, category,
                    message, click_url, priority, tags_json,
                ),
            )
            row = self.db.execute("SELECT * FROM alerts WHERE id = ?", (msg_id,)).fetchone()
            return (self._row_to_dict(row, clock), True)

    def mark_remote_delete(self, target_id: str, *, now: float | None = None) -> list[str]:
        """Handle ntfy message_delete / message_clear events by matching id or sequence_id."""
        clean = (target_id or "").strip()
        if not clean:
            return []
        clock = time.time() if now is None else float(now)
        with self._lock, self.db:
            rows = self.db.execute(
                "SELECT id, dashboard_deleted FROM alerts WHERE id = ? OR sequence_id = ?",
                (clean, clean),
            ).fetchall()
            remote_ids = [str(r["id"]) for r in rows if not int(r["dashboard_deleted"] or 0)]
            if not remote_ids:
                return []
            placeholders = ",".join("?" for _ in remote_ids)
            self.db.execute(
                f"UPDATE alerts SET deleted_remotely_at = COALESCE(deleted_remotely_at, ?), dismissed_at = COALESCE(dismissed_at, ?) WHERE id IN ({placeholders})",
                (clock, clock, *remote_ids),
            )
            return remote_ids

    def mark_done(self, alert_id: str, *, undo: bool = False, now: float | None = None) -> dict[str, Any] | None:
        clock = time.time() if now is None else float(now)
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            if row is None:
                return None
            if undo:
                self.db.execute(
                    "UPDATE alerts SET dismissed_at = NULL, dashboard_deleted = 0 WHERE id = ? AND deleted_remotely_at IS NULL",
                    (alert_id,),
                )
            else:
                self.db.execute(
                    "UPDATE alerts SET dismissed_at = ?, read_at = COALESCE(read_at, ?), dashboard_deleted = 1 WHERE id = ?",
                    (clock, clock, alert_id),
                )
            updated = self.db.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return self._row_to_dict(updated, clock)

    def mark_read(self, alert_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        clock = time.time() if now is None else float(now)
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            if row is None:
                return None
            self.db.execute(
                "UPDATE alerts SET read_at = COALESCE(read_at, ?) WHERE id = ?",
                (clock, alert_id),
            )
            updated = self.db.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return self._row_to_dict(updated, clock)

    def clear_all_active(self, *, now: float | None = None) -> list[dict[str, Any]]:
        clock = time.time() if now is None else float(now)
        cutoff = clock - self.keep_hours * 3600.0
        with self._lock, self.db:
            rows = self.db.execute(
                """
                SELECT * FROM alerts
                WHERE dismissed_at IS NULL AND deleted_remotely_at IS NULL AND sent_at > ?
                """,
                (cutoff,),
            ).fetchall()
            if not rows:
                return []
            ids = [str(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            self.db.execute(
                f"UPDATE alerts SET dismissed_at = ?, read_at = COALESCE(read_at, ?), dashboard_deleted = 1 WHERE id IN ({placeholders})",
                (clock, clock, *ids),
            )
            return [self._row_to_dict(r, clock) for r in rows]

    def restore_ids(self, alert_ids: list[str], *, now: float | None = None) -> int:
        clean_ids = [str(aid).strip() for aid in alert_ids if isinstance(aid, str) and aid.strip()]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, self.db:
            cur = self.db.execute(
                f"UPDATE alerts SET dismissed_at = NULL, dashboard_deleted = 0 WHERE id IN ({placeholders}) AND deleted_remotely_at IS NULL",
                clean_ids,
            )
            return int(cur.rowcount or 0)

    def prune(self, *, now: float | None = None) -> int:
        clock = time.time() if now is None else float(now)
        retention_cutoff = clock - PRUNE_RETENTION_DAYS * 86400.0
        with self._lock, self.db:
            cur = self.db.execute("DELETE FROM alerts WHERE sent_at <= ?", (retention_cutoff,))
            return int(cur.rowcount or 0)

    def latest_cursor(self) -> str:
        with self._lock:
            row = self.db.execute("SELECT id, sent_at FROM alerts ORDER BY sent_at DESC LIMIT 1").fetchone()
        if row is None:
            return "all"
        # Overlap by 5 minutes so clock skew never drops an alert across reconnects.
        return str(max(0, int(float(row["sent_at"]) - 300)))

    def list_payload(self, *, view: str = "active", now: float | None = None) -> dict[str, Any]:
        clock = time.time() if now is None else float(now)
        cutoff = clock - self.keep_hours * 3600.0
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM alerts WHERE sent_at > ? ORDER BY sent_at DESC, received_at DESC LIMIT 200",
                (cutoff,),
            ).fetchall()

        active: list[dict[str, Any]] = []
        cleared: list[dict[str, Any]] = []
        categories: dict[str, int] = {}
        critical_count = 0
        for row in rows:
            item = self._row_to_dict(row, clock)
            if item["dismissed"] or item["deleted_remotely"]:
                cleared.append(item)
            else:
                active.append(item)
                cat = item["category"]
                categories[cat] = categories.get(cat, 0) + 1
                if item["is_critical"]:
                    critical_count += 1

        selected = cleared if view == "cleared" else active
        return {
            "view": "cleared" if view == "cleared" else "active",
            "alerts": selected,
            "counts": {
                "active": len(active),
                "critical": critical_count,
                "cleared": len(cleared),
                "total_window": len(rows),
            },
            "categories": sorted(
                [{"name": k, "count": v} for k, v in categories.items()],
                key=lambda c: (-c["count"], c["name"]),
            ),
            "keep_hours": self.keep_hours,
            "server_time": clock,
        }

    def _row_to_dict(self, row: sqlite3.Row, now: float) -> dict[str, Any]:
        try:
            tags = json.loads(row["tags_json"] or "[]")
            if not isinstance(tags, list):
                tags = []
        except ValueError:
            tags = []
        sent_at = float(row["sent_at"])
        expires_at = sent_at + self.keep_hours * 3600.0
        priority = int(row["priority"])
        is_critical = priority >= 5 or "rotating_light" in tags
        return {
            "id": str(row["id"]),
            "sequence_id": str(row["sequence_id"]),
            "sent_at": sent_at,
            "sent_iso": datetime.fromtimestamp(sent_at, timezone.utc).isoformat(),
            "expires_at": expires_at,
            "expires_in_seconds": max(0, int(expires_at - now)),
            "title": str(row["title"]),
            "entity": str(row["entity"]),
            "category": str(row["category"]),
            "message": str(row["message"]),
            "click_url": str(row["click_url"]),
            "priority": priority,
            "is_critical": is_critical,
            "tags": tags,
            "read": row["read_at"] is not None,
            "dismissed": row["dismissed_at"] is not None,
            "deleted_remotely": row["deleted_remotely_at"] is not None,
        }


class EventBroker:
    """Thread-safe fan-out queue for Server-Sent Events clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[tuple[str, dict[str, Any]]]] = set()

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        client: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=SSE_QUEUE_MAX)
        with self._lock:
            self._clients.add(client)
        return client

    def unsubscribe(self, client: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            self._clients.discard(client)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.put_nowait((event, data))
            except queue.Full:
                try:
                    client.get_nowait()
                    client.put_nowait((event, data))
                except (queue.Empty, queue.Full):
                    pass


class NtfySubscriber:
    """Background daemon that backfills and live-streams alerts from the configured private ntfy topic."""

    def __init__(
        self,
        store: DashboardStore,
        broker: EventBroker,
        *,
        ntfy_url: str,
        ntfy_token: str = "",
        session_factory=requests.Session,
    ) -> None:
        self.store = store
        self.broker = broker
        self.ntfy_url = ntfy_url.strip()
        self.ntfy_token = ntfy_token.strip()
        self._session_factory = session_factory
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._status = "configured" if self.ntfy_url else "unconfigured"
        self._last_connected_at: float | None = None
        self._last_sync_at: float | None = None
        self._last_error: str = "" if self.ntfy_url else "NTFY_URL is not set in .env."
        self._active_response: requests.Response | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/x-ndjson, application/json"}
        if self.ntfy_token:
            headers["Authorization"] = f"Bearer {self.ntfy_token}"
        return headers

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "configured": bool(self.ntfy_url),
                "last_connected_at": self._last_connected_at,
                "last_sync_at": self._last_sync_at,
                "last_error": self._last_error,
            }

    def _set_status(self, status: str, *, error: str = "", connected: bool = False, synced: bool = False) -> None:
        now = time.time()
        with self._lock:
            self._status = status
            self._last_error = error
            if connected:
                self._last_connected_at = now
            if synced:
                self._last_sync_at = now
        self.broker.publish("status", self.status_snapshot())

    def handle_ndjson_line(self, raw_line: str, *, emit_alert: bool = True) -> bool:
        line = raw_line.strip()
        if not line:
            return False
        try:
            payload = json.loads(line)
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        event = payload.get("event")
        if event == "open":
            self._set_status("live", error="", connected=True, synced=True)
            return False
        if event == "keepalive":
            with self._lock:
                self._status = "live"
                self._last_sync_at = time.time()
                self._last_error = ""
            return False
        if event == "message":
            alert, is_new = self.store.upsert_ntfy_message(payload)
            with self._lock:
                self._last_sync_at = time.time()
            if alert is not None and is_new and not alert["dismissed"] and alert["expires_in_seconds"] > 0:
                if emit_alert:
                    self.broker.publish("alert", alert)
                return True
            return False
        if event in {"message_delete", "message_clear"}:
            target = str(payload.get("sequence_id") or payload.get("id") or "")
            affected = self.store.mark_remote_delete(target)
            if affected:
                self.broker.publish("refresh", {"reason": event, "ids": affected})
            return False
        return False

    def sync_once(self, *, since: str = "all") -> dict[str, Any]:
        if not self.ntfy_url:
            return {"ok": False, "new_count": 0, "error": "NTFY_URL is not set in .env."}
        url = build_ntfy_json_url(self.ntfy_url, since=since, poll=True)
        new_count = 0
        try:
            with self._session_factory() as session:
                resp = session.get(url, headers=self._headers(), timeout=POLL_TIMEOUT, allow_redirects=False)
                if resp.status_code != 200:
                    err = f"ntfy returned HTTP {resp.status_code}"
                    self._set_status("error", error=err)
                    return {"ok": False, "new_count": 0, "error": err}
                for line in resp.text.splitlines():
                    if self.handle_ndjson_line(line, emit_alert=False):
                        new_count += 1
        except requests.RequestException:
            err = "Could not reach ntfy server."
            self._set_status("reconnecting", error=err)
            return {"ok": False, "new_count": 0, "error": err}
        self.store.prune()
        with self._lock:
            self._last_sync_at = time.time()
            if self._status != "live":
                self._status = "synced"
            self._last_error = ""
        self.broker.publish("refresh", {"reason": "sync", "new_count": new_count})
        return {"ok": True, "new_count": new_count}

    def delete_remote_async(self, sequence_id: str) -> None:
        if not self.ntfy_url or not sequence_id:
            return

        def _worker() -> None:
            try:
                url = build_ntfy_delete_url(self.ntfy_url, sequence_id)
                headers = {}
                if self.ntfy_token:
                    headers["Authorization"] = f"Bearer {self.ntfy_token}"
                with self._session_factory() as session:
                    session.delete(url, headers=headers, timeout=DELETE_TIMEOUT, allow_redirects=False)
            except (ValueError, requests.RequestException):
                pass

        threading.Thread(target=_worker, daemon=True, name="ntfy-remote-delete").start()

    def start(self) -> None:
        if not self.ntfy_url or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="ntfy-stream")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            resp = self._active_response
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        backoff = 2.0
        first_connect = True
        last_prune = 0.0
        while not self._stop.is_set():
            now = time.time()
            if now - last_prune >= 600.0:
                try:
                    self.store.prune(now=now)
                except sqlite3.Error:
                    pass
                last_prune = now

            since = "all" if first_connect else self.store.latest_cursor()
            url = build_ntfy_json_url(self.ntfy_url, since=since, poll=False)
            try:
                with self._session_factory() as session:
                    with session.get(
                        url,
                        headers=self._headers(),
                        stream=True,
                        timeout=(10.0, STREAM_READ_TIMEOUT),
                        allow_redirects=False,
                    ) as resp:
                        with self._lock:
                            self._active_response = resp
                        if resp.status_code != 200:
                            self._set_status("reconnecting", error=f"Stream returned HTTP {resp.status_code}.")
                        else:
                            saw_event = False
                            # The default waits for 512 bytes, which held a short alert back for up to minutes.
                            for raw in resp.iter_lines(chunk_size=1, decode_unicode=True):
                                if self._stop.is_set():
                                    break
                                if raw:
                                    saw_event = True
                                    first_connect = False
                                    backoff = 2.0
                                    self.handle_ndjson_line(raw)
                            if not self._stop.is_set():
                                self._set_status(
                                    "reconnecting",
                                    error="" if saw_event else "Stream closed unexpectedly; reconnecting.",
                                )
            except requests.RequestException:
                if not self._stop.is_set():
                    self._set_status("reconnecting", error="Connection paused; retrying automatically.")
            except Exception as exc:
                LOG.warning("Dashboard stream loop hit unexpected %s; reconnecting.", type(exc).__name__)
                if not self._stop.is_set():
                    self._set_status("reconnecting", error="Temporary stream error; retrying automatically.")
            finally:
                with self._lock:
                    self._active_response = None

            if not self._stop.is_set():
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 1.8)


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: DashboardStore,
        broker: EventBroker,
        subscriber: NtfySubscriber,
        html_path: Path = DEFAULT_HTML_PATH,
    ) -> None:
        self.store = store
        self.broker = broker
        self.subscriber = subscriber
        self.html_path = Path(html_path)
        self.started_at = time.time()
        self.stop_event = threading.Event()
        super().__init__(server_address, DashboardRequestHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class DashboardRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), format % args)

    def _allowed_origin(self) -> bool:
        port = self.server.server_address[1]
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin not in allowed:
            return False
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            parsed = urlsplit(referer)
            ref_origin = f"{parsed.scheme}://{parsed.netloc}"
            if ref_origin not in allowed:
                return False
        return True

    def _drain_body(self) -> bytes:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        if length > 65536:
            self.close_connection = True
            return b""
        return self.rfile.read(length)

    def _check_post_csrf(self) -> bool:
        if not self._allowed_origin():
            self._drain_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected."})
            return False
        if (self.headers.get("X-Dashboard-Request") or "").strip() != "1":
            self._drain_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing X-Dashboard-Request header."})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any]:
        body = self._drain_body()
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _write_common_headers(self, content_type: str, content_length: int | None = None) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._write_common_headers("application/json; charset=utf-8", len(data))
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self) -> None:
        try:
            data = self.server.html_path.read_bytes()
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "dashboard.html is missing."})
            return
        self.send_response(HTTPStatus.OK)
        self._write_common_headers("text/html; charset=utf-8", len(data))
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def _handle_sse(self) -> None:
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        client = self.server.broker.subscribe()
        try:
            init_payload = json.dumps(self.server.subscriber.status_snapshot(), ensure_ascii=False)
            self.wfile.write(f"event: status\ndata: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()
            last_sent = time.monotonic()
            while not self.server.stop_event.is_set():
                try:
                    event_name, data = client.get(timeout=min(1.0, SSE_KEEPALIVE_SECONDS))
                    encoded = json.dumps(data, ensure_ascii=False)
                    self.wfile.write(f"event: {event_name}\ndata: {encoded}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_sent = time.monotonic()
                except queue.Empty:
                    if time.monotonic() - last_sent >= SSE_KEEPALIVE_SECONDS:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_sent = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.broker.unsubscribe(client)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send_html()
            return
        if path == "/api/health":
            snap = self.server.subscriber.status_snapshot()
            counts = self.server.store.list_payload(view="active")["counts"]
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "app": "news-alert-dashboard",
                    "pid": os.getpid(),
                    "started_at": self.server.started_at,
                    "stream": snap,
                    "counts": counts,
                },
            )
            return
        if path == "/api/alerts":
            query = parse_qs(parsed.query)
            view = (query.get("view", ["active"])[0] or "active").lower()
            payload = self.server.store.list_payload(view=view)
            payload["stream"] = self.server.subscriber.status_snapshot()
            self._send_json(HTTPStatus.OK, payload)
            return
        if path == "/api/events":
            self._handle_sse()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        if not self._check_post_csrf():
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/api/sync":
            self._drain_body()
            result = self.server.subscriber.sync_once(since="all")
            self._send_json(HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_GATEWAY, result)
            return
        if path == "/api/alerts/clear-all":
            self._drain_body()
            cleared = self.server.store.clear_all_active()
            for item in cleared:
                self.server.subscriber.delete_remote_async(item["sequence_id"])
            ids = [item["id"] for item in cleared]
            self.server.broker.publish("refresh", {"reason": "clear_all", "ids": ids})
            self._send_json(HTTPStatus.OK, {"ok": True, "cleared": len(ids), "ids": ids})
            return
        if path == "/api/alerts/restore":
            body = self._read_json_body()
            ids = body.get("ids") if isinstance(body.get("ids"), list) else []
            restored = self.server.store.restore_ids(ids)
            self.server.broker.publish("refresh", {"reason": "restore"})
            self._send_json(HTTPStatus.OK, {"ok": True, "restored": restored})
            return

        match = re.fullmatch(r"/api/alerts/([^/]+)/(done|read)", path)
        if match:
            alert_id, action = unquote(match.group(1)), match.group(2)
            body = self._read_json_body()
            if action == "done":
                undo = bool(body.get("undo", False))
                updated = self.server.store.mark_done(alert_id, undo=undo)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Alert not found."})
                    return
                if not undo:
                    self.server.subscriber.delete_remote_async(updated["sequence_id"])
                self.server.broker.publish("refresh", {"reason": "done", "id": alert_id, "undo": undo})
                self._send_json(HTTPStatus.OK, {"ok": True, "alert": updated})
                return
            if action == "read":
                updated = self.server.store.mark_read(alert_id)
                if updated is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Alert not found."})
                    return
                self.server.broker.publish("refresh", {"reason": "read", "id": alert_id})
                self._send_json(HTTPStatus.OK, {"ok": True, "alert": updated})
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})


def _configure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.setLevel(logging.INFO)
    LOG.handlers.clear()
    LOG.addHandler(handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local Chrome News Alert dashboard server.")
    parser.add_argument("--port", type=int, default=None, help=f"Localhost port (default {DEFAULT_PORT})")
    parser.add_argument("--db", type=Path, default=None, help="SQLite cache path")
    parser.add_argument("--keep-hours", type=float, default=None, help="Hours before alerts auto-expire")
    args = parser.parse_args(argv)

    _configure_logging(DEFAULT_LOG_PATH)
    cfg = load_dashboard_config()
    port = args.port or cfg["port"]
    db_path = args.db or cfg["db_path"]
    keep_hours = args.keep_hours if args.keep_hours is not None else cfg["keep_hours"]

    store = DashboardStore(db_path, keep_hours=keep_hours)
    broker = EventBroker()
    subscriber = NtfySubscriber(
        store,
        broker,
        ntfy_url=cfg["ntfy_url"],
        ntfy_token=cfg["ntfy_token"],
    )
    try:
        server = DashboardServer(
            (DEFAULT_HOST, port),
            store=store,
            broker=broker,
            subscriber=subscriber,
        )
    except OSError as exc:
        LOG.info("Dashboard already running on http://%s:%d (%s); exiting.", DEFAULT_HOST, port, exc)
        store.close()
        return 0

    LOG.info("Starting News Alert Dashboard on http://%s:%d (keep_hours=%.1f)", DEFAULT_HOST, port, keep_hours)
    subscriber.start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        LOG.info("Shutting down News Alert Dashboard")
        server.stop_event.set()
        subscriber.stop()
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
