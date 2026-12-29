"""Antigravity lifecycle hook adapter (camelCase protojson schema).

Events:
  - SessionStart   : Register peer card + inject active peer roster if siblings exist.
  - PreInvocation  : Incremental unread peer sync + HEAD drift + inline user_markdown chip.
  - PreToolUse     : Negotiate-before-edit guard when another RUNNING peer owns the same file.
  - PostToolUse    : Track file touches, lazy peer_join, auto-broadcast git commit/push/deploy.
  - Stop           : Final transcript mirror, downgrade peer status to idle, throttled DB prune.

Strictly obeys Antigravity protojson camelCase schemas and fails open on unexpected errors.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Optional

from .. import events as ev


def _extract_edit_path(payload: dict[str, Any]) -> str:
    tc = payload.get("toolCall") or {}
    args = tc.get("args") or {}
    if not isinstance(args, dict):
        return ""
    for key in ("Path", "path", "TargetFile", "file_path", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _build_ctx(payload: dict[str, Any]) -> ev.HookContext:
    tc = payload.get("toolCall") or {}
    tool_name = (tc.get("name") or "").strip().lower()
    args = tc.get("args") or {}
    tool_kind = ""
    target_file = ""
    command = ""
    if tool_name in ("edit_file", "write_file"):
        tool_kind = "edit" if tool_name == "edit_file" else "write"
        target_file = _extract_edit_path(payload)
    elif tool_name == "run_command":
        tool_kind = "shell"
        if isinstance(args, dict):
            command = str(args.get("CommandLine") or "")
    else:
        target_file = _extract_edit_path(payload)

    wpaths = payload.get("workspacePaths") or []
    if not isinstance(wpaths, list):
        wpaths = []

    return ev.HookContext(
        harness="antigravity",
        session_id=(payload.get("conversationId") or "").strip(),
        project_id=os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
        workspace_paths=[str(wp) for wp in wpaths if isinstance(wp, str)],
        cwd=(payload.get("cwd") or "").strip(),
        transcript_path=(payload.get("transcriptPath") or "").strip(),
        user_prompt=(payload.get("lastUserInput") or "").strip(),
        invocation_num=int(payload.get("invocationNum") or 0),
        tool_kind=tool_kind,
        target_file=target_file,
        command=command,
        has_error=bool(payload.get("error")),
        mirror_transcript=True,
        supports_send_message=True,
    )


def _build_injection(system_text: str, user_markdown: str = "") -> dict[str, Any]:
    sm: dict[str, Any] = {"systemMessage": system_text}
    if user_markdown:
        sm["metadata"] = {"user_markdown": user_markdown}
    return {"injectSteps": [{"systemMessage": sm}]}


def handle_session_start(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = True,
) -> dict[str, Any]:
    res = ev.on_session_start(_build_ctx(payload), bus_dir=bus_dir, now=now, query_ls=query_ls)
    if not res or not res.get("system_text"):
        return {}
    return _build_injection(res["system_text"], user_markdown=res.get("user_markdown", ""))


def handle_pre_invocation(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = True,
) -> dict[str, Any]:
    res = ev.on_turn_sync(_build_ctx(payload), bus_dir=bus_dir, now=now, query_ls=query_ls)
    if not res or not res.get("system_text"):
        return {}
    return _build_injection(res["system_text"], user_markdown=res.get("user_markdown", ""))


def handle_pre_tool_use(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = True,
) -> dict[str, Any]:
    return ev.on_pre_edit(_build_ctx(payload), bus_dir=bus_dir, now=now, query_ls=query_ls)


def handle_post_tool_use(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    return ev.on_post_tool(_build_ctx(payload), bus_dir=bus_dir, now=now)


def handle_stop(
    payload: dict[str, Any],
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    return ev.on_stop(_build_ctx(payload), bus_dir=bus_dir, now=now)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity peer-collab lifecycle hook")
    parser.add_argument(
        "--event",
        choices=("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"),
        required=True,
    )
    args = parser.parse_args(argv)

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        if args.event == "SessionStart":
            result = handle_session_start(payload)
        elif args.event == "PreInvocation":
            result = handle_pre_invocation(payload)
        elif args.event == "PreToolUse":
            result = handle_pre_tool_use(payload)
        elif args.event == "PostToolUse":
            result = handle_post_tool_use(payload)
        else:
            result = handle_stop(payload)
    except Exception as exc:
        print(f"[peer-collab antigravity {args.event}] fail-open error: {exc}", file=sys.stderr)
        result = {"decision": "allow"} if args.event == "PreToolUse" else {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
