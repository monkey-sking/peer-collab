"""Comprehensive tests for Antigravity adapter, plugin shims, and AGENTS.md budget."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
PLUGIN_ROOT = REPO_ROOT / "plugins" / "antigravity"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from peer_collab import bus as pb  # noqa: E402
from peer_collab.adapters import antigravity as agy  # noqa: E402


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


class AntigravityAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_dir = self.root / "peer-bus"
        self.app_data = self.root / "antigravity-app-data"
        self.prev_app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        self.prev_lang = os.environ.get("PEER_COLLAB_LANG")
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(self.app_data)
        os.environ.pop("PEER_COLLAB_LANG", None)

        pb.save_groups_file(self.bus_dir, {"demo-app": ["ios-app", "api-worker", "web-site"]})
        self.ios_app = self.root / "ios-app"
        self.api_worker = self.root / "api-worker"
        self.head1 = _init_git_repo(self.ios_app, "App/Foo.swift", "struct Foo {}\n")
        self.head_api = _init_git_repo(self.api_worker, "src/index.ts", "export const ok = true;\n")

    def tearDown(self) -> None:
        if self.prev_app_data is None:
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
        else:
            os.environ["ANTIGRAVITY_APP_DATA_DIR"] = self.prev_app_data
        if self.prev_lang is None:
            os.environ.pop("PEER_COLLAB_LANG", None)
        else:
            os.environ["PEER_COLLAB_LANG"] = self.prev_lang
        self.tmp.cleanup()

    def test_project_group_cross_repo_sync(self) -> None:
        t0 = 1_700_000_000.0
        res_a_start = agy.handle_session_start(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "lastUserInput": "Implement V2 telemetry in iOS",
            },
            bus_dir=self.bus_dir,
            now=t0,
            query_ls=False,
        )
        self.assertEqual(res_a_start, {})

        res_b_start = agy.handle_session_start(
            {
                "conversationId": "bbbbbbbb-2222-2222-2222-222222222222",
                "workspacePaths": [str(self.api_worker)],
                "cwd": str(self.api_worker),
                "lastUserInput": "Deploy telemetry backend worker",
            },
            bus_dir=self.bus_dir,
            now=t0 + 5,
            query_ls=False,
        )
        self.assertIn("injectSteps", res_b_start)
        sm = res_b_start["injectSteps"][0]["systemMessage"]
        self.assertIn("aaaaaaaa-1111-1111-1111-111111111111", sm["systemMessage"])
        self.assertIn("Peer Collab (demo-app)", sm["metadata"]["user_markdown"])
        self.assertIn("connected", sm["metadata"]["user_markdown"])

        agy.handle_post_tool_use(
            {
                "conversationId": "bbbbbbbb-2222-2222-2222-222222222222",
                "workspacePaths": [str(self.api_worker)],
                "cwd": str(self.api_worker),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "npx wrangler deploy"}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 10,
        )

        res_a_sync = agy.handle_pre_invocation(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 15,
            query_ls=False,
        )
        self.assertIn("injectSteps", res_a_sync)
        sys_txt = res_a_sync["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("wrangler deploy", sys_txt)
        self.assertIn("[FYI|5s]", sys_txt)

        res_a_again = agy.handle_pre_invocation(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 2,
            },
            bus_dir=self.bus_dir,
            now=t0 + 16,
            query_ls=False,
        )
        self.assertEqual(res_a_again, {})

    def test_lazy_peer_join_only_on_first_project_write(self) -> None:
        t0 = 1_700_010_000.0
        cid_a = "aaaaaaaa-1111-1111-1111-111111111111"
        cid_b = "bbbbbbbb-2222-2222-2222-222222222222"
        target = str(self.ios_app / "App" / "Foo.swift")

        agy.handle_session_start(
            {
                "conversationId": cid_a,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "lastUserInput": "Work on iOS feature",
            },
            bus_dir=self.bus_dir,
            now=t0,
            query_ls=False,
        )
        agy.handle_session_start(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "lastUserInput": "Explain telemetry architecture",
            },
            bus_dir=self.bus_dir,
            now=t0 + 5,
            query_ls=False,
        )
        agy.handle_pre_invocation(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 8,
            query_ls=False,
        )

        conn = pb.open_db(self.bus_dir)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE channel = 'peer_join'").fetchone()[0], 0)

        agy.handle_post_tool_use(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 12,
        )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE channel = 'peer_join'").fetchone()[0], 1)

        agy.handle_post_tool_use(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "write_file", "args": {"TargetFile": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 20,
        )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE channel = 'peer_join'").fetchone()[0], 1)
        conn.close()

    def test_negotiate_before_edit_and_send_message_auto_unlock_and_zh_i18n(self) -> None:
        t0 = 1_700_001_000.0
        target = str(self.ios_app / "App" / "Foo.swift")
        t_a = self.root / "transcript_a.jsonl"
        t_a.write_text("", encoding="utf-8")

        agy.handle_post_tool_use(
            {
                "conversationId": "bbbbbbbb-2222-2222-2222-222222222222",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "lastUserInput": "Refactor Foo model",
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0,
        )

        deny_en = agy.handle_pre_tool_use(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "transcriptPath": str(t_a),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 20,
            query_ls=False,
        )
        self.assertEqual(deny_en["decision"], "deny")
        self.assertIn("[Peer Collab Pre-Edit Guard]", deny_en["reason"])
        self.assertIn("send_message", deny_en["reason"])

        # Verify optional PEER_COLLAB_LANG=zh switch
        os.environ["PEER_COLLAB_LANG"] = "zh"
        deny_zh = agy.handle_pre_tool_use(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "transcriptPath": str(t_a),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 21,
            query_ls=False,
        )
        self.assertIn("写前协商拦截", deny_zh["reason"])
        os.environ.pop("PEER_COLLAB_LANG", None)

        sm_entry = {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {
                    "name": "send_message",
                    "args": {
                        "Recipient": "bbbbbbbb-2222-2222-2222-222222222222",
                        "Message": "[NEGOTIATE] I only need to append telemetry helper at bottom of Foo.swift.",
                    },
                }
            ],
        }
        t_a.write_text(json.dumps(sm_entry) + "\n", encoding="utf-8")

        allow_res = agy.handle_pre_tool_use(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "transcriptPath": str(t_a),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 25,
            query_ls=False,
        )
        self.assertEqual(allow_res["decision"], "allow")

        log_files = list((self.bus_dir / "logs").glob("*.md"))
        self.assertEqual(len(log_files), 1)
        log_text = log_files[0].read_text(encoding="utf-8")
        self.assertIn("# Peer Collab Feed", log_text)
        self.assertIn("[NEGOTIATE]", log_text)

    def test_idle_peer_and_different_worktree_do_not_block(self) -> None:
        t0 = 1_700_002_000.0
        target = str(self.ios_app / "App" / "Foo.swift")

        agy.handle_post_tool_use(
            {
                "conversationId": "bbbbbbbb-2222-2222-2222-222222222222",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0,
        )
        agy.handle_stop(
            {
                "conversationId": "bbbbbbbb-2222-2222-2222-222222222222",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
            },
            bus_dir=self.bus_dir,
            now=t0 + 5,
        )

        res = agy.handle_pre_tool_use(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 10,
            query_ls=False,
        )
        self.assertEqual(res["decision"], "allow")

        wt_dir = self.root / "ios-app-wt"
        subprocess.run(
            ["git", "worktree", "add", "-b", "feat-wt", str(wt_dir)],
            cwd=self.ios_app,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        agy.handle_post_tool_use(
            {
                "conversationId": "cccccccc-3333-3333-3333-333333333333",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 15,
        )
        res_wt = agy.handle_pre_tool_use(
            {
                "conversationId": "dddddddd-4444-4444-4444-444444444444",
                "workspacePaths": [str(wt_dir)],
                "cwd": str(wt_dir),
                "toolCall": {"name": "edit_file", "args": {"Path": str(wt_dir / "App" / "Foo.swift")}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 20,
            query_ls=False,
        )
        self.assertEqual(res_wt["decision"], "allow")

    def test_head_drift_deduplication_and_self_commit_fix(self) -> None:
        t0 = 1_700_003_000.0
        cid_a = "aaaaaaaa-1111-1111-1111-111111111111"
        cid_b = "bbbbbbbb-2222-2222-2222-222222222222"
        target = self.ios_app / "App" / "Foo.swift"

        for cid, title in ((cid_a, "Sibling A"), (cid_b, "Committer B")):
            agy.handle_session_start(
                {
                    "conversationId": cid,
                    "workspacePaths": [str(self.ios_app)],
                    "cwd": str(self.ios_app),
                    "lastUserInput": title,
                },
                bus_dir=self.bus_dir,
                now=t0,
                query_ls=False,
            )

        target.write_text("struct Foo { let v = 2 }\n", encoding="utf-8")
        subprocess.run(["git", "add", "App/Foo.swift"], cwd=self.ios_app, check=True)
        subprocess.run(["git", "commit", "-m", "feat: add v=2"], cwd=self.ios_app, check=True, stdout=subprocess.DEVNULL)

        agy.handle_post_tool_use(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'feat: add v=2'"}},
            },
            bus_dir=self.bus_dir,
            now=t0 + 10,
        )

        res_b = agy.handle_pre_invocation(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 12,
            query_ls=False,
        )
        self.assertEqual(res_b, {})

        res_a = agy.handle_pre_invocation(
            {
                "conversationId": cid_a,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 15,
            query_ls=False,
        )
        msg_a = res_a["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("feat: add v=2", msg_a)
        self.assertIn("[COMMIT|5s]", msg_a)
        self.assertNotIn("HEAD_DRIFT", msg_a)

        target.write_text("struct Foo { let v = 3 }\n", encoding="utf-8")
        subprocess.run(["git", "add", "App/Foo.swift"], cwd=self.ios_app, check=True)
        subprocess.run(["git", "commit", "-m", "chore: external commit"], cwd=self.ios_app, check=True, stdout=subprocess.DEVNULL)

        res_ext = agy.handle_pre_invocation(
            {
                "conversationId": cid_a,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 2,
            },
            bus_dir=self.bus_dir,
            now=t0 + 30,
            query_ls=False,
        )
        msg_ext = res_ext["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[HEAD_DRIFT]", msg_ext)
        self.assertIn("Repo `ios-app` HEAD", msg_ext)

    def test_tiered_freshness_coalescing_liveness_and_pbtxt_unescape(self) -> None:
        t0 = 1_700_100_000.0
        cid_me = "aaaaaaaa-1111-1111-1111-111111111111"
        cid_peer = "bbbbbbbb-2222-2222-2222-222222222222"
        gkey = "group:demo-app"

        conn = pb.open_db(self.bus_dir)
        pb.upsert_peer(
            conn,
            conversation_id=cid_me,
            repo_root=str(self.ios_app),
            repo_name="ios-app",
            group_key=gkey,
            cwd=str(self.ios_app),
            git_branch="main",
            base_head=pb.resolve_git_context(str(self.ios_app))["head"],
            title="Receiver session",
            status="working",
            now=t0 - 100,
        )
        pb.record_event(
            conn,
            self.bus_dir,
            group_key=gkey,
            repo_root=str(self.api_worker),
            repo_name="api-worker",
            from_cid=cid_peer,
            channel="bus_broadcast",
            tag="FYI",
            summary="Ancient 3h broadcast should expire",
            now=t0 - 3 * 3600,
        )
        pb.record_event(
            conn,
            self.bus_dir,
            group_key=gkey,
            repo_root=str(self.api_worker),
            repo_name="api-worker",
            from_cid=cid_peer,
            to_cid=cid_me,
            channel="bus_note",
            tag="HANDOFF",
            summary="6h-old directed note for you",
            now=t0 - 6 * 3600,
        )
        for i in range(1, 5):
            pb.record_event(
                conn,
                self.bus_dir,
                group_key=gkey,
                repo_root=str(self.api_worker),
                repo_name="api-worker",
                from_cid=cid_peer,
                channel="auto_commit",
                tag="COMMIT",
                summary=f"Committed `c00000{i}` (main): commit #{i}",
                dedup_key=f"commit:api:{i}",
                now=t0 - 300 + i * 20,
            )
        conn.close()

        res = agy.handle_pre_invocation(
            {
                "conversationId": cid_me,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0,
            query_ls=False,
        )
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn("Ancient 3h broadcast", msg)
        self.assertIn("6h-old directed note for you", msg)
        self.assertIn("commit #4 (+2 earlier)", msg)

        # Verify pbtxt octal UTF-8 decode + archived ghost downgrade
        self.assertEqual(pb._unescape_pbtxt_string(r"\345\212\250\346\200\201"), "动态")
        db_ghost_cid = "55555555-ffff-ffff-ffff-555555555555"
        sum_db = self.app_data / "conversation_summaries.db"
        self.app_data.mkdir(parents=True, exist_ok=True)
        sconn = sqlite3.connect(str(sum_db))
        sconn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, project_id TEXT, status TEXT)")
        sconn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)", (db_ghost_cid, "Done", "p1", "RUN_STATE_IDLE"))
        sconn.commit()
        sconn.close()

        conn = pb.open_db(self.bus_dir)
        pb.upsert_peer(conn, conversation_id=db_ghost_cid, repo_root=str(self.ios_app), repo_name="ios-app", group_key=gkey, title="Done", status="working", now=t0)
        injectable = pb.get_injectable_peers(conn, group_key=gkey, exclude_cid="none", now=t0 + 10)
        conn.close()
        self.assertNotIn(db_ghost_cid, [p["conversation_id"] for p in injectable])

    def test_send_message_dedup_and_subagent_filtering(self) -> None:
        t0 = 1_700_200_000.0
        cid_a = "aaaaaaaa-1111-1111-1111-111111111111"
        cid_b = "bbbbbbbb-2222-2222-2222-222222222222"
        subagent_cid = "subagent-9999-9999-9999-999999999999"

        t_a = self.root / "t_a.jsonl"
        t_b = self.root / "t_b.jsonl"
        t_a.write_text("", encoding="utf-8")
        t_b.write_text("", encoding="utf-8")

        for cid, tpath in ((cid_a, t_a), (cid_b, t_b)):
            agy.handle_session_start(
                {
                    "conversationId": cid,
                    "workspacePaths": [str(self.ios_app)],
                    "cwd": str(self.ios_app),
                    "transcriptPath": str(tpath),
                    "lastUserInput": f"Work by {cid[:4]}",
                },
                bus_dir=self.bus_dir,
                now=t0,
                query_ls=False,
            )

        body = "[ASK] Can I edit App/Foo.swift lines 40-80?"
        entries_a = [
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "send_message", "args": {"Recipient": cid_b, "Message": body}},
                    {
                        "name": "send_message",
                        "args": {
                            "Recipient": subagent_cid,
                            "Message": "Generate a 1024x1024 PNG icon of a minimalist notebook",
                        },
                    },
                ],
            }
        ]
        t_a.write_text("\n".join(json.dumps(x) for x in entries_a) + "\n", encoding="utf-8")

        entries_b = [
            {
                "step_index": 4,
                "type": "SYSTEM_MESSAGE",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-26T07:00:00Z sender={cid_a} priority=MESSAGE_PRIORITY_HIGH content={body}\n</SYSTEM_MESSAGE>",
            },
            {
                "step_index": 5,
                "type": "SYSTEM_MESSAGE",
                "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-26T07:00:05Z sender={subagent_cid} priority=MESSAGE_PRIORITY_NORMAL content=Image saved to /tmp/icon.png\n</SYSTEM_MESSAGE>",
            },
        ]
        t_b.write_text("\n".join(json.dumps(x) for x in entries_b) + "\n", encoding="utf-8")

        agy.handle_pre_invocation(
            {
                "conversationId": cid_a,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "transcriptPath": str(t_a),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 10,
            query_ls=False,
        )
        agy.handle_pre_invocation(
            {
                "conversationId": cid_b,
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "transcriptPath": str(t_b),
                "invocationNum": 1,
            },
            bus_dir=self.bus_dir,
            now=t0 + 14,
            query_ls=False,
        )

        conn = pb.open_db(self.bus_dir)
        rows = conn.execute("SELECT * FROM events WHERE channel = 'send_message'").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["from_cid"], cid_a)
        self.assertEqual(rows[0]["to_cid"], cid_b)
        self.assertEqual(rows[0]["tag"], "ASK")
        self.assertTrue(rows[0]["dedup_key"].startswith("sm2:"))

    def test_send_message_dedup_fast_path_shims_and_agents_budget(self) -> None:
        fresh_bus = self.root / "never-touched-bus"
        res = agy.handle_post_tool_use(
            {
                "conversationId": "aaaaaaaa-1111-1111-1111-111111111111",
                "workspacePaths": [str(self.ios_app)],
                "cwd": str(self.ios_app),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la && pytest -q"}},
            },
            bus_dir=fresh_bus,
        )
        self.assertEqual(res, {})
        self.assertFalse((fresh_bus / "bus.sqlite").exists())

        # Verify plugin shim fails open on bad stdin
        env = dict(os.environ, PEER_BUS_DIR=str(self.bus_dir))
        for ev_name, expected in (("PreToolUse", {"decision": "allow"}), ("PreInvocation", {})):
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "scripts" / "peer_hook.py"), "--event", ev_name],
                input="{broken-json",
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout.strip()), expected)

        # Verify AGENTS.md byte budget & required tags
        agents_bytes = (PLUGIN_ROOT / "rules" / "AGENTS.md").read_bytes()
        self.assertLessEqual(len(agents_bytes), 900)
        agents_txt = agents_bytes.decode("utf-8")
        for token in (
            "peer-collab",
            "send_message",
            "[FYI|NO_REPLY]",
            "[DONE|NO_REPLY]",
            "[ACK|NO_REPLY]",
            "[NEGOTIATE]",
            "[ASK]",
            "[HANDOFF]",
            "--unlock",
        ):
            self.assertIn(token, agents_txt)


if __name__ == "__main__":
    unittest.main()
