"""Deterministic 4-tier cross-project wakeup router and ephemeral relay state machine.

Zero external dependencies (Python 3.9+ stdlib).

Routing tiers:
  - Tier 0 (same_project_direct)   : Same Antigravity projectId -> instruct native `send_message` (0 relays).
  - Tier 1 (fastpath_running_note) : Target is `RUN_STATE_RUNNING` -> queue high-priority `bus_note` for next
                                     `PreInvocation` step (0 relays).
  - Tier 2 (async `note [--notify]`): Default 0-quota cross-project coordination channel.
  - Tier 3 (wake_relay)            : Cross-project + `RUN_STATE_IDLE` + unarchived + outside 60s cooldown ->
                                     1-shot `flash` relay with dual AMH/hook sentinels, origin envelope,
                                     delivery verification, and `try ... finally` `DeleteConversation`
                                     (falling back to `UpdateConversation(archived=True, pinned=False)` and
                                     `bus_note` persistence if delivery cannot be confirmed).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any, Optional
import urllib.error
import urllib.request

from . import bus as pb

RELAY_PROMPT_SENTINEL = "⚡ [PEER_COLLAB_WAKE_RELAY] __AI_MEMORY_THREAD__"
RELAY_HOOK_SENTINEL = "__PEER_COLLAB_WAKE_RELAY__"
WAKE_ENVELOPE_MARKER = "[Peer Collab Wakeup Envelope]"

WAKE_COOLDOWN_SEC = 60.0
DEFAULT_WAKE_TIMEOUT_SEC = 12.0
DEFAULT_POLL_INTERVAL_SEC = 0.15
RPC_DEFAULT_TIMEOUT_SEC = 3.0


class ConversationServiceError(RuntimeError):
    """Raised when a ConversationService HTTP RPC fails."""

    def __init__(self, method: str, message: str, status_code: int = 0) -> None:
        super().__init__(f"{method} failed ({status_code or 'network'}): {message}")
        self.method = method
        self.status_code = status_code


def send_macos_notification(title: str, subtitle: str = "", body: str = "") -> bool:
    """Send a lightweight macOS notification via osascript; silently fail-open elsewhere."""
    if sys.platform != "darwin":
        return False
    if os.environ.get("PEER_COLLAB_DISABLE_OSASCRIPT", "").strip() == "1":
        return False
    clean_title = pb.clean_one_line(title or "Peer Collab", 80)
    clean_sub = pb.clean_one_line(subtitle or "", 80)
    clean_body = pb.clean_one_line(body or "", 180)
    script = (
        "on run argv\n"
        "  set msgBody to item 1 of argv\n"
        "  set msgTitle to item 2 of argv\n"
        "  set msgSub to item 3 of argv\n"
        '  if msgSub is not "" then\n'
        "    display notification msgBody with title msgTitle subtitle msgSub\n"
        "  else\n"
        "    display notification msgBody with title msgTitle\n"
        "  end if\n"
        "end run"
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script, "--", clean_body, clean_title, clean_sub],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _normalize_ls_base_url(ls_address: str) -> str:
    addr = (ls_address or "").strip().rstrip("/")
    if addr.startswith("http://") or addr.startswith("https://"):
        return addr
    return f"http://{addr}"


def _unwrap_conversation(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    inner = data.get("conversation")
    if isinstance(inner, dict):
        return inner
    return data


def _call_conversation_rpc(
    ls_address: str,
    csrf_token: str,
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = RPC_DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    base = _normalize_ls_base_url(ls_address)
    url = f"{base}/product.v1.ConversationService/{method}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore").strip()
            if not raw:
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
        raise ConversationServiceError(
            method,
            err_body or str(exc.reason or exc),
            status_code=int(exc.code or 0),
        ) from exc
    except Exception as exc:
        raise ConversationServiceError(method, str(exc), status_code=0) from exc


def _resolve_brain_dir(brain_dir: Optional[Path] = None) -> Path:
    if brain_dir is not None:
        return Path(brain_dir)
    env_brain = os.environ.get("PEER_COLLAB_BRAIN_DIR", "").strip() or os.environ.get(
        "ANTIGRAVITY_BRAIN_DIR", ""
    ).strip()
    if env_brain:
        return Path(env_brain).expanduser()
    app_data = Path(
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(Path.home() / ".gemini" / "antigravity"))
    ).expanduser()
    return app_data / "brain"


def build_wakeup_envelope(
    raw_message: str,
    *,
    origin_cid: str,
    origin_title: str = "",
    origin_repo: str = "",
    relay_cid: str = "",
) -> str:
    """Wrap raw message with authentic origin metadata and anti-blackhole reply instructions."""
    origin_short = pb.short_cid(origin_cid)
    relay_short = pb.short_cid(relay_cid) if relay_cid else "ephemeral-relay"
    origin_meta_parts: list[str] = []
    if origin_title:
        origin_meta_parts.append(pb.clean_one_line(origin_title, 48))
    if origin_repo:
        origin_meta_parts.append(f"repo={origin_repo}")
    origin_suffix = f" ({', '.join(origin_meta_parts)})" if origin_meta_parts else ""
    return (
        f"{(raw_message or '').strip()}\n"
        "---\n"
        f"{WAKE_ENVELOPE_MARKER}\n"
        f"from: {origin_short}{origin_suffix}\n"
        f"via_ephemeral_relay: {relay_short} (auto-deleted — DO NOT send_message to this relay)\n"
        f'reply_via: peer-collab note --to {origin_short} "[ACK|NO_REPLY] ..."'
    )


def build_relay_prompt(target_cid: str, envelope: str) -> str:
    """Construct the 1-shot flash relay prompt with dual AMH & peer-collab sentinels."""
    encoded_msg = json.dumps(envelope, ensure_ascii=False)
    return (
        f"{RELAY_PROMPT_SENTINEL} {RELAY_HOOK_SENTINEL}\n"
        "You are an automated 1-shot cross-project wakeup relay. "
        "Call tool `send_message` ONCE immediately with these exact arguments:\n"
        f'- Recipient: "{target_cid}"\n'
        f"- Message: {encoded_msg}\n"
        "Do NOT call any other tool, do NOT read files, and reply ONLY `RELAY_DONE` after `send_message` succeeds."
    )


def _inspect_relay_transcript(brain_dir: Path, relay_cid: str) -> tuple[str, str]:
    """Inspect relay `transcript.jsonl` to confirm `send_message` delivery.

    Returns `(status, error_detail)` where status is one of:
      - `"pending"`   : transcript missing or `send_message` not yet invoked
      - `"call_seen"` : `send_message` tool_call logged, awaiting result
      - `"delivered"` : `send_message` completed without error or `RELAY_DONE` emitted
      - `"failed"`    : `send_message` returned an explicit error
    """
    candidates = (
        brain_dir / relay_cid / ".system_generated" / "logs" / "transcript.jsonl",
        brain_dir / relay_cid / "transcript.jsonl",
    )
    tpath: Optional[Path] = None
    for cand in candidates:
        try:
            if cand.is_file():
                tpath = cand
                break
        except OSError:
            continue
    if tpath is None:
        return "pending", ""

    try:
        raw_text = tpath.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "pending", ""

    saw_call = False
    call_idx = -1
    for idx, raw_line in enumerate(raw_text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        entry_type = str(obj.get("type") or obj.get("role") or "").upper()
        content_str = str(obj.get("content") or obj.get("text") or "")
        is_user_input = (
            entry_type in ("USER_INPUT", "USER", "HUMAN")
            or RELAY_PROMPT_SENTINEL in content_str
            or RELAY_HOOK_SENTINEL in content_str
        )
        if is_user_input:
            continue

        tool_calls = obj.get("tool_calls") or obj.get("toolCalls") or []
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if isinstance(tc, dict) and tc.get("name") == "send_message":
                    saw_call = True
                    if call_idx < 0:
                        call_idx = idx

        if saw_call and idx > call_idx:
            err_val = obj.get("error")
            status_upper = str(obj.get("status") or "").upper()
            is_err = (
                bool(err_val)
                or bool(obj.get("isError"))
                or bool(obj.get("is_error"))
                or status_upper in ("ERROR", "FAILED", "CANCELLED")
            )
            low_line = line.lower()
            if is_err or "cross-project messaging is not allowed" in low_line:
                return "failed", pb.clean_one_line(str(err_val or line), 160)

            has_tool_result = (
                entry_type in ("TOOL_RESPONSE", "TOOL_RESULT", "FUNCTION_RESPONSE", "OBSERVATION", "MCPU")
                or "tool_results" in obj
                or "toolResults" in obj
                or "toolResponse" in obj
                or "result" in obj
                or "output" in obj
            )
            if has_tool_result or "RELAY_DONE" in content_str or "message sent" in low_line:
                return "delivered", ""

        if "RELAY_DONE" in content_str:
            return "delivered", ""

    if saw_call:
        return "call_seen", ""
    return "pending", ""


def _list_unarchived_candidates(
    conn: sqlite3.Connection,
    *,
    group_key: str,
    repo_root: str,
    exclude_cids: set[str],
    ls_address: str,
    csrf_token: str,
    now: Optional[float] = None,
) -> list[dict[str, str]]:
    peers = pb.get_active_peers(
        conn,
        group_key=group_key,
        max_age_sec=pb.ROSTER_VISIBLE_TTL_SEC,
        now=now,
        verify_liveness=False,
        query_ls=False,
    )
    if not peers and repo_root:
        rows = conn.execute(
            "SELECT * FROM peers WHERE repo_root = ? ORDER BY last_heartbeat DESC LIMIT 8",
            (repo_root,),
        ).fetchall()
        peers = [dict(r) for r in rows]

    candidates: list[dict[str, str]] = []
    for p in peers:
        cid = str(p.get("conversation_id") or "").strip()
        if not cid or cid in exclude_cids or pb.is_empty_subagent_peer(p):
            continue
        is_archived = False
        run_state = "RUN_STATE_RUNNING" if p.get("status") == "working" else "RUN_STATE_IDLE"
        title = str(p.get("title") or "").strip()
        if ls_address and csrf_token:
            try:
                raw_conv = _call_conversation_rpc(
                    ls_address,
                    csrf_token,
                    "GetConversation",
                    {"conversationId": cid},
                    timeout=0.8,
                )
                conv = _unwrap_conversation(raw_conv)
                ann = conv.get("annotations") or {}
                st = conv.get("state") or {}
                is_archived = bool(ann.get("archived"))
                title = str(ann.get("title") or st.get("summary") or title).strip()
                run_state = str(st.get("runState") or run_state).strip()
            except Exception:
                pass
        if is_archived:
            continue
        candidates.append(
            {
                "conversation_id": cid,
                "short_cid": pb.short_cid(cid),
                "title": title or "(untitled)",
                "status": "RUNNING" if run_state == "RUN_STATE_RUNNING" else "IDLE",
                "repo_name": str(p.get("repo_name") or ""),
            }
        )
        if len(candidates) >= 5:
            break
    return candidates


def _persist_bus_event(
    conn: sqlite3.Connection,
    bdir: Path,
    *,
    group_key: str,
    repo_root: str,
    repo_name: str,
    from_cid: str,
    from_title: str,
    to_cid: str,
    target_title: str,
    channel: str,
    tag: str,
    raw_message: str,
    unlock: bool,
    notify: bool,
    now: Optional[float],
) -> Optional[int]:
    eid = pb.record_event(
        conn,
        bdir,
        group_key=group_key,
        repo_root=repo_root,
        repo_name=repo_name,
        from_cid=from_cid,
        from_title=from_title,
        to_cid=to_cid,
        channel=channel,
        tag=tag,
        summary=raw_message,
        now=now,
    )
    if unlock and from_cid and to_cid:
        pb.record_negotiation(
            conn,
            repo_root="*",
            rel_path="*",
            from_cid=from_cid,
            to_cid=to_cid,
            kind=channel,
            note=raw_message[:160],
            now=now,
        )
    if notify:
        scope_label = repo_name or (
            group_key.replace("group:", "") if group_key.startswith("group:") else "workspace"
        )
        send_macos_notification(
            title=f"Peer Collab → {target_title or pb.short_cid(to_cid)}",
            subtitle=f"{scope_label} · {pb.short_cid(to_cid)}",
            body=raw_message,
        )
    return eid


def wake_peer(
    *,
    to_cid: str,
    message: str,
    tag: str = "",
    from_cid: str = "",
    repo: str = "",
    unlock: bool = False,
    timeout_sec: float = DEFAULT_WAKE_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    notify: bool = False,
    allow_archived: bool = False,
    force_relay: bool = False,
    keep_on_error: bool = False,
    dry_run: bool = False,
    bus_dir: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
    ls_address: Optional[str] = None,
    csrf_token: Optional[str] = None,
    my_project_id: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Execute the 7-step cross-project wakeup state machine."""
    ts_now = now if now is not None else time.time()
    bdir = pb.resolve_bus_dir(bus_dir)
    resolved_brain_dir = _resolve_brain_dir(brain_dir)
    conn = pb.open_db(bdir)
    try:
        git_ctx = pb.resolve_git_context(repo or os.getcwd())
        origin_cid = (from_cid or pb.detect_current_session_id() or "cli-user").strip()
        cur_proj = (
            my_project_id
            if my_project_id is not None
            else os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
        ).strip()

        origin_title = "User" if origin_cid == "cli-user" else ""
        if origin_cid and origin_cid != "cli-user":
            orow = conn.execute(
                "SELECT title, project_id FROM peers WHERE conversation_id = ?",
                (origin_cid,),
            ).fetchone()
            if orow:
                origin_title = str(orow["title"] or "")
                if not cur_proj and orow["project_id"]:
                    cur_proj = str(orow["project_id"]).strip()

        raw_to = (to_cid or "").strip()
        target_row = conn.execute(
            """
            SELECT * FROM peers
            WHERE conversation_id = ? OR conversation_id LIKE ?
            ORDER BY (conversation_id = ?) DESC, (status = 'working') DESC, last_heartbeat DESC
            LIMIT 1
            """,
            (raw_to, f"{raw_to}%", raw_to),
        ).fetchone()
        target_cid = str(target_row["conversation_id"]) if target_row else raw_to

        group_key = pb.resolve_group_key(
            git_ctx["repo_root"], git_ctx["repo_name"], bus_dir=bdir
        ) or (str(target_row["group_key"]) if target_row else "")
        ev_repo_root = git_ctx["repo_root"] or (str(target_row["repo_root"]) if target_row else "")
        ev_repo_name = git_ctx["repo_name"] or (str(target_row["repo_name"]) if target_row else "")
        target_title = str(target_row["title"]) if target_row and target_row["title"] else ""

        resolved_tag = (tag or "").strip().upper()
        if not resolved_tag:
            resolved_tag, _ = pb.parse_protocol_tag(message, default_tag="FYI")

        addr = (
            ls_address
            if ls_address is not None
            else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        ).strip()
        csrf = (
            csrf_token
            if csrf_token is not None
            else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        ).strip()

        # Step 1a: Missing Antigravity LS env -> graceful fallback to bus_note
        if not addr or not csrf:
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "mode": "fallback_no_ls_env",
                    "channel": "bus_note",
                    "from_cid": origin_cid,
                    "to_cid": target_cid,
                    "tag": resolved_tag,
                }
            eid = _persist_bus_event(
                conn,
                bdir,
                group_key=group_key,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=origin_cid,
                from_title=origin_title,
                to_cid=target_cid,
                target_title=target_title,
                channel="bus_note",
                tag=resolved_tag,
                raw_message=message,
                unlock=unlock,
                notify=notify,
                now=ts_now,
            )
            return {
                "ok": True,
                "mode": "fallback_no_ls_env",
                "delivered": False,
                "channel": "bus_note",
                "event_id": eid,
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "tag": resolved_tag,
            }

        # Step 1b: Inspect live target conversation metadata via GetConversation
        try:
            raw_target = _call_conversation_rpc(
                addr,
                csrf,
                "GetConversation",
                {"conversationId": target_cid},
                timeout=RPC_DEFAULT_TIMEOUT_SEC,
            )
        except ConversationServiceError as exc:
            if exc.status_code in (400, 404):
                return {
                    "ok": False,
                    "code": "TARGET_NOT_FOUND",
                    "mode": "target_not_found",
                    "to_cid": target_cid,
                    "error": str(exc),
                }
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "mode": "fallback_ls_error_note",
                    "channel": "bus_note",
                    "to_cid": target_cid,
                    "warning": str(exc),
                }
            eid = _persist_bus_event(
                conn,
                bdir,
                group_key=group_key,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=origin_cid,
                from_title=origin_title,
                to_cid=target_cid,
                target_title=target_title,
                channel="bus_note",
                tag=resolved_tag,
                raw_message=message,
                unlock=unlock,
                notify=notify,
                now=ts_now,
            )
            return {
                "ok": True,
                "mode": "fallback_ls_error_note",
                "delivered": False,
                "channel": "bus_note",
                "event_id": eid,
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "tag": resolved_tag,
                "warning": str(exc),
            }

        target_conv = _unwrap_conversation(raw_target)
        t_meta = target_conv.get("metadata") or {}
        t_ann = target_conv.get("annotations") or {}
        t_state = target_conv.get("state") or {}

        target_project_id = str(t_meta.get("projectId") or "").strip()
        target_env_id = str(t_meta.get("environmentId") or "").strip()
        target_archived = bool(t_ann.get("archived"))
        target_run_state = str(t_state.get("runState") or "").strip()
        live_title = str(t_ann.get("title") or t_state.get("summary") or "").strip()
        if live_title:
            target_title = live_title

        # Step 1c: Block archived targets unless --allow-archived
        if target_archived and not allow_archived:
            candidates = _list_unarchived_candidates(
                conn,
                group_key=group_key,
                repo_root=ev_repo_root,
                exclude_cids={target_cid, origin_cid},
                ls_address=addr,
                csrf_token=csrf,
                now=ts_now,
            )
            return {
                "ok": False,
                "code": "TARGET_ARCHIVED",
                "mode": "blocked_archived",
                "to_cid": target_cid,
                "target_title": target_title,
                "candidates": candidates,
                "error": (
                    f"Target conversation {target_cid} ({target_title or 'untitled'}) is archived. "
                    "Pass --allow-archived to override or pick an active unarchived candidate."
                ),
            }

        # Step 1d: Empty or outside-of-project target -> downgrade to bus_note
        if not target_project_id or target_project_id == "outside-of-project":
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "mode": "fallback_outside_project_note",
                    "channel": "bus_note",
                    "from_cid": origin_cid,
                    "to_cid": target_cid,
                    "target_project_id": target_project_id,
                    "tag": resolved_tag,
                }
            eid = _persist_bus_event(
                conn,
                bdir,
                group_key=group_key,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=origin_cid,
                from_title=origin_title,
                to_cid=target_cid,
                target_title=target_title,
                channel="bus_note",
                tag=resolved_tag,
                raw_message=message,
                unlock=unlock,
                notify=notify,
                now=ts_now,
            )
            return {
                "ok": True,
                "mode": "fallback_outside_project_note",
                "delivered": False,
                "channel": "bus_note",
                "event_id": eid,
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "target_project_id": target_project_id,
                "tag": resolved_tag,
            }

        # Step 2: Tier 0 same-project short-circuit
        if cur_proj and cur_proj == target_project_id and target_project_id != "outside-of-project":
            return {
                "ok": True,
                "dry_run": dry_run,
                "mode": "same_project_direct",
                "action_required": "call_native_send_message",
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "target_title": target_title,
                "project_id": target_project_id,
                "tag": resolved_tag,
            }

        # Step 3: Tier 1 RUNNING target short-circuit -> bus_note
        if target_run_state == "RUN_STATE_RUNNING" and not force_relay:
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "mode": "fastpath_running_note",
                    "channel": "bus_note",
                    "from_cid": origin_cid,
                    "to_cid": target_cid,
                    "target_run_state": target_run_state,
                    "tag": resolved_tag,
                }
            eid = _persist_bus_event(
                conn,
                bdir,
                group_key=group_key,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=origin_cid,
                from_title=origin_title,
                to_cid=target_cid,
                target_title=target_title,
                channel="bus_note",
                tag=resolved_tag,
                raw_message=message,
                unlock=unlock,
                notify=notify,
                now=ts_now,
            )
            return {
                "ok": True,
                "mode": "fastpath_running_note",
                "delivered": True,
                "channel": "bus_note",
                "event_id": eid,
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "target_title": target_title,
                "target_run_state": target_run_state,
                "tag": resolved_tag,
            }

        # Step 4: 60s anti-storm cooldown per (origin_cid, target_cid)
        if not force_relay:
            recent_wake = conn.execute(
                """
                SELECT id, epoch FROM events
                WHERE channel = 'wake_relay'
                  AND from_cid = ?
                  AND to_cid = ?
                  AND epoch >= ?
                ORDER BY epoch DESC
                LIMIT 1
                """,
                (origin_cid, target_cid, ts_now - WAKE_COOLDOWN_SEC),
            ).fetchone()
            if recent_wake is not None:
                rem = max(0.0, round(WAKE_COOLDOWN_SEC - (ts_now - float(recent_wake["epoch"])), 2))
                if dry_run:
                    return {
                        "ok": True,
                        "dry_run": True,
                        "mode": "cooldown_downgraded_note",
                        "channel": "bus_note",
                        "from_cid": origin_cid,
                        "to_cid": target_cid,
                        "cooldown_remaining_sec": rem,
                        "tag": resolved_tag,
                    }
                eid = _persist_bus_event(
                    conn,
                    bdir,
                    group_key=group_key,
                    repo_root=ev_repo_root,
                    repo_name=ev_repo_name,
                    from_cid=origin_cid,
                    from_title=origin_title,
                    to_cid=target_cid,
                    target_title=target_title,
                    channel="bus_note",
                    tag=resolved_tag,
                    raw_message=message,
                    unlock=unlock,
                    notify=notify,
                    now=ts_now,
                )
                return {
                    "ok": True,
                    "mode": "cooldown_downgraded_note",
                    "delivered": False,
                    "channel": "bus_note",
                    "event_id": eid,
                    "from_cid": origin_cid,
                    "to_cid": target_cid,
                    "cooldown_remaining_sec": rem,
                    "tag": resolved_tag,
                }

        # Dry-run exit before CreateConversation
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "mode": "wake_relay",
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "target_title": target_title,
                "target_project_id": target_project_id,
                "target_environment_id": target_env_id,
                "target_run_state": target_run_state,
                "tag": resolved_tag,
            }

        # Step 5: Build Wakeup Envelope & dual-sentinel relay prompt
        envelope = build_wakeup_envelope(
            message,
            origin_cid=origin_cid,
            origin_title=origin_title,
            origin_repo=git_ctx["repo_name"] or ev_repo_name,
        )
        relay_prompt = build_relay_prompt(target_cid, envelope)
        target_short = pb.short_cid(target_cid)
        relay_title = f"⚡ [Relay → {target_short}]"

        create_req: dict[str, Any] = {
            "projectId": target_project_id,
            "title": relay_title,
            "tags": ["wakeup-relay"],
            "model": "flash",
            "prompt": [{"text": relay_prompt}],
        }
        if target_env_id:
            create_req["environmentId"] = target_env_id

        # Step 6 & 7: Create ephemeral flash relay, verify delivery, and burn after reading
        relay_cid = ""
        delivered = False
        verified_via = ""
        cleanup_action = "none"
        delivery_error = ""

        try:
            raw_created = _call_conversation_rpc(
                addr,
                csrf,
                "CreateConversation",
                create_req,
                timeout=RPC_DEFAULT_TIMEOUT_SEC,
            )
            created_conv = _unwrap_conversation(raw_created)
            relay_cid = str(created_conv.get("id") or created_conv.get("conversationId") or "").strip()
            if not relay_cid:
                raise RuntimeError("CreateConversation returned empty conversation id")

            created_ann = created_conv.get("annotations") or {}
            if isinstance(created_ann, dict) and bool(created_ann.get("pinned")):
                try:
                    _call_conversation_rpc(
                        addr,
                        csrf,
                        "UpdateConversation",
                        {
                            "conversationId": relay_cid,
                            "annotations": {
                                "pinned": False,
                                "title": relay_title,
                            },
                        },
                        timeout=2.0,
                    )
                except Exception:
                    pass

            eff_timeout = max(0.05, float(timeout_sec))
            eff_poll = max(0.01, float(poll_interval_sec))
            deadline = time.monotonic() + eff_timeout

            while True:
                tx_state, tx_err = _inspect_relay_transcript(resolved_brain_dir, relay_cid)
                if tx_state == "failed":
                    delivery_error = f"Relay send_message error: {tx_err}"
                    break
                if tx_state == "delivered":
                    delivered = True
                    verified_via = "relay_transcript"
                    break

                try:
                    t_now_raw = _call_conversation_rpc(
                        addr,
                        csrf,
                        "GetConversation",
                        {"conversationId": target_cid},
                        timeout=1.5,
                    )
                    t_now_conv = _unwrap_conversation(t_now_raw)
                    t_now_rs = str(((t_now_conv.get("state") or {}).get("runState")) or "").strip()
                    if t_now_rs == "RUN_STATE_RUNNING":
                        if tx_state == "call_seen":
                            delivered = True
                            verified_via = "target_running_after_call"
                            break
                        r_now_raw = _call_conversation_rpc(
                            addr,
                            csrf,
                            "GetConversation",
                            {"conversationId": relay_cid},
                            timeout=1.5,
                        )
                        r_now_conv = _unwrap_conversation(r_now_raw)
                        r_now_rs = str(((r_now_conv.get("state") or {}).get("runState")) or "").strip()
                        if r_now_rs in ("RUN_STATE_IDLE", "RUN_STATE_DONE", "RUN_STATE_COMPLETED"):
                            delivered = True
                            verified_via = "target_running_relay_idle"
                            break
                except Exception:
                    pass

                if time.monotonic() >= deadline:
                    if not delivery_error:
                        delivery_error = (
                            f"Timed out after {eff_timeout:.2f}s waiting for relay delivery confirmation"
                        )
                    break
                time.sleep(eff_poll)
        except Exception as exc:
            delivery_error = str(exc)
        finally:
            if relay_cid:
                if keep_on_error and not delivered:
                    cleanup_action = "kept_on_error"
                else:
                    try:
                        _call_conversation_rpc(
                            addr,
                            csrf,
                            "DeleteConversation",
                            {"conversationId": relay_cid},
                            timeout=2.5,
                        )
                        cleanup_action = "deleted"
                    except Exception:
                        try:
                            _call_conversation_rpc(
                                addr,
                                csrf,
                                "UpdateConversation",
                                {
                                    "conversationId": relay_cid,
                                    "annotations": {
                                        "archived": True,
                                        "pinned": False,
                                        "title": "[Auto-Cleaned Relay]",
                                    },
                                },
                                timeout=2.5,
                            )
                            cleanup_action = "archived_fallback"
                        except Exception:
                            cleanup_action = "cleanup_failed"

        if delivered:
            eid = _persist_bus_event(
                conn,
                bdir,
                group_key=group_key,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=origin_cid,
                from_title=origin_title,
                to_cid=target_cid,
                target_title=target_title,
                channel="wake_relay",
                tag=resolved_tag,
                raw_message=message,
                unlock=unlock,
                notify=notify,
                now=ts_now,
            )
            return {
                "ok": True,
                "mode": "wake_relay",
                "delivered": True,
                "verified_via": verified_via,
                "channel": "wake_relay",
                "event_id": eid,
                "from_cid": origin_cid,
                "to_cid": target_cid,
                "target_title": target_title,
                "relay_cid": relay_cid,
                "cleanup": cleanup_action,
                "tag": resolved_tag,
            }

        eid = _persist_bus_event(
            conn,
            bdir,
            group_key=group_key,
            repo_root=ev_repo_root,
            repo_name=ev_repo_name,
            from_cid=origin_cid,
            from_title=origin_title,
            to_cid=target_cid,
            target_title=target_title,
            channel="bus_note",
            tag=resolved_tag,
            raw_message=message,
            unlock=unlock,
            notify=notify,
            now=ts_now,
        )
        return {
            "ok": True,
            "mode": "fallback_relay_timeout_note",
            "delivered": False,
            "channel": "bus_note",
            "event_id": eid,
            "from_cid": origin_cid,
            "to_cid": target_cid,
            "target_title": target_title,
            "relay_cid": relay_cid,
            "cleanup": cleanup_action,
            "tag": resolved_tag,
            "warning": delivery_error,
        }
    finally:
        conn.close()
