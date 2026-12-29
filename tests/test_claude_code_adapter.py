"""Tests for Claude Code adapter & cross-harness Antigravity <-> Claude Code interoperability."""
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
from peer_collab.adapters import antigravity as agy  # noqa: E402
from peer_collab.adapters import claude_code as cc  # noqa: E402


def _init_git_repo(repo_dir: Path, filename: str = "src/server.ts", content: str = "export const v = 1;\n") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    fpath = repo_dir / filename
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, stdout=subprocess.DEVNULL)
    return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=repo_dir).decode().strip()


class ClaudeCodeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bus_dir = self.root / "peer-bus"
        self.repo = self.root / "api-worker"
        self.web = self.root / "web-site"
        pb.save_groups_file(self.bus_dir, {"demo-app": ["api-worker", "web-site"]})
        _init_git_repo(self.repo, "src/server.ts")
        _init_git_repo(self.web, "src/index.tsx")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_claude_code_lifecycle_and_env_file_export(self) -> None:
        t0 = 1_710_000_000.0
        env_file = self.root / "claude.env"
        prev_env = os.environ.get("CLAUDE_ENV_FILE")
        os.environ["CLAUDE_ENV_FILE"] = str(env_file)
        try:
            # 1. Session A starts (solo -> {}, exports PEER_COLLAB_SESSION_ID to CLAUDE_ENV_FILE)
            res_a = cc.handle_session_start(
                {
                    "session_id": "cc-aaaa-1111",
                    "cwd": str(self.repo),
                    "hook_event_name": "SessionStart",
                    "source": "startup",
                },
                bus_dir=self.bus_dir,
                now=t0,
            )
            self.assertEqual(res_a, {})
            self.assertIn("PEER_COLLAB_SESSION_ID=cc-aaaa-1111", env_file.read_text(encoding="utf-8"))

            # 2. Session A sets intent via UserPromptSubmit
            res_prompt_a = cc.handle_user_prompt_submit(
                {
                    "session_id": "cc-aaaa-1111",
                    "cwd": str(self.repo),
                    "prompt": "Refactor auth middleware",
                },
                bus_dir=self.bus_dir,
                now=t0 + 2,
            )
            self.assertEqual(res_prompt_a, {})

            # 3. Session B starts in sibling repo web-site -> gets hookSpecificOutput.additionalContext
            res_b = cc.handle_session_start(
                {
                    "session_id": "cc-bbbb-2222",
                    "cwd": str(self.web),
                    "hook_event_name": "SessionStart",
                    "source": "startup",
                },
                bus_dir=self.bus_dir,
                now=t0 + 5,
            )
            hso = res_b["hookSpecificOutput"]
            self.assertEqual(hso["hookEventName"], "SessionStart")
            self.assertIn("cc-aaaa-1111", hso["additionalContext"])
            self.assertIn("Refactor auth middleware", hso["additionalContext"])
        finally:
            if prev_env is None:
                os.environ.pop("CLAUDE_ENV_FILE", None)
            else:
                os.environ["CLAUDE_ENV_FILE"] = prev_env

    def test_cross_harness_pre_edit_guard_and_note_unlock(self) -> None:
        """Antigravity editing src/server.ts blocks Claude Code PreToolUse until unlocked via peer-collab note --unlock."""
        t0 = 1_710_010_000.0
        target = str(self.repo / "src" / "server.ts")

        # Antigravity session touches src/server.ts
        agy.handle_post_tool_use(
            {
                "conversationId": "agy-1111-1111-1111",
                "workspacePaths": [str(self.repo)],
                "cwd": str(self.repo),
                "lastUserInput": "Update rate limiter",
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            },
            bus_dir=self.bus_dir,
            now=t0,
        )

        # Claude Code session attempts Edit on the same file -> denied via hookSpecificOutput
        deny = cc.handle_pre_tool_use(
            {
                "session_id": "cc-2222-2222-2222",
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": target, "old_string": "1", "new_string": "2"},
            },
            bus_dir=self.bus_dir,
            now=t0 + 15,
        )
        hso = deny["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("agy-1111-1111-1111", hso["permissionDecisionReason"])
        # Must recommend CLI unlock, NOT Antigravity-only send_message
        self.assertIn("peer-collab note --to agy-1111 --unlock", hso["permissionDecisionReason"])
        self.assertNotIn("send_message(", hso["permissionDecisionReason"])

        # Unlock via CLI `peer-collab note --to agy-1111 --unlock`
        env = dict(os.environ, PEER_BUS_DIR=str(self.bus_dir), PEER_COLLAB_SESSION_ID="cc-2222-2222-2222")
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "bin" / "peer-collab"),
                "note",
                "--to",
                "agy-1111",
                "--unlock",
                "[NEGOTIATE] Only adding export at end of src/server.ts",
            ],
            cwd=str(self.repo),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )

        # Claude Code retries Edit -> allowed!
        allow = cc.handle_pre_tool_use(
            {
                "session_id": "cc-2222-2222-2222",
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": target},
            },
            bus_dir=self.bus_dir,
            now=t0 + 25,
        )
        self.assertEqual(allow["hookSpecificOutput"]["permissionDecision"], "allow")

    def test_claude_code_cli_hook_dispatch_and_fail_open(self) -> None:
        env = dict(os.environ, PEER_BUS_DIR=str(self.bus_dir))
        # Auto-detect hook_event_name from stdin without --event flag
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "hook", "--harness", "claude-code"],
            input=json.dumps({"hook_event_name": "PreToolUse", "session_id": "cc-3333", "cwd": str(self.repo), "tool_name": "Edit", "tool_input": {"file_path": str(self.repo / "src" / "server.ts")}}),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")

        # Malformed stdin fails open
        bad = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "peer-collab"), "hook", "--harness", "claude-code", "--event", "PreToolUse"],
            input="{not-json",
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(bad.stdout.strip())["hookSpecificOutput"]["permissionDecision"], "allow")

        # Non-commit Bash tool call short-circuits before creating bus.sqlite
        fresh_bus = self.root / "cc-fresh-bus"
        res_bash = cc.handle_post_tool_use(
            {
                "session_id": "cc-3333",
                "cwd": str(self.repo),
                "tool_name": "Bash",
                "tool_input": {"command": "npm test"},
            },
            bus_dir=fresh_bus,
        )
        self.assertEqual(res_bash, {})
        self.assertFalse((fresh_bus / "bus.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
