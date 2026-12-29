"""Claude Code lifecycle hook adapter (snake_case stdin + hookSpecificOutput stdout).

Supported Claude Code events:
  - SessionStart     : Register session, export PEER_COLLAB_SESSION_ID via CLAUDE_ENV_FILE, inject active roster.
  - UserPromptSubmit : Incremental unread peer sync + HEAD drift via hookSpecificOutput.additionalContext.
  - PreToolUse       : Pre-edit conflict guard on Edit|Write|MultiEdit|NotebookEdit via permissionDecision=deny.
  - PostToolUse      : Track file touches, lazy peer_join, auto-broadcast git commit/push/deploy on Bash.
  - Stop             : Downgrade session to idle + throttled DB prune.

Interoperates directly with Antigravity sessions sharing the same bus.sqlite.
Strictly fails open on malformed input or unexpected errors.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
from typing import Any, Optional

from .. import events as ev

_EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})
_SHELL_TOOLS = frozenset({"bash"})


def _extract_claude_file_path(payload: dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "notebook_path", "path"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _response_has_error(payload: dict[str, Any]) -> bool:
    if payload.get("error"):
        return True
    resp = payload.get("tool_response")
    if isinstance(resp, dict) and resp.get("is_error"):
        return True
    return False


def _persist_session_env(session_id: str) -> None:
    """Export PEER_COLLAB_SESSION_ID into CLAUDE_ENV_FILE so Bash tool calls know their session ID."""
    env_file_raw = os.environ.get("CLAUDE_ENV_FILE", "").strip()
    if not env_file_raw or not session_id:
        return
    try:
        env_path = Path(env_file_raw)
        line = f"export PEER_COLLAB_SESSION_ID={shlex.quote(session_id)}\n"
        if env_path.is_file():
            existing = env_path.read_text(encoding="utf-8", errors="ignore")
            if line.strip() in existing:
                return
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with env_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _build_ctx(payload: dict[str, Any]) -> ev.HookContext:
    tool_name = (payload.get("tool_name") or "").strip().lower()
    tool_input = payload.get("tool_input") or {}
    tool_kind = ""
    target_file = ""
    command = ""

    if tool_name in _EDIT_TOOLS:
        tool_kind = "write" if tool_name == "write" else "edit"
        target_file = _extract_claude_file_path(payload)
    elif tool_name in _SHELL_TOOLS:
        tool_kind = "shell"
        if isinstance(tool_input, dict):
            command = str(tool_input.get("command") or "")
    else:
        target_file = _extract_claude_file_path(payload)

    cwd = (payload.get("cwd") or "").strip()
    prompt = str(payload.get("prompt") or "").strip()

    return ev.HookContext(
        harness="claude_code",
        session_id=(payload.get("session_id") or "").strip(),
        project_id="",
        workspace_paths=[cwd] if cwd else [],
        cwd=cwd,
        transcript_path=(payload.get("transcript_path") or "").strip(),
        user_prompt=prompt,
        invocation_num=0,
        tool_kind=tool_kind,
        target_file=target_file,
        command=command,
        has_error=_response_has_error(payload),
        mirror_transcript=False,
        supports_send_message=False,
    )


def handle_session_start(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    ctx = _build_ctx(payload)
    _persist_session_env(ctx.session_id)
    res = ev.on_session_start(ctx, bus_dir=bus_dir, now=now, query_ls=False)
    if not res or not res.get("system_text"):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": res["system_text"],
        }
    }


def handle_user_prompt_submit(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    res = ev.on_turn_sync(_build_ctx(payload), bus_dir=bus_dir, now=now, query_ls=False)
    if not res or not res.get("system_text"):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": res["system_text"],
        }
    }


def handle_pre_tool_use(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    res = ev.on_pre_edit(_build_ctx(payload), bus_dir=bus_dir, now=now, query_ls=False)
    if res.get("decision") == "deny":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": res.get("reason", "File is being edited by an active peer session."),
            }
        }
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }
    }


def handle_post_tool_use(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    ev.on_post_tool(_build_ctx(payload), bus_dir=bus_dir, now=now)
    return {}


def handle_stop(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    ev.on_stop(_build_ctx(payload), bus_dir=bus_dir, now=now)
    return {}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Claude Code peer-collab lifecycle hook")
    parser.add_argument(
        "--event",
        choices=("", "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"),
        default="",
    )
    args = parser.parse_args(argv)

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    event_name = (args.event or str(payload.get("hook_event_name") or "")).strip()
    try:
        if event_name == "SessionStart":
            result = handle_session_start(payload)
        elif event_name == "UserPromptSubmit":
            result = handle_user_prompt_submit(payload)
        elif event_name == "PreToolUse":
            result = handle_pre_tool_use(payload)
        elif event_name == "PostToolUse":
            result = handle_post_tool_use(payload)
        elif event_name == "Stop":
            result = handle_stop(payload)
        else:
            result = {}
    except Exception as exc:
        print(f"[peer-collab claude-code {event_name or 'unknown'}] fail-open error: {exc}", file=sys.stderr)
        if event_name == "PreToolUse":
            result = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        else:
            result = {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
