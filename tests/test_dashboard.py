from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import dashboard


class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse] | None = None) -> None:
        self.responses = list(responses or [_FakeResponse(200, "")])
        self.calls: list[tuple[str, str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def get(self, url: str, headers=None, **_kwargs):
        self.calls.append(("GET", url, dict(headers or {})))
        return self.responses.pop(0) if self.responses else _FakeResponse(200, "")

    def delete(self, url: str, headers=None, **_kwargs):
        self.calls.append(("DELETE", url, dict(headers or {})))
        return _FakeResponse(200, "")


class DashboardUnitTests(unittest.TestCase):
    def test_title_and_url_helpers(self) -> None:
        self.assertEqual(dashboard.parse_alert_title("Nvidia · CHIPS"), ("Nvidia", "CHIPS"))
        self.assertEqual(
            dashboard.parse_alert_title("🚨 CRITICAL [AI OUTAGE] | OpenAI"),
            ("OpenAI", "AI OUTAGE"),
        )
        self.assertEqual(dashboard.parse_alert_title("Plain Headline", ["robot"]), ("Plain Headline", "ROBOT"))
        self.assertEqual(dashboard.sanitize_http_url("https://example.com/news?id=1"), "https://example.com/news?id=1")
        self.assertEqual(dashboard.sanitize_http_url("javascript:alert(1)"), "")
        self.assertEqual(dashboard.sanitize_http_url("data:text/html,hi"), "")
        self.assertEqual(dashboard.sanitize_http_url("https://user@example.com/a"), "")

        self.assertEqual(
            dashboard.build_ntfy_json_url("https://ntfy.sh/my-secret-topic", since="all", poll=True),
            "https://ntfy.sh/my-secret-topic/json?since=all&poll=1",
        )
        self.assertEqual(
            dashboard.build_ntfy_delete_url("https://ntfy.sh/my-secret-topic/", "seq 1/2"),
            "https://ntfy.sh/my-secret-topic/seq%201%2F2",
        )

    def test_store_lifecycle_dedupe_expiry_and_remote_delete(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "dash.sqlite3"
            with dashboard.DashboardStore(db, keep_hours=24.0) as store:
                msg_fresh = {
                    "id": "m1",
                    "sequence_id": "seq1",
                    "time": now - 600,
                    "event": "message",
                    "title": "Microsoft · SECURITY",
                    "message": "Service outage disrupts flights.",
                    "click": "https://example.com/msft",
                    "priority": 5,
                    "tags": ["rotating_light"],
                }
                msg_old = {
                    "id": "m_old",
                    "sequence_id": "seq_old",
                    "time": now - 25 * 3600,
                    "event": "message",
                    "title": "Old · NEWS",
                    "message": "Already past 24 hours.",
                    "priority": 3,
                }
                item, is_new = store.upsert_ntfy_message(msg_fresh, now=now)
                self.assertTrue(is_new)
                self.assertIsNotNone(item)
                self.assertTrue(item["is_critical"])
                store.upsert_ntfy_message(msg_old, now=now)

                active = store.list_payload(view="active", now=now)
                self.assertEqual([a["id"] for a in active["alerts"]], ["m1"])
                self.assertEqual(active["counts"]["critical"], 1)

                # Mark done, then verify re-ingesting same message does not revive it.
                done = store.mark_done("m1", now=now)
                self.assertTrue(done["dismissed"])
                again, is_new_again = store.upsert_ntfy_message(msg_fresh, now=now)
                self.assertFalse(is_new_again)
                self.assertTrue(again["dismissed"])
                self.assertEqual(store.list_payload(view="active", now=now)["counts"]["active"], 0)
                self.assertEqual(store.list_payload(view="cleared", now=now)["counts"]["cleared"], 1)

                # The delete echo from our own Done must not lock Undo.
                self.assertEqual(store.mark_remote_delete("seq1", now=now), [])
                restored = store.mark_done("m1", undo=True, now=now)
                self.assertFalse(restored["dismissed"])
                self.assertFalse(restored["deleted_remotely"])
                self.assertEqual(store.list_payload(view="active", now=now)["counts"]["active"], 1)

                # A delete that did not start on the dashboard still hides the card.
                msg_phone = {
                    "id": "m2",
                    "sequence_id": "seq2",
                    "time": now - 300,
                    "event": "message",
                    "title": "Nvidia · CHIPS",
                    "message": "Nvidia agrees to buy a chip designer for $20 billion.",
                    "priority": 4,
                }
                store.upsert_ntfy_message(msg_phone, now=now)
                affected = store.mark_remote_delete("seq2", now=now)
                self.assertEqual(affected, ["m2"])
                active_ids = [a["id"] for a in store.list_payload(view="active", now=now)["alerts"]]
                self.assertEqual(active_ids, ["m1"])

                # Prune removes rows older than retention window.
                msg_ancient = {
                    "id": "m_ancient",
                    "time": now - 10 * 86400,
                    "event": "message",
                    "title": "Ancient · NEWS",
                    "message": "Too old to keep.",
                }
                store.upsert_ntfy_message(msg_ancient, now=now)
                self.assertGreaterEqual(store.prune(now=now), 1)


class DashboardHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http-test.sqlite3"
        self.store = dashboard.DashboardStore(self.db_path, keep_hours=24.0)
        self.broker = dashboard.EventBroker()
        self.secret_url = "https://ntfy.sh/top-secret-topic-xyz987"
        self.secret_token = "tk_super_secret_token_123"
        now = time.time()
        self.sync_line = json.dumps({
            "id": "sync1",
            "sequence_id": "seq_sync1",
            "time": now - 120,
            "event": "message",
            "title": "OpenAI · AI",
            "message": "Model release announced with lower pricing.",
            "click": "https://openai.com/news",
            "priority": 4,
            "tags": ["robot"],
        })
        self.sessions: list[_FakeSession] = []

        def _make_session():
            sess = _FakeSession([_FakeResponse(200, self.sync_line + "\n")])
            self.sessions.append(sess)
            return sess

        self.subscriber = dashboard.NtfySubscriber(
            self.store,
            self.broker,
            ntfy_url=self.secret_url,
            ntfy_token=self.secret_token,
            session_factory=_make_session,
        )
        self.server = dashboard.DashboardServer(
            ("127.0.0.1", 0),
            store=self.store,
            broker=self.broker,
            subscriber=self.subscriber,
        )
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self.store.close()
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, str, dict[str, str]]:
        with closing(urlopen(f"{self.base}{path}", timeout=5)) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers.items())

    def _post(self, path: str, body: dict | None = None, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        req_headers = {"Content-Type": "application/json", "X-Dashboard-Request": "1"}
        if headers is not None:
            req_headers = headers
        req = Request(
            f"{self.base}{path}",
            data=json.dumps(body or {}).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        with closing(urlopen(req, timeout=5)) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_html_health_secret_isolation_and_csrf_guards(self) -> None:
        status, html, headers = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("News Wire", html)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertNotIn(self.secret_url, html)
        self.assertNotIn(self.secret_token, html)

        status, health_raw, _ = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertNotIn(self.secret_url, health_raw)
        self.assertNotIn(self.secret_token, health_raw)
        health = json.loads(health_raw)
        self.assertEqual(health["app"], "news-alert-dashboard")

        # Missing CSRF header rejected.
        with self.assertRaises(HTTPError) as ctx:
            self._post("/api/sync", headers={"Content-Type": "application/json"})
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Foreign Origin rejected.
        with self.assertRaises(HTTPError) as ctx:
            self._post(
                "/api/sync",
                headers={
                    "Content-Type": "application/json",
                    "X-Dashboard-Request": "1",
                    "Origin": "https://evil.example",
                },
            )
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_sync_done_undo_clear_all_and_restore(self) -> None:
        status, sync_res = self._post("/api/sync")
        self.assertEqual(status, 200)
        self.assertTrue(sync_res["ok"])
        self.assertEqual(sync_res["new_count"], 1)

        _, raw, _ = self._get("/api/alerts?view=active")
        self.assertNotIn(self.secret_url, raw)
        data = json.loads(raw)
        self.assertEqual(data["counts"]["active"], 1)
        self.assertEqual(data["alerts"][0]["entity"], "OpenAI")
        self.assertEqual(data["alerts"][0]["category"], "AI")

        status, done_res = self._post("/api/alerts/sync1/done", {"undo": False})
        self.assertEqual(status, 200)
        self.assertTrue(done_res["alert"]["dismissed"])

        status, undo_res = self._post("/api/alerts/sync1/done", {"undo": True})
        self.assertEqual(status, 200)
        self.assertFalse(undo_res["alert"]["dismissed"])

        status, cleared = self._post("/api/alerts/clear-all")
        self.assertEqual(status, 200)
        self.assertEqual(cleared["cleared"], 1)

        status, restored = self._post("/api/alerts/restore", {"ids": cleared["ids"]})
        self.assertEqual(status, 200)
        self.assertEqual(restored["restored"], 1)

    def test_sse_stream_delivers_status_and_live_alert(self) -> None:
        received: list[str] = []

        def _reader():
            with closing(urlopen(f"{self.base}/api/events", timeout=5)) as resp:
                for _ in range(8):
                    line = resp.readline().decode("utf-8")
                    if not line:
                        break
                    received.append(line.strip())
                    if '"id": "live99"' in line:
                        break

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        time.sleep(0.15)
        self.subscriber.handle_ndjson_line(json.dumps({
            "id": "live99",
            "time": time.time(),
            "event": "message",
            "title": "Nvidia · CHIPS",
            "message": "New GPU shipment milestone.",
            "priority": 5,
        }))
        t.join(timeout=3.0)
        joined = "\n".join(received)
        self.assertIn("event: status", joined)
        self.assertIn("event: alert", joined)
        self.assertIn('"id": "live99"', joined)

    def test_remote_delete_cannot_be_undone_and_local_undo_rearms_remote_delete(self) -> None:
        now = time.time()
        self.store.upsert_ntfy_message({
            "id": "r1",
            "sequence_id": "seq_r1",
            "time": now - 60,
            "event": "message",
            "title": "Nvidia · CHIPS",
            "message": "Chip shipments jump 40%.",
        }, now=now)
        # Local Done -> Undo resets dashboard_deleted so a later remote delete still applies.
        self.store.mark_done("r1", undo=False, now=now)
        restored = self.store.mark_done("r1", undo=True, now=now)
        self.assertFalse(restored["dismissed"])
        self.assertEqual(self.store.mark_remote_delete("seq_r1", now=now), ["r1"])
        # Remotely deleted alert cannot be restored by undo.
        still_cleared = self.store.mark_done("r1", undo=True, now=now)
        self.assertTrue(still_cleared["dismissed"])
        self.assertTrue(still_cleared["deleted_remotely"])


class LiveStreamTests(unittest.TestCase):
    def test_a_short_alert_is_shown_without_waiting_for_the_next_one(self) -> None:
        release = threading.Event()

        class Stream(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.end_headers()
                line = {"id": "m1", "event": "message", "time": time.time(), "title": "Intel · CHIPS", "message": "Intel wins an order."}
                self.wfile.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
                release.wait(10)  # like ntfy, the connection stays open and quiet

            def log_message(self, *_args):
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Stream)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as folder, dashboard.DashboardStore(Path(folder) / "d.sqlite3") as store:
            subscriber = dashboard.NtfySubscriber(
                store, dashboard.EventBroker(), ntfy_url=f"http://127.0.0.1:{server.server_address[1]}/topic",
            )
            subscriber.start()
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not store.list_payload()["alerts"]:
                    time.sleep(0.02)
                shown = store.list_payload()["alerts"]
            finally:
                release.set()
                subscriber.stop()
                server.shutdown()
                server.server_close()
        self.assertEqual([alert["entity"] for alert in shown], ["Intel"])


if __name__ == "__main__":
    unittest.main()
