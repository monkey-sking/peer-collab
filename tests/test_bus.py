"""Tests for core bus engine, bus-dir resolution, groups, coalescing, pruning, and CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from peer_collab import bus as pb  # noqa: E402
from peer_collab import events as pe  # noqa: E402


def _init_git_repo(repo_dir: Path, filename: str = "app.swift", content: str = "let x = 1\n") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo_dir,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    fpath = repo_dir / filename
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
    return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=repo_dir).decode().strip()


class BusCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_dir = self.root / "peer-bus"
        self.prev_bus_dir = os.environ.get("PEER_BUS_DIR")
        os.environ.pop("PEER_BUS_DIR", None)

    def tearDown(self) -> None:
        if self.prev_bus_dir is None:
            os.environ.pop("PEER_BUS_DIR", None)
        else:
            os.environ["PEER_BUS_DIR"] = self.prev_bus_dir
        self.tmp.cleanup()

    def test_bus_dir_resolution_priority(self) -> None:
        fake_home = self.root / "home"
        fake_home.mkdir()

        # 1. Pure standalone default (~/.peer-collab) when AMH is absent
        path, src = pb.resolve_bus_dir_with_source(home=fake_home)
        self.assertEqual(path, fake_home / ".peer-collab")
        self.assertEqual(src, "standalone")
        self.assertFalse((fake_home / ".ai-memory").exists())

        # 2. Auto-detects AMH when ~/.ai-memory/peer-bus exists
        amh_dir = fake_home / ".ai-memory" / "peer-bus"
        amh_dir.mkdir(parents=True)
        path2, src2 = pb.resolve_bus_dir_with_source(home=fake_home)
        self.assertEqual(path2, amh_dir)
        self.assertEqual(src2, "amh_auto")

        # 3. Config file overrides AMH auto-detect
        cfg_dir = fake_home / ".peer-collab"
        cfg_dir.mkdir(parents=True)
        custom_bus = self.root / "custom-from-config"
        (cfg_dir / "config.json").write_text(json.dumps({"bus_dir": str(custom_bus)}), encoding="utf-8")
        path3, src3 = pb.resolve_bus_dir_with_source(home=fake_home)
        self.assertEqual(path3, custom_bus)
        self.assertEqual(src3, "config")

        # 4. PEER_BUS_DIR env var overrides config
        env_bus = self.root / "custom-from-env"
        os.environ["PEER_BUS_DIR"] = str(env_bus)
        path4, src4 = pb.resolve_bus_dir_with_source(home=fake_home)
        self.assertEqual(path4, env_bus)
        self.assertEqual(src4, "env")

        # 5. Explicit argument overrides everything
        arg_bus = self.root / "custom-from-arg"
        path5, src5 = pb.resolve_bus_dir_with_source(arg_bus, home=fake_home)
        self.assertEqual(path5, arg_bus)
        self.assertEqual(src5, "arg")

    def test_default_groups_empty_and_group_crud_cli(self) -> None:
        self.assertEqual(pb.DEFAULT_GROUPS, {})
        groups = pb.ensure_groups_file(self.bus_dir)
        self.assertEqual(groups, {})

        env = dict(os.environ, PEER_BUS_DIR=str(self.bus_dir))
        p_set = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "groups", "--set", "my-app", "ios-app,api-worker,web-site"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(p_set.stdout)
        self.assertEqual(out["groups"]["my-app"], ["ios-app", "api-worker", "web-site"])

        p_rm = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "groups", "--remove", "my-app"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(p_rm.stdout)["groups"], {})

    def test_scratch_filter_protects_project_claude_config(self) -> None:
        self.assertTrue(pb.is_non_project_scratch("/tmp/scratch.py"))
        self.assertTrue(pb.is_non_project_scratch("/home/dev/.peer-collab/bus.sqlite"))
        self.assertTrue(pb.is_non_project_scratch("/home/dev/.ai-memory/peer-bus/bus.sqlite"))
        self.assertTrue(pb.is_non_project_scratch("/home/dev/.gemini/config/plugins/a.json"))
        self.assertTrue(pb.is_non_project_scratch("/home/dev/.claude/projects/foo/transcript.jsonl"))
        # Repo-local .claude/settings.json is a real project file and should NOT be filtered
        self.assertFalse(pb.is_non_project_scratch("/home/dev/work/api-worker/.claude/settings.json"))
        # Real git repos under /tmp (common on Linux/CI) should NOT be treated as scratch
        tmp_repo = Path(tempfile.mkdtemp(prefix="peer-collab-git-", dir="/tmp"))
        try:
            _init_git_repo(tmp_repo, "src/main.py", "print(1)\n")
            self.assertFalse(pb.is_non_project_scratch(str(tmp_repo / "src" / "main.py")))
        finally:
            import shutil
            shutil.rmtree(tmp_repo, ignore_errors=True)

    def test_prune_and_doctor_cli(self) -> None:
        now = 1_705_000_000.0
        ios = self.root / "ios-app"
        _init_git_repo(ios, "App/Foo.swift")
        pb.save_groups_file(self.bus_dir, {"demo-app": ["ios-app", "api-worker"]})
        conn = pb.open_db(self.bus_dir)

        pb.upsert_peer(
            conn,
            conversation_id="stale-peer-11111111",
            repo_root=str(ios),
            repo_name="ios-app",
            group_key="group:demo-app",
            title="20d old peer",
            status="idle",
            now=now - 20 * 86400,
        )
        pb.upsert_peer(
            conn,
            conversation_id="fresh-peer-22222222",
            repo_root=str(ios),
            repo_name="ios-app",
            group_key="group:demo-app",
            title="Fresh working peer",
            status="working",
            now=now - 30,
        )
        pb.record_file_touch(
            conn,
            repo_root=str(ios),
            rel_path="App/Old.swift",
            conversation_id="stale-peer-11111111",
            cwd=str(ios),
            status="idle_dirty",
            now=now - 30 * 3600,
        )
        pb.record_file_touch(
            conn,
            repo_root=str(ios),
            rel_path="App/New.swift",
            conversation_id="fresh-peer-22222222",
            cwd=str(ios),
            status="active",
            now=now - 60,
        )
        pb.record_negotiation(
            conn,
            repo_root=str(ios),
            rel_path="App/Old.swift",
            from_cid="stale-peer-11111111",
            to_cid="fresh-peer-22222222",
            ttl_sec=60.0,
            now=now - 3600,
        )
        pb.record_negotiation(
            conn,
            repo_root=str(ios),
            rel_path="App/New.swift",
            from_cid="fresh-peer-22222222",
            to_cid="stale-peer-11111111",
            ttl_sec=1800.0,
            now=now - 10,
        )
        pb.record_event(
            conn,
            self.bus_dir,
            group_key="group:demo-app",
            from_cid="stale-peer-11111111",
            summary="10d old event",
            now=now - 10 * 86400,
            write_log=False,
        )
        pb.record_event(
            conn,
            self.bus_dir,
            group_key="group:demo-app",
            from_cid="fresh-peer-22222222",
            summary="Fresh event",
            now=now - 120,
            write_log=False,
        )

        counts = pb.prune_stale_data(conn, self.bus_dir, now=now)
        self.assertEqual(counts, {"negotiations": 1, "file_touches": 1, "events": 1, "peers": 1})
        self.assertTrue((self.bus_dir / ".last_prune").is_file())
        self.assertIsNone(pb.maybe_auto_prune(conn, self.bus_dir, now=now + 600))
        conn.close()

        env = dict(os.environ, PEER_BUS_DIR=str(self.bus_dir), PEER_COLLAB_SESSION_ID="cli-tester-00000000")
        doc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "doctor"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        doc_json = json.loads(doc.stdout)
        self.assertTrue(doc_json["ok"])
        self.assertEqual(doc_json["schema_version"], 2)
        self.assertEqual(doc_json["bus_dir_source"], "env")
        self.assertEqual(doc_json["counts"]["peers"], 1)

    def test_non_repo_peer_receives_directed_bus_note_on_turn_sync(self) -> None:
        now = 1_706_000_000.0
        non_repo_dir = self.root / "outside-scratch-workspace"
        non_repo_dir.mkdir(parents=True, exist_ok=True)

        repo_dir = self.root / "some-repo"
        _init_git_repo(repo_dir, "main.py", "x = 1\n")

        non_repo_cid = "nonrepo-1111-2222-3333-444444444444"
        sender_cid = "sender00-aaaa-bbbb-cccc-dddddddddddd"

        # Initial start with no unread directed notes -> empty response, cursor stays 0
        ctx_start = pe.HookContext(
            harness="antigravity",
            session_id=non_repo_cid,
            project_id="outside-of-project",
            cwd=str(non_repo_dir),
            user_prompt="Inspect standalone logs",
        )
        res_start = pe.on_session_start(ctx_start, bus_dir=self.bus_dir, now=now, query_ls=False)
        self.assertEqual(res_start, {})

        conn = pb.open_db(self.bus_dir)
        peer_row = conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (non_repo_cid,)).fetchone()
        self.assertIsNotNone(peer_row)
        self.assertEqual(peer_row["group_key"], "")
        self.assertEqual(peer_row["last_seen_event_id"], 0)

        # Record an unrelated repo broadcast and a directed bus_note to non_repo_cid
        bcast_id = pb.record_event(
            conn,
            self.bus_dir,
            group_key=f"repo:{repo_dir}",
            repo_root=str(repo_dir),
            repo_name="some-repo",
            from_cid=sender_cid,
            from_title="Repo Worker",
            to_cid="",
            channel="bus_broadcast",
            tag="FYI",
            summary="Unrelated group broadcast from some-repo",
            now=now + 5,
            write_log=False,
        )
        note_id = pb.record_event(
            conn,
            self.bus_dir,
            group_key=f"repo:{repo_dir}",
            repo_root=str(repo_dir),
            repo_name="some-repo",
            from_cid=sender_cid,
            from_title="Repo Worker",
            to_cid=non_repo_cid,
            channel="bus_note",
            tag="HANDOFF",
            summary="[HANDOFF] Directed note to outside-of-project session",
            now=now + 10,
            write_log=False,
        )
        # Another unrelated repo broadcast AFTER the directed note
        later_bcast_id = pb.record_event(
            conn,
            self.bus_dir,
            group_key=f"repo:{repo_dir}",
            repo_root=str(repo_dir),
            repo_name="some-repo",
            from_cid=sender_cid,
            from_title="Repo Worker",
            to_cid="",
            channel="bus_broadcast",
            tag="FYI",
            summary="Later unrelated broadcast",
            now=now + 12,
            write_log=False,
        )
        conn.close()
        self.assertIsNotNone(bcast_id)
        self.assertIsNotNone(note_id)
        self.assertIsNotNone(later_bcast_id)

        # Next turn on_turn_sync receives the directed note, ignores unrelated broadcasts
        ctx_turn1 = pe.HookContext(
            harness="antigravity",
            session_id=non_repo_cid,
            project_id="outside-of-project",
            cwd=str(non_repo_dir),
            invocation_num=1,
        )
        res_turn1 = pe.on_turn_sync(ctx_turn1, bus_dir=self.bus_dir, now=now + 15, query_ls=False)
        self.assertEqual(res_turn1.get("scope"), "direct")
        self.assertIn("Directed note to outside-of-project session", res_turn1["system_text"])
        self.assertIn("[TO YOU]", res_turn1["system_text"])
        self.assertNotIn("Unrelated group broadcast", res_turn1["system_text"])
        self.assertNotIn("Later unrelated broadcast", res_turn1["system_text"])
        self.assertIn("Peer Collab (direct)", res_turn1["user_markdown"])

        conn = pb.open_db(self.bus_dir)
        updated_row = conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (non_repo_cid,)).fetchone()
        conn.close()
        self.assertEqual(updated_row["last_seen_event_id"], note_id)

        # Subsequent turn does NOT re-inject the note and still ignores unrelated broadcasts
        ctx_turn2 = pe.HookContext(
            harness="antigravity",
            session_id=non_repo_cid,
            project_id="outside-of-project",
            cwd=str(non_repo_dir),
            invocation_num=2,
        )
        res_turn2 = pe.on_turn_sync(ctx_turn2, bus_dir=self.bus_dir, now=now + 20, query_ls=False)
        self.assertEqual(res_turn2, {})

    def test_non_repo_peer_receives_directed_bus_note_on_session_start(self) -> None:
        now = 1_706_100_000.0
        non_repo_dir = self.root / "fresh-outside-dir"
        non_repo_dir.mkdir(parents=True, exist_ok=True)

        repo_dir = self.root / "other-repo"
        _init_git_repo(repo_dir, "index.js", "console.log(1)\n")

        fresh_cid = "freshnon-5555-6666-7777-888888888888"
        sender_cid = "sender99-aaaa-bbbb-cccc-dddddddddddd"

        conn = pb.open_db(self.bus_dir)
        pb.upsert_peer(
            conn,
            conversation_id=sender_cid,
            repo_root=str(repo_dir),
            repo_name="other-repo",
            group_key=f"repo:{repo_dir}",
            cwd=str(repo_dir),
            title="Active Repo Peer",
            status="working",
            now=now,
        )
        note_id = pb.record_event(
            conn,
            self.bus_dir,
            group_key=f"repo:{repo_dir}",
            repo_root=str(repo_dir),
            repo_name="other-repo",
            from_cid=sender_cid,
            from_title="Active Repo Peer",
            to_cid=fresh_cid,
            channel="bus_note",
            tag="ASK",
            summary="[ASK] Please check system global config",
            now=now + 2,
            write_log=False,
        )
        later_bcast_id = pb.record_event(
            conn,
            self.bus_dir,
            group_key=f"repo:{repo_dir}",
            repo_root=str(repo_dir),
            repo_name="other-repo",
            from_cid=sender_cid,
            from_title="Active Repo Peer",
            to_cid="",
            channel="bus_broadcast",
            tag="FYI",
            summary="Other repo broadcast after note",
            now=now + 4,
            write_log=False,
        )
        conn.close()
        self.assertIsNotNone(note_id)
        self.assertIsNotNone(later_bcast_id)
        self.assertGreater(later_bcast_id, note_id)

        ctx_start = pe.HookContext(
            harness="antigravity",
            session_id=fresh_cid,
            project_id="outside-of-project",
            cwd=str(non_repo_dir),
            user_prompt="Check global config",
        )
        res_start = pe.on_session_start(ctx_start, bus_dir=self.bus_dir, now=now + 10, query_ls=False)
        self.assertEqual(res_start.get("scope"), "direct")
        self.assertIn("Please check system global config", res_start["system_text"])
        self.assertIn("[TO YOU]", res_start["system_text"])
        self.assertNotIn("Other repo broadcast after note", res_start["system_text"])
        self.assertNotIn("Active peers:", res_start["system_text"])
        self.assertIn("Peer Collab (direct)", res_start["user_markdown"])

        conn = pb.open_db(self.bus_dir)
        row = conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (fresh_cid,)).fetchone()
        conn.close()
        # Cursor advances strictly to max(id) WHERE to_cid = fresh_cid (not unrelated later_bcast_id)
        self.assertEqual(row["group_key"], "")
        self.assertEqual(row["last_seen_event_id"], note_id)

        # Follow-up turn sync does not re-inject
        ctx_turn = pe.HookContext(
            harness="antigravity",
            session_id=fresh_cid,
            project_id="outside-of-project",
            cwd=str(non_repo_dir),
            invocation_num=1,
        )
        self.assertEqual(pe.on_turn_sync(ctx_turn, bus_dir=self.bus_dir, now=now + 15, query_ls=False), {})


if __name__ == "__main__":
    unittest.main()
