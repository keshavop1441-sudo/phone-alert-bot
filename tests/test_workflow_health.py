import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from contextlib import closing


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/alerts.yml"


class HostedStateRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = WORKFLOW.read_text(encoding="utf-8")
        step = text.split("      - name: Recover and verify deduplication state", 1)[1]
        script = re.search(r"(?ms)^          python - <<'PY'\n(.*?)^          PY$", step)
        cls.verify_script = textwrap.dedent(script[1])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / ".alert-state/seen_alerts.sqlite3"
        self.path.parent.mkdir()
        self.output = self.root / "workflow-output.txt"

    def verify_state(self, poll_outcome):
        return subprocess.run(
            [sys.executable, "-B", "-c", self.verify_script],
            cwd=self.root,
            env={**os.environ, "GITHUB_OUTPUT": str(self.output), "POLL_OUTCOME": poll_outcome},
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_recovery_rolls_back_a_hot_journal_before_caching(self):
        original = "committed-" + "a" * 300
        inflight = "inflight-" + "b" * 300
        with closing(sqlite3.connect(self.path)) as database:
            database.execute("PRAGMA page_size=512")
            database.execute("CREATE TABLE deliveries (value TEXT NOT NULL)")
            database.executemany("INSERT INTO deliveries VALUES (?)", [(original,)] * 80)
            database.commit()

        interrupted_write = textwrap.dedent("""
            import os
            import sqlite3
            import sys

            database = sqlite3.connect(sys.argv[1])
            database.execute("PRAGMA journal_mode=DELETE")
            database.execute("PRAGMA cache_size=8")
            database.execute("PRAGMA cache_spill=ON")
            database.execute("BEGIN IMMEDIATE")
            database.execute("UPDATE deliveries SET value=?", (sys.argv[2],))
            os._exit(0)
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", interrupted_write, str(self.path), inflight],
            check=True,
            capture_output=True,
            timeout=10,
        )
        journal = self.path.with_name(self.path.name + "-journal")
        self.assertGreater(journal.stat().st_size, 512)
        self.assertIn(inflight.encode(), self.path.read_bytes())

        result = self.verify_state("failure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text().strip(), "status=verified")
        self.assertFalse(journal.exists())
        with closing(sqlite3.connect(self.path)) as database:
            self.assertEqual(database.execute("SELECT DISTINCT value FROM deliveries").fetchall(), [(original,)])

    def test_corrupt_database_is_ineligible_for_cache_and_fails_visibly(self):
        self.path.write_bytes(b"not a sqlite database")
        result = self.verify_state("failure")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.output.read_text().strip(), "status=invalid")
        self.assertIn("SQLite deduplication state failed recovery or verification", result.stdout)

    def test_successful_poll_without_database_is_a_workflow_failure(self):
        result = self.verify_state("success")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.output.read_text().strip(), "status=missing")
        self.assertIn("without producing a deduplication database", result.stdout)


if __name__ == "__main__":
    unittest.main()
