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


if __name__ == "__main__":
    unittest.main()
