"""Schema v2 compatibility tests matching AI Memory Hub's src/dashboard/peer-collab.js expectations."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from peer_collab import bus as pb  # noqa: E402


class AmhSchemaCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_dir = self.root / "peer-bus"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_schema_v2_tables_and_columns_match_amh_contract(self) -> None:
        conn = pb.open_db(self.bus_dir)
        try:
            ver = conn.execute("PRAGMA user_version;").fetchone()[0]
            self.assertEqual(ver, 2)

            expected = {
                "peers": {
                    "conversation_id",
                    "project_id",
                    "repo_root",
                    "repo_name",
                    "group_key",
                    "cwd",
                    "git_branch",
                    "base_head",
                    "title",
                    "intent",
                    "status",
                    "transcript_path",
                    "transcript_offset",
                    "last_seen_event_id",
                    "last_heartbeat",
                    "updated_at",
                },
                "file_touches": {
                    "repo_root",
                    "rel_path",
                    "conversation_id",
                    "cwd",
                    "status",
                    "touched_at",
                    "updated_at",
                },
                "negotiations": {
                    "repo_root",
                    "rel_path",
                    "from_cid",
                    "to_cid",
                    "kind",
                    "note",
                    "expires_at",
                    "created_at",
                },
                "events": {
                    "id",
                    "ts",
                    "epoch",
                    "group_key",
                    "repo_root",
                    "repo_name",
                    "from_cid",
                    "from_title",
                    "to_cid",
                    "channel",
                    "tag",
                    "summary",
                    "files_json",
                    "dedup_key",
                },
            }

            for table, cols in expected.items():
                actual = {row["name"] for row in conn.execute(f"PRAGMA table_info({table});").fetchall()}
                self.assertTrue(cols.issubset(actual), f"{table} missing columns: {cols - actual}")
        finally:
            conn.close()

    def test_dashboard_user_event_is_delivered_to_peer_unread_feed(self) -> None:
        """Events inserted by AMH Dashboard (`from_cid='dashboard-user'`, `dedup_key=''`) are consumed cleanly."""
        t0 = 1_720_000_000.0
        conn = pb.open_db(self.bus_dir)
        try:
            # Simulate AMH dashboard postPeerCollabMessage INSERT
            conn.execute(
                """
                INSERT INTO events (ts, epoch, group_key, repo_root, repo_name, from_cid, from_title, to_cid, channel, tag, summary, files_json, dedup_key)
                VALUES (?, ?, ?, '', '', 'dashboard-user', 'User (Dashboard)', '', 'bus_broadcast', 'FYI', 'Please pause releases until QA passes', '[]', '')
                """,
                (pb.utc_now_iso(t0), t0, "group:demo-app"),
            )
            conn.commit()

            unread = pb.fetch_unread_events(
                conn,
                conversation_id="session-1111",
                group_key="group:demo-app",
                since_id=0,
                now=t0 + 10,
            )
            self.assertEqual(len(unread), 1)
            self.assertEqual(unread[0]["from_cid"], "dashboard-user")
            self.assertEqual(unread[0]["summary"], "Please pause releases until QA passes")
        finally:
            conn.close()

    def test_existing_groups_file_preserved_without_overwrite(self) -> None:
        self.bus_dir.mkdir(parents=True, exist_ok=True)
        existing = {"groups": {"alpha": ["svc-a", "svc-b"]}}
        (self.bus_dir / "groups.json").write_text(json.dumps(existing), encoding="utf-8")
        loaded = pb.ensure_groups_file(self.bus_dir)
        self.assertEqual(loaded, {"alpha": ["svc-a", "svc-b"]})


if __name__ == "__main__":
    unittest.main()
