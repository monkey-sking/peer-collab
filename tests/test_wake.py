"""Offline ThreadingHTTPServer unit & CLI tests for 4-tier `peer-collab wake`."""
from __future__ import annotations

import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from peer_collab import bus as pb  # noqa: E402
from peer_collab import cli as pc_cli  # noqa: E402
from peer_collab import wake  # noqa: E402
from peer_collab.adapters import antigravity as agy  # noqa: E402


def _init_git_repo(repo_dir: Path, filename: str = "app.py", content: str = "x = 1\n") -> str:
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
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
    return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=repo_dir).decode().strip()


class _MockConversationState:
    def __init__(self, brain_dir: Path) -> None:
        self.brain_dir = brain_dir
        self.lock = threading.Lock()
        self.conversations: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.relay_counter = 0
        self.create_default_pinned = True
        self.delivery_mode = "transcript_ok"  # "transcript_ok" | "timeout" | "tool_error"
        self.delete_status_code = 200
        self.wrap_response = True

    def dispatch_rpc(
        self,
        path: str,
        headers: dict[str, str],
        body_raw: str,
    ) -> tuple[int, dict[str, Any]]:
        prefix = "/product.v1.ConversationService/"
        if not path.startswith(prefix):
            return 404, {"error": "unknown service"}
        method = path[len(prefix) :]
        req_json = json.loads(body_raw) if body_raw else {}
        norm_headers = {k.lower(): v for k, v in headers.items()}
        headers_snapshot = {
            "content-type": norm_headers.get("content-type", ""),
            "connect-protocol-version": norm_headers.get("connect-protocol-version", ""),
            "csrf": norm_headers.get("x-antigravity-csrf-token", ""),
        }

        with self.lock:
            self.calls.append({"method": method, "body": req_json, "headers": headers_snapshot})

            if method == "GetConversation":
                cid = str(req_json.get("conversationId") or "")
                conv = self.conversations.get(cid)
                if conv is None:
                    return 404, {"error": f"conversation {cid} not found"}
                return 200, ({"conversation": conv} if self.wrap_response else conv)

            if method == "CreateConversation":
                self.relay_counter += 1
                relay_cid = f"relay{self.relay_counter:04d}-9999-8888-7777-666655554444"
                prompt_items = req_json.get("prompt") or []
                prompt_txt = prompt_items[0].get("text", "") if prompt_items else ""
                conv = {
                    "id": relay_cid,
                    "metadata": {
                        "projectId": req_json.get("projectId", ""),
                        "environmentId": req_json.get("environmentId", ""),
                    },
                    "annotations": {
                        "title": req_json.get("title", ""),
                        "archived": False,
                        "pinned": self.create_default_pinned,
                    },
                    "state": {
                        "summary": "",
                        "runState": "RUN_STATE_RUNNING",
                    },
                }
                self.conversations[relay_cid] = conv
                mode = self.delivery_mode

                tpath = (
                    self.brain_dir
                    / relay_cid
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_text(
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": prompt_txt}) + "\n",
                    encoding="utf-8",
                )

                if mode in ("transcript_ok", "tool_error"):
                    def _simulate_relay_run() -> None:
                        time.sleep(0.05)
                        lines = [
                            json.dumps(
                                {
                                    "step_index": 1,
                                    "type": "PLANNER_RESPONSE",
                                    "tool_calls": [
                                        {
                                            "name": "send_message",
                                            "args": {
                                                "Recipient": "target",
                                                "Message": prompt_txt,
                                            },
                                        }
                                    ],
                                }
                            )
                        ]
                        if mode == "transcript_ok":
                            lines.append(
                                json.dumps(
                                    {
                                        "step_index": 2,
                                        "type": "TOOL_RESPONSE",
                                        "result": "Message sent",
                                    }
                                )
                            )
                            lines.append(
                                json.dumps(
                                    {
                                        "step_index": 3,
                                        "type": "PLANNER_RESPONSE",
                                        "content": "RELAY_DONE",
                                    }
                                )
                            )
                        else:
                            lines.append(
                                json.dumps(
                                    {
                                        "step_index": 2,
                                        "type": "TOOL_RESPONSE",
                                        "error": "cross-project messaging is not allowed",
                                    }
                                )
                            )
                        with tpath.open("a", encoding="utf-8") as fh:
                            fh.write("\n".join(lines) + "\n")

                    threading.Thread(target=_simulate_relay_run, daemon=True).start()

                return 200, ({"conversation": conv} if self.wrap_response else conv)

            if method == "UpdateConversation":
                cid = str(req_json.get("conversationId") or "")
                conv = self.conversations.setdefault(
                    cid,
                    {"id": cid, "metadata": {}, "annotations": {}, "state": {}},
                )
                ann_patch = req_json.get("annotations") or {}
                conv.setdefault("annotations", {}).update(ann_patch)
                return 200, ({"conversation": conv} if self.wrap_response else conv)

            if method == "DeleteConversation":
                if self.delete_status_code != 200:
                    return self.delete_status_code, {"error": "simulated delete failure"}
                cid = str(req_json.get("conversationId") or "")
                self.conversations.pop(cid, None)
                return 200, {}

            return 404, {"error": f"unknown method {method}"}


def _make_handler(state: _MockConversationState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body_raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
            hdrs = {k: v for k, v in self.headers.items()}
            code, payload = state.dispatch_rpc(self.path, hdrs, body_raw)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return Handler


class _InProcessHTTPResponse:
    def __init__(self, raw: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(raw)
        self.status = status

    def read(self, amt: Optional[int] = None) -> bytes:
        return self._buf.read() if amt is None else self._buf.read(amt)

    def __enter__(self) -> "_InProcessHTTPResponse":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._buf.close()


class WakeRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_dir = self.root / "peer-bus"
        self.app_data = self.root / "antigravity-app-data"
        self.brain_dir = self.app_data / "brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)

        self.saved_env = {
            k: os.environ.get(k)
            for k in (
                "PEER_BUS_DIR",
                "ANTIGRAVITY_APP_DATA_DIR",
                "PEER_COLLAB_BRAIN_DIR",
                "ANTIGRAVITY_LS_ADDRESS",
                "ANTIGRAVITY_CSRF_TOKEN",
                "ANTIGRAVITY_PROJECT_ID",
                "ANTIGRAVITY_CONVERSATION_ID",
                "PEER_COLLAB_DISABLE_OSASCRIPT",
            )
        }
        os.environ["PEER_BUS_DIR"] = str(self.bus_dir)
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(self.app_data)
        os.environ["PEER_COLLAB_BRAIN_DIR"] = str(self.brain_dir)
        os.environ["PEER_COLLAB_DISABLE_OSASCRIPT"] = "1"

        pb.save_groups_file(self.bus_dir, {"onejot": ["api-cloud", "ios-client"]})
        self.repo_a = self.root / "api-cloud"
        self.repo_b = self.root / "ios-client"
        _init_git_repo(self.repo_a, "worker.py", "v = 1\n")
        _init_git_repo(self.repo_b, "App.swift", "let v = 1\n")

        self.origin_cid = "00fcff8d-1111-1111-1111-111111111111"
        self.target_cid = "bbbb2222-2222-2222-2222-222222222222"

        self.base_now = time.time()
        conn = pb.open_db(self.bus_dir)
        pb.upsert_peer(
            conn,
            conversation_id=self.origin_cid,
            project_id="proj-alpha",
            repo_root=str(self.repo_a.resolve()),
            repo_name="api-cloud",
            group_key="group:onejot",
            cwd=str(self.repo_a.resolve()),
            git_branch="main",
            title="API Refactor Hub",
            intent="Update schema v2",
            status="working",
            now=self.base_now,
        )
        pb.upsert_peer(
            conn,
            conversation_id=self.target_cid,
            project_id="proj-beta",
            repo_root=str(self.repo_b.resolve()),
            repo_name="ios-client",
            group_key="group:onejot",
            cwd=str(self.repo_b.resolve()),
            git_branch="main",
            title="iOS Client Hub",
            intent="Sync Swift models",
            status="idle",
            now=self.base_now,
        )
        conn.close()

        self.mock_state = _MockConversationState(self.brain_dir)
        self.mock_state.conversations[self.target_cid] = {
            "id": self.target_cid,
            "metadata": {
                "projectId": "proj-beta",
                "environmentId": "env-local-mac",
            },
            "annotations": {
                "title": "iOS Client Hub",
                "archived": False,
                "pinned": False,
            },
            "state": {
                "summary": "Sync Swift models",
                "runState": "RUN_STATE_IDLE",
            },
        }

        self.server: Optional[http.server.ThreadingHTTPServer] = None
        self._orig_urlopen = urllib.request.urlopen
        self._in_process_http = False
        try:
            self.server = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), _make_handler(self.mock_state)
            )
            self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.server_thread.start()
            host, port = self.server.server_address
            self.ls_addr = f"{host}:{port}"
        except PermissionError:
            # Seatbelt offline sandboxes with `(deny network*)` forbid loopback TCP socket.bind;
            # route urllib.request.urlopen through the exact same RPC state machine in-process.
            self._in_process_http = True
            self.ls_addr = "127.0.0.1:59999"
            state_ref = self.mock_state
            orig_urlopen = self._orig_urlopen

            def _sandbox_urlopen(req: Any, timeout: float = 3.0):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                parsed = urllib.parse.urlsplit(url)
                if parsed.netloc == "127.0.0.1:59999":
                    body_bytes = getattr(req, "data", None) or b"{}"
                    hdrs = dict(req.header_items()) if hasattr(req, "header_items") else {}
                    code, payload = state_ref.dispatch_rpc(
                        parsed.path,
                        hdrs,
                        body_bytes.decode("utf-8", errors="ignore"),
                    )
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    if code >= 400:
                        raise urllib.error.HTTPError(
                            url, code, "Mock HTTP Error", hdrs, io.BytesIO(raw)
                        )
                    return _InProcessHTTPResponse(raw, status=code)
                return orig_urlopen(req, timeout=timeout)

            urllib.request.urlopen = _sandbox_urlopen  # type: ignore[assignment]

        self.csrf = "test-csrf-token-123"
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = self.ls_addr
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = self.csrf
        os.environ["ANTIGRAVITY_PROJECT_ID"] = "proj-alpha"
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = self.origin_cid

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self._in_process_http:
            urllib.request.urlopen = self._orig_urlopen  # type: ignore[assignment]
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _methods_called(self) -> list[str]:
        with self.mock_state.lock:
            return [c["method"] for c in self.mock_state.calls]

    def test_1_tier0_same_project_short_circuit(self) -> None:
        self.mock_state.conversations[self.target_cid]["metadata"]["projectId"] = "proj-alpha"
        res = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Run iOS unit tests",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            my_project_id="proj-alpha",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "same_project_direct")
        self.assertEqual(res["action_required"], "call_native_send_message")
        self.assertEqual(res["to_cid"], self.target_cid)
        self.assertNotIn("CreateConversation", self._methods_called())

        conn = pb.open_db(self.bus_dir)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        conn.close()

    def test_2_tier1_running_target_short_circuit_to_bus_note(self) -> None:
        self.mock_state.conversations[self.target_cid]["state"]["runState"] = "RUN_STATE_RUNNING"
        t0 = 1_750_000_100.0
        res = wake.wake_peer(
            to_cid="bbbb2222",
            message="[NEGOTIATE] Updating shared OpenAPI spec",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            unlock=True,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "fastpath_running_note")
        self.assertEqual(res["channel"], "bus_note")
        self.assertNotIn("CreateConversation", self._methods_called())

        conn = pb.open_db(self.bus_dir)
        unread = pb.fetch_unread_events(
            conn,
            conversation_id=self.target_cid,
            group_key="group:onejot",
            since_id=0,
            now=t0 + 2,
        )
        self.assertEqual(len(unread), 1)
        self.assertEqual(unread[0]["channel"], "bus_note")
        self.assertEqual(unread[0]["tag"], "NEGOTIATE")
        self.assertTrue(
            pb.has_active_negotiation(
                conn,
                repo_root=str(self.repo_a),
                rel_path="worker.py",
                from_cid=self.origin_cid,
                to_cid=self.target_cid,
                now=t0 + 2,
            )
        )
        conn.close()

    def test_3_archived_target_blocked_with_candidates_and_env_fallbacks(self) -> None:
        t0 = 1_750_000_200.0
        active_cand = "cccc3333-3333-3333-3333-333333333333"
        conn = pb.open_db(self.bus_dir)
        pb.upsert_peer(
            conn,
            conversation_id=active_cand,
            project_id="proj-beta",
            repo_root=str(self.repo_b),
            repo_name="ios-client",
            group_key="group:onejot",
            cwd=str(self.repo_b),
            git_branch="main",
            title="iOS Client Hub v2 (Active)",
            intent="Continue migration",
            status="idle",
            now=t0 - 10,
        )
        conn.close()

        self.mock_state.conversations[self.target_cid]["annotations"]["archived"] = True
        self.mock_state.conversations[active_cand] = {
            "id": active_cand,
            "metadata": {"projectId": "proj-beta"},
            "annotations": {"title": "iOS Client Hub v2 (Active)", "archived": False},
            "state": {"runState": "RUN_STATE_IDLE"},
        }

        res_arch = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Please pull latest main",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0,
        )
        self.assertFalse(res_arch["ok"])
        self.assertEqual(res_arch["code"], "TARGET_ARCHIVED")
        self.assertNotIn("CreateConversation", self._methods_called())
        cand_ids = [c["conversation_id"] for c in res_arch["candidates"]]
        self.assertIn(active_cand, cand_ids)
        self.assertNotIn(self.target_cid, cand_ids)

        # Fallback when target is outside-of-project
        self.mock_state.conversations[active_cand]["metadata"]["projectId"] = "outside-of-project"
        res_outside = wake.wake_peer(
            to_cid=active_cand,
            message="[FYI] Schema ready",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0 + 1,
        )
        self.assertTrue(res_outside["ok"])
        self.assertEqual(res_outside["mode"], "fallback_outside_project_note")
        self.assertEqual(res_outside["channel"], "bus_note")

        # Fallback when LS env vars are missing
        res_nols = wake.wake_peer(
            to_cid=active_cand,
            message="[FYI] Offline note",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            ls_address="",
            csrf_token="",
            now=t0 + 2,
        )
        self.assertTrue(res_nols["ok"])
        self.assertEqual(res_nols["mode"], "fallback_no_ls_env")
        self.assertEqual(res_nols["channel"], "bus_note")

    def test_4_cross_project_idle_wake_sentinels_delete_and_exact_once(self) -> None:
        t0 = 1_750_000_300.0
        res = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Pull commit a1b2c3d and run XCTest",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            unlock=True,
            poll_interval_sec=0.02,
            timeout_sec=3.0,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "wake_relay")
        self.assertTrue(res["delivered"])
        self.assertEqual(res["channel"], "wake_relay")
        self.assertEqual(res["cleanup"], "deleted")
        relay_cid = res["relay_cid"]
        self.assertTrue(relay_cid.startswith("relay"))

        with self.mock_state.lock:
            calls = list(self.mock_state.calls)
            self.assertNotIn(relay_cid, self.mock_state.conversations)

        methods = [c["method"] for c in calls]
        self.assertIn("CreateConversation", methods)
        self.assertIn("UpdateConversation", methods)
        self.assertIn("DeleteConversation", methods)

        create_call = next(c for c in calls if c["method"] == "CreateConversation")
        self.assertEqual(create_call["headers"]["connect-protocol-version"], "1")
        self.assertEqual(create_call["headers"]["csrf"], self.csrf)
        cbody = create_call["body"]
        self.assertEqual(cbody["projectId"], "proj-beta")
        self.assertEqual(cbody["environmentId"], "env-local-mac")
        self.assertEqual(cbody["model"], "flash")
        self.assertEqual(cbody["tags"], ["wakeup-relay"])
        self.assertNotIn("annotations", cbody)

        prompt_text = cbody["prompt"][0]["text"]
        self.assertTrue(prompt_text.startswith(wake.RELAY_PROMPT_SENTINEL))
        self.assertIn("__AI_MEMORY_THREAD__", prompt_text)
        self.assertIn("__PEER_COLLAB_WAKE_RELAY__", prompt_text)
        self.assertIn(wake.WAKE_ENVELOPE_MARKER, prompt_text)
        self.assertIn(f"from: {pb.short_cid(self.origin_cid)}", prompt_text)
        self.assertIn("(auto-deleted — DO NOT send_message to this relay)", prompt_text)
        raw_env = wake.build_wakeup_envelope(
            "[HANDOFF] Pull commit a1b2c3d and run XCTest",
            origin_cid=self.origin_cid,
        )
        self.assertIn(
            f'reply_via: peer-collab note --to {pb.short_cid(self.origin_cid)} "[ACK|NO_REPLY] ..."',
            raw_env,
        )
        self.assertIn(
            f'reply_via: peer-collab note --to {pb.short_cid(self.origin_cid)} \\"[ACK|NO_REPLY] ...\\"',
            prompt_text,
        )

        unpin_call = next(c for c in calls if c["method"] == "UpdateConversation")
        self.assertEqual(unpin_call["body"]["conversationId"], relay_cid)
        self.assertIs(unpin_call["body"]["annotations"]["pinned"], False)

        del_call = next(c for c in calls if c["method"] == "DeleteConversation")
        self.assertEqual(del_call["body"], {"conversationId": relay_cid})

        # Verify events row uses authentic origin_cid and fetch_unread_events does NOT double-inject
        conn = pb.open_db(self.bus_dir)
        ev_rows = conn.execute("SELECT * FROM events").fetchall()
        self.assertEqual(len(ev_rows), 1)
        self.assertEqual(ev_rows[0]["channel"], "wake_relay")
        self.assertEqual(ev_rows[0]["from_cid"], self.origin_cid)
        self.assertEqual(ev_rows[0]["to_cid"], self.target_cid)
        self.assertEqual(ev_rows[0]["tag"], "HANDOFF")

        unread = pb.fetch_unread_events(
            conn,
            conversation_id=self.target_cid,
            group_key="group:onejot",
            since_id=0,
            now=t0 + 5,
        )
        self.assertEqual(unread, [])

        # Verify incoming SYSTEM_MESSAGE with Wakeup Envelope on target transcript is not re-mirrored with fake relay_cid
        target_tx = self.root / "target_transcript.jsonl"
        env_body = wake.build_wakeup_envelope(
            "[HANDOFF] Pull commit a1b2c3d and run XCTest",
            origin_cid=self.origin_cid,
            relay_cid=relay_cid,
        )
        target_tx.write_text(
            json.dumps(
                {
                    "step_index": 2,
                    "type": "SYSTEM_MESSAGE",
                    "content": (
                        f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-30T10:00:00Z "
                        f"sender={relay_cid} priority=HIGH content={env_body}\n</SYSTEM_MESSAGE>"
                    ),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        peer_row = dict(
            conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (self.target_cid,)).fetchone()
        )
        peer_row["transcript_path"] = str(target_tx)
        mirrored = pb.mirror_transcript_peer_messages(conn, self.bus_dir, peer_row, now=t0 + 6)
        self.assertEqual(mirrored, 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        conn.close()

    def test_5_timeout_finally_delete_500_archive_fallback_and_bus_note(self) -> None:
        t0 = 1_750_000_400.0
        self.mock_state.delivery_mode = "timeout"
        self.mock_state.delete_status_code = 500
        self.mock_state.conversations[self.target_cid]["metadata"]["environmentId"] = ""

        dry = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Dry run check",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            dry_run=True,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0,
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["mode"], "wake_relay")
        self.assertNotIn("CreateConversation", self._methods_called())

        res = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Fallback note when relay times out",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            timeout_sec=0.2,
            poll_interval_sec=0.03,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0 + 1,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["delivered"])
        self.assertEqual(res["mode"], "fallback_relay_timeout_note")
        self.assertEqual(res["channel"], "bus_note")
        self.assertEqual(res["cleanup"], "archived_fallback")
        relay_cid = res["relay_cid"]

        with self.mock_state.lock:
            calls = list(self.mock_state.calls)
            relay_conv = self.mock_state.conversations[relay_cid]

        create_call = next(c for c in calls if c["method"] == "CreateConversation")
        self.assertNotIn("environmentId", create_call["body"])
        self.assertIn("DeleteConversation", [c["method"] for c in calls])
        self.assertTrue(relay_conv["annotations"]["archived"])
        self.assertFalse(relay_conv["annotations"]["pinned"])
        self.assertEqual(relay_conv["annotations"]["title"], "[Auto-Cleaned Relay]")

        # Target MUST receive the downgraded bus_note on next PreInvocation
        conn = pb.open_db(self.bus_dir)
        unread = pb.fetch_unread_events(
            conn,
            conversation_id=self.target_cid,
            group_key="group:onejot",
            since_id=0,
            now=t0 + 5,
        )
        conn.close()
        self.assertEqual(len(unread), 1)
        self.assertEqual(unread[0]["channel"], "bus_note")
        self.assertIn("Fallback note when relay times out", unread[0]["summary"])

    def test_6_cooldown_60s_anti_storm_and_force_relay(self) -> None:
        t0 = 1_750_000_500.0
        first = wake.wake_peer(
            to_cid="bbbb2222",
            message="[ASK] First urgent wake",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            poll_interval_sec=0.02,
            timeout_sec=2.0,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0,
        )
        self.assertEqual(first["mode"], "wake_relay")
        self.assertEqual(self._methods_called().count("CreateConversation"), 1)

        # Within 60s -> downgraded to bus_note without creating a second relay
        second = wake.wake_peer(
            to_cid="bbbb2222",
            message="[ASK] Rapid follow-up within 20s",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            poll_interval_sec=0.02,
            timeout_sec=2.0,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0 + 20,
        )
        self.assertTrue(second["ok"])
        self.assertEqual(second["mode"], "cooldown_downgraded_note")
        self.assertEqual(second["channel"], "bus_note")
        self.assertEqual(self._methods_called().count("CreateConversation"), 1)

        # --force-relay bypasses cooldown
        forced = wake.wake_peer(
            to_cid="bbbb2222",
            message="[HANDOFF] Explicit force relay",
            from_cid=self.origin_cid,
            repo=str(self.repo_a),
            force_relay=True,
            poll_interval_sec=0.02,
            timeout_sec=2.0,
            bus_dir=self.bus_dir,
            brain_dir=self.brain_dir,
            now=t0 + 25,
        )
        self.assertEqual(forced["mode"], "wake_relay")
        self.assertEqual(self._methods_called().count("CreateConversation"), 2)

    def test_7_ephemeral_relay_hooks_short_circuit_zero_peers_and_cli(self) -> None:
        fresh_bus = self.root / "isolated-relay-bus"
        relay_cid = "ephem999-0000-0000-0000-000000000000"
        relay_tx = self.brain_dir / relay_cid / ".system_generated" / "logs" / "transcript.jsonl"
        relay_tx.parent.mkdir(parents=True, exist_ok=True)
        relay_prompt = wake.build_relay_prompt(self.target_cid, "[HANDOFF] test")
        relay_tx.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": relay_prompt}) + "\n",
            encoding="utf-8",
        )

        self.assertEqual(
            agy.handle_session_start(
                {
                    "conversationId": relay_cid,
                    "workspacePaths": [str(self.repo_b)],
                    "cwd": str(self.repo_b),
                    "lastUserInput": relay_prompt,
                    "transcriptPath": str(relay_tx),
                },
                bus_dir=fresh_bus,
                query_ls=False,
            ),
            {},
        )
        self.assertEqual(
            agy.handle_pre_invocation(
                {
                    "conversationId": relay_cid,
                    "workspacePaths": [str(self.repo_b)],
                    "cwd": str(self.repo_b),
                    "invocationNum": 1,
                    "transcriptPath": str(relay_tx),
                },
                bus_dir=fresh_bus,
                query_ls=False,
            ),
            {},
        )
        self.assertEqual(
            agy.handle_pre_tool_use(
                {
                    "conversationId": relay_cid,
                    "workspacePaths": [str(self.repo_b)],
                    "cwd": str(self.repo_b),
                    "transcriptPath": str(relay_tx),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_b / "App.swift")}},
                },
                bus_dir=fresh_bus,
                query_ls=False,
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            agy.handle_post_tool_use(
                {
                    "conversationId": relay_cid,
                    "workspacePaths": [str(self.repo_b)],
                    "cwd": str(self.repo_b),
                    "transcriptPath": str(relay_tx),
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_b / "App.swift")}},
                },
                bus_dir=fresh_bus,
            ),
            {},
        )
        self.assertEqual(
            agy.handle_stop(
                {
                    "conversationId": relay_cid,
                    "workspacePaths": [str(self.repo_b)],
                    "cwd": str(self.repo_b),
                },
                bus_dir=fresh_bus,
            ),
            {},
        )

        conn = pb.open_db(fresh_bus)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM peers").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        conn.close()

        # Verify CLI `roster`, `note --notify`, and `wake --json`
        env = dict(os.environ)
        env_no_ls = dict(env)
        if self._in_process_http:
            env_no_ls.pop("ANTIGRAVITY_LS_ADDRESS", None)

        p_roster = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "roster", "--repo", str(self.repo_a)],
            env=env_no_ls,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("[cross-project: note (0-quota) | wake (if urgent & IDLE)]", p_roster.stdout)

        p_note = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "bin" / "peer-collab"),
                "note",
                "--to",
                "bbbb2222",
                "--notify",
                "[FYI|NO_REPLY] Async banner check",
            ],
            cwd=str(self.repo_a),
            env=env_no_ls,
            capture_output=True,
            text=True,
            check=True,
        )
        note_out = json.loads(p_note.stdout)
        self.assertTrue(note_out["ok"])
        self.assertIn("notified", note_out)

        if not self._in_process_http:
            p_wake = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "bin" / "peer-collab"),
                    "wake",
                    "--to",
                    "bbbb2222",
                    "[HANDOFF] End-to-end CLI wake",
                    "--json",
                ],
                cwd=str(self.repo_a),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            wake_out = json.loads(p_wake.stdout)
        else:
            buf = io.StringIO()
            orig_stdout = sys.stdout
            try:
                sys.stdout = buf
                rc = pc_cli.main(
                    [
                        "wake",
                        "--to",
                        "bbbb2222",
                        "--repo",
                        str(self.repo_a),
                        "[HANDOFF] End-to-end CLI wake",
                        "--json",
                    ]
                )
            finally:
                sys.stdout = orig_stdout
            self.assertEqual(rc, 0)
            wake_out = json.loads(buf.getvalue())

        self.assertTrue(wake_out["ok"])
        self.assertEqual(wake_out["mode"], "wake_relay")
        self.assertEqual(wake_out["cleanup"], "deleted")


if __name__ == "__main__":
    unittest.main()
