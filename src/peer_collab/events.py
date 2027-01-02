"""Harness-agnostic lifecycle engine shared by Antigravity, Claude Code, and generic adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Optional

from . import bus as pb
from . import i18n

SESSION_START_UNREAD_LIMIT = 3
TURN_SYNC_UNREAD_LIMIT = 4
RAW_UNREAD_FETCH_LIMIT = 24

GIT_COMMIT_RE = re.compile(r"(?:^|[;&|]\s*|\n\s*)(?:rtk\s+(?:bypass\s+)?)?git\b[^\n;&|]*\bcommit\b")
GIT_PUSH_RE = re.compile(r"(?:^|[;&|]\s*|\n\s*)(?:rtk\s+(?:bypass\s+)?)?git\b[^\n;&|]*\bpush\b")
DEPLOY_RE = re.compile(
    r"(?:^|[;&|]\s*|\n\s*)(?:npx\s+)?(?:wrangler\s+deploy|vercel\s+--prod|fastlane\b|xcrun\s+altool\b)"
)
GIT_C_ARG_RE = re.compile(r"\bgit\s+-C\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))")

_RELAY_SENTINELS = ("__PEER_COLLAB_WAKE_RELAY__", "[PEER_COLLAB_WAKE_RELAY]")


@dataclass
class HookContext:
    harness: str = "generic"
    session_id: str = ""
    project_id: str = ""
    workspace_paths: list[str] = field(default_factory=list)
    cwd: str = ""
    transcript_path: str = ""
    user_prompt: str = ""
    invocation_num: int = 0
    tool_kind: str = ""          # "edit" | "write" | "shell" | ""
    target_file: str = ""
    command: str = ""
    has_error: bool = False
    mirror_transcript: bool = False
    supports_send_message: bool = False
    cli_name: str = ""

    def resolved_cli_name(self) -> str:
        return (self.cli_name or os.environ.get("PEER_COLLAB_CLI", "")).strip() or "peer-collab"


def _has_relay_sentinel(text: str) -> bool:
    if not text:
        return False
    return any(tok in text for tok in _RELAY_SENTINELS)


def _is_ephemeral_relay_ctx(ctx: HookContext) -> bool:
    """Return True if `ctx` belongs to a 1-shot `peer-collab wake` relay conversation."""
    if _has_relay_sentinel(ctx.user_prompt or ""):
        return True

    candidates: list[Path] = []
    tpath = (ctx.transcript_path or "").strip()
    if tpath:
        candidates.append(Path(tpath))
    elif ctx.harness == "antigravity" and (ctx.session_id or "").strip():
        cid = ctx.session_id.strip()
        env_brain = os.environ.get("PEER_COLLAB_BRAIN_DIR", "").strip() or os.environ.get(
            "ANTIGRAVITY_BRAIN_DIR", ""
        ).strip()
        if env_brain:
            brain_root = Path(env_brain).expanduser()
        else:
            app_data = Path(
                os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(Path.home() / ".gemini" / "antigravity"))
            ).expanduser()
            brain_root = app_data / "brain"
        candidates.append(brain_root / cid / ".system_generated" / "logs" / "transcript.jsonl")
        candidates.append(brain_root / cid / "transcript.jsonl")

    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            with cand.open("rb") as fh:
                head = fh.read(4096).decode("utf-8", errors="ignore")
            if _has_relay_sentinel(head):
                return True
        except OSError:
            continue
    return False


def _heads_match(a: str, b: str) -> bool:
    sa = (a or "").strip().lower()
    sb = (b or "").strip().lower()
    return bool(sa and sb and (sa.startswith(sb) or sb.startswith(sa)))


def _pick_anchor_path(ctx: HookContext, target_file: str = "") -> str:
    if target_file and not pb.is_non_project_scratch(target_file):
        return target_file
    for wp in ctx.workspace_paths:
        if isinstance(wp, str) and wp.strip():
            return wp.strip()
    cwd = (ctx.cwd or "").strip()
    if cwd and not pb.is_non_project_scratch(cwd):
        return cwd
    return cwd


def _infer_title(ctx: HookContext, existing_title: str, existing_proj: str, query_ls: bool) -> tuple[str, str]:
    """Return `(title, project_id)` from host metadata, DB row, or user prompt."""
    cid = (ctx.session_id or "").strip()
    project_id = (ctx.project_id or "").strip() or existing_proj
    title = existing_title or ""
    if (query_ls or not project_id or not title) and cid and ctx.harness == "antigravity":
        meta = pb.fetch_conversation_meta(cid)
        if meta.get("title"):
            title = meta["title"]
        if meta.get("project_id"):
            project_id = meta["project_id"]
    if not title:
        raw_input = (ctx.user_prompt or "").strip()
        if raw_input and not raw_input.startswith("/"):
            title = pb.clean_one_line(raw_input, 60)
    return title, project_id


def _bootstrap_peer(
    conn,
    bus_dir: Path,
    ctx: HookContext,
    *,
    target_file: str = "",
    status: str = "working",
    now: Optional[float] = None,
    query_ls: bool = False,
    init_cursor_to_latest: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    cid = (ctx.session_id or "").strip()
    anchor = _pick_anchor_path(ctx, target_file=target_file)
    git_ctx = pb.resolve_git_context(anchor)
    existing_row = conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (cid,)).fetchone()
    existing = dict(existing_row) if existing_row else {}

    repo_root = git_ctx["repo_root"] or existing.get("repo_root", "")
    repo_name = git_ctx["repo_name"] or existing.get("repo_name", "")
    gkey = pb.resolve_group_key(repo_root, repo_name, bus_dir=bus_dir) or existing.get("group_key", "")
    cwd = git_ctx["checkout_root"] or (ctx.cwd or "").strip() or existing.get("cwd", "")
    title, project_id = _infer_title(
        ctx,
        existing.get("title", ""),
        existing.get("project_id", ""),
        query_ls=query_ls,
    )
    intent = pb.clean_one_line(ctx.user_prompt or "", 140)
    tpath = (ctx.transcript_path or "").strip()

    peer = pb.upsert_peer(
        conn,
        conversation_id=cid,
        project_id=project_id,
        repo_root=repo_root,
        repo_name=repo_name,
        group_key=gkey,
        cwd=cwd,
        git_branch=git_ctx["git_branch"],
        base_head=existing.get("base_head") or git_ctx["head"],
        title=title,
        intent=intent,
        status=status,
        transcript_path=tpath,
        now=now,
        init_cursor_to_latest=init_cursor_to_latest,
    )
    if ctx.mirror_transcript and peer and peer.get("transcript_path"):
        pb.mirror_transcript_peer_messages(conn, bus_dir, peer, now=now)
    return peer, git_ctx


def _cap_injectable_events(events: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Prioritize direct notes (`to_cid != ''`) before group broadcasts, keeping newest up to `limit`."""
    if len(events) <= limit:
        return events
    direct = [e for e in events if e.get("to_cid")]
    bcast = [e for e in events if not e.get("to_cid")]
    kept_direct = direct[-limit:]
    rem = max(0, limit - len(kept_direct))
    kept_bcast = bcast[-rem:] if rem > 0 else []
    return kept_direct + kept_bcast


def _format_roster_lines(peers: list[dict[str, Any]], my_project_id: str, cli_name: str) -> list[str]:
    lines: list[str] = []
    for p in peers[:6]:
        st = "RUNNING" if p["status"] == "working" else "IDLE"
        title = p.get("title") or pb.clean_one_line(p.get("intent") or "", 48) or "(untitled)"
        repo_branch = f"{p.get('repo_name') or '?'}@{p.get('git_branch') or '?'}"
        files = ", ".join(p["files"][:3]) if p.get("files") else ""
        file_part = f" | files: {files}" if files else ""
        channel_hint = ""
        if my_project_id and p.get("project_id") and my_project_id != p.get("project_id"):
            channel_hint = f" [cross-project -> {cli_name}]"
        lines.append(
            f"- `{p['conversation_id']}` ({title}) [{st}, {pb.format_age(p['age_sec'])} ago, {repo_branch}]{file_part}{channel_hint}"
        )
    return lines


def _format_event_lines(
    events: list[dict[str, Any]],
    *,
    now: Optional[float] = None,
    limit: int = 8,
) -> list[str]:
    ts_now = now if now is not None else time.time()
    lines: list[str] = []
    for ev in events[:limit]:
        sender = pb.short_cid(ev.get("from_cid", ""))
        title = f" ({ev['from_title'][:24]})" if ev.get("from_title") else ""
        repo = f"[{ev['repo_name']}] " if ev.get("repo_name") else ""
        direct = " [TO YOU]" if ev.get("to_cid") else ""
        ev_epoch = ev.get("epoch")
        if ev_epoch is not None:
            age_str = pb.format_age(max(0, int(ts_now - float(ev_epoch))))
            tag_label = f"{ev['tag']}|{age_str}"
        else:
            tag_label = str(ev["tag"])
        lines.append(
            f"- `[{tag_label}]`{direct} {repo}`{sender}`{title}: {pb.clean_one_line(ev.get('summary', ''), 120)}"
        )
    return lines


def _detect_git_repo_from_cmd(cmd: str, fallback_cwd: str) -> str:
    m = GIT_C_ARG_RE.search(cmd)
    if m:
        for grp in m.groups():
            if grp:
                return grp
    return fallback_cwd


def _read_latest_commit(repo_dir: str) -> tuple[str, str, str, list[str]]:
    """Return `(short_sha, head12, subject, changed_files)`."""
    try:
        out = subprocess.check_output(
            ["git", "-C", repo_dir, "log", "-1", "--format=%h%x1f%H%x1f%s"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        ).decode("utf-8", errors="ignore").strip()
        parts = out.split("\x1f", 2)
        short_sha = parts[0].strip() if parts else ""
        full_sha = parts[1].strip() if len(parts) > 1 else ""
        head12 = full_sha[:12] if full_sha else short_sha
        subj = parts[2].strip() if len(parts) > 2 else ""
        files_out = subprocess.check_output(
            ["git", "-C", repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        ).decode("utf-8", errors="ignore")
        files = [f.strip() for f in files_out.splitlines() if f.strip()][:20]
        return short_sha, head12, subj, files
    except Exception:
        return "", "", "", []


def on_session_start(
    ctx: HookContext,
    *,
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = False,
) -> dict[str, Any]:
    cid = (ctx.session_id or "").strip()
    if not cid or _is_ephemeral_relay_ctx(ctx):
        return {}
    bdir = pb.resolve_bus_dir(bus_dir)
    conn = pb.open_db(bdir)
    try:
        peer, _ = _bootstrap_peer(
            conn, bdir, ctx, status="working", now=now, query_ls=query_ls, init_cursor_to_latest=False
        )
        gkey = peer.get("group_key") or ""
        siblings: list[dict[str, Any]] = []
        if gkey:
            siblings = pb.get_injectable_peers(
                conn, group_key=gkey, exclude_cid=cid, now=now, query_ls=query_ls
            )
        ss_bcast_win = pb._env_float("PEER_BUS_SESSION_START_TTL_SEC", pb.SESSION_START_WINDOW_SEC)
        raw_unread = pb.fetch_unread_events(
            conn,
            conversation_id=cid,
            group_key=gkey,
            since_id=0,
            limit=RAW_UNREAD_FETCH_LIMIT,
            now=now,
            broadcast_window_sec=ss_bcast_win,
        )
        unread = _cap_injectable_events(pb.coalesce_events(raw_unread), limit=SESSION_START_UNREAD_LIMIT)

        if gkey:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM events WHERE group_key = ? OR to_cid = ?",
                (gkey, cid),
            ).fetchone()
        else:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM events WHERE to_cid = ?",
                (cid,),
            ).fetchone()
        max_id = int(max_row["m"]) if max_row else 0
        if max_id > int(peer.get("last_seen_event_id") or 0):
            conn.execute("UPDATE peers SET last_seen_event_id = ? WHERE conversation_id = ?", (max_id, cid))
            conn.commit()

        if not siblings and not unread:
            return {}

        if not gkey:
            scope = "direct"
        elif gkey.startswith("group:"):
            scope = gkey.replace("group:", "")
        else:
            scope = peer.get("repo_name") or gkey
        parts = [f"[Peer Collab · {scope}] Active sibling sessions & recent updates:"]
        if siblings:
            parts.append("Active peers:")
            parts.extend(_format_roster_lines(siblings, peer.get("project_id", ""), ctx.resolved_cli_name()))
        if unread:
            parts.append("Recent peer updates:")
            parts.extend(_format_event_lines(unread, now=now, limit=SESSION_START_UNREAD_LIMIT))

        working_cnt = sum(1 for s in siblings if s["status"] == "working")
        user_md = i18n.session_start_user_markdown(scope, len(siblings), working_cnt, len(unread))
        return {
            "scope": scope,
            "system_text": "\n".join(parts),
            "user_markdown": user_md,
        }
    finally:
        conn.close()


def on_turn_sync(
    ctx: HookContext,
    *,
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = False,
) -> dict[str, Any]:
    cid = (ctx.session_id or "").strip()
    if not cid or _is_ephemeral_relay_ctx(ctx):
        return {}
    inv_num = int(ctx.invocation_num or 0)
    bdir = pb.resolve_bus_dir(bus_dir)
    conn = pb.open_db(bdir)
    try:
        prev_row = conn.execute("SELECT * FROM peers WHERE conversation_id = ?", (cid,)).fetchone()
        was_new = prev_row is None
        prev_head = (prev_row["base_head"] if prev_row else "") or ""

        peer, git_ctx = _bootstrap_peer(
            conn, bdir, ctx, status="working", now=now, query_ls=(query_ls and inv_num == 0)
        )
        gkey = peer.get("group_key") or ""

        since_id = int(peer.get("last_seen_event_id") or 0)
        raw_unread = pb.fetch_unread_events(
            conn,
            conversation_id=cid,
            group_key=gkey,
            since_id=since_id,
            limit=RAW_UNREAD_FETCH_LIMIT,
            now=now,
        )
        unread = _cap_injectable_events(pb.coalesce_events(raw_unread), limit=TURN_SYNC_UNREAD_LIMIT)

        head_notice = ""
        cur_head = git_ctx.get("head") or ""
        if prev_head and cur_head and not _heads_match(prev_head, cur_head):
            conn.execute("UPDATE peers SET base_head = ? WHERE conversation_id = ?", (cur_head, cid))
            conn.commit()
            my_repo_root = git_ctx.get("repo_root") or peer.get("repo_root") or ""
            short7 = cur_head[:7]
            covered_by_commit = any(
                ev.get("channel") == "auto_commit"
                and ev.get("tag") == "COMMIT"
                and (not my_repo_root or not ev.get("repo_root") or ev.get("repo_root") == my_repo_root)
                and bool(short7 and short7 in (ev.get("summary") or ""))
                for ev in unread
            )
            if not covered_by_commit:
                repo_label = peer.get("repo_name") or git_ctx.get("repo_name") or "repo"
                head_notice = f"Repo `{repo_label}` HEAD `{prev_head[:8]}` → `{cur_head[:8]}` (external commit)"
        elif prev_head and cur_head and prev_head != cur_head and len(cur_head) > len(prev_head):
            conn.execute("UPDATE peers SET base_head = ? WHERE conversation_id = ?", (cur_head, cid))
            conn.commit()

        siblings: list[dict[str, Any]] = []
        if gkey and was_new and inv_num == 0:
            siblings = pb.get_injectable_peers(
                conn, group_key=gkey, exclude_cid=cid, now=now, query_ls=(query_ls and inv_num == 0)
            )

        if raw_unread:
            new_cursor = max(int(e["id"]) for e in raw_unread)
            conn.execute("UPDATE peers SET last_seen_event_id = ? WHERE conversation_id = ?", (new_cursor, cid))
            conn.commit()

        if not unread and not head_notice and not siblings:
            return {}

        if not gkey:
            scope = "direct"
        elif gkey.startswith("group:"):
            scope = gkey.replace("group:", "")
        else:
            scope = peer.get("repo_name") or gkey
        parts = [f"[Peer Collab Sync · {scope}]"]
        if head_notice:
            parts.append(f"- [HEAD_DRIFT] {head_notice}")
        if siblings:
            parts.append("Active peers:")
            parts.extend(_format_roster_lines(siblings, peer.get("project_id", ""), ctx.resolved_cli_name()))
        if unread:
            parts.append("New updates since last check:")
            parts.extend(_format_event_lines(unread, now=now, limit=TURN_SYNC_UNREAD_LIMIT))

        ev_highlights = [
            f"`{pb.short_cid(ev['from_cid'])}` [{ev['tag']}] {pb.clean_one_line(ev['summary'], 42)}"
            for ev in unread[:2]
        ]
        user_md = i18n.turn_sync_user_markdown(
            scope,
            head_short=cur_head[:8] if head_notice else "",
            event_highlights=ev_highlights,
            total_unread=len(unread),
            sibling_count=len(siblings),
        )
        return {
            "scope": scope,
            "system_text": "\n".join(parts),
            "user_markdown": user_md,
        }
    finally:
        conn.close()


def on_pre_edit(
    ctx: HookContext,
    *,
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
    query_ls: bool = False,
) -> dict[str, Any]:
    cid = (ctx.session_id or "").strip()
    if not cid or _is_ephemeral_relay_ctx(ctx):
        return {"decision": "allow"}
    target_file = (ctx.target_file or "").strip()
    if not target_file or pb.is_non_project_scratch(target_file):
        return {"decision": "allow"}

    bdir = pb.resolve_bus_dir(bus_dir)
    conn = pb.open_db(bdir)
    try:
        peer, git_ctx = _bootstrap_peer(
            conn, bdir, ctx, target_file=target_file, status="working", now=now, query_ls=False
        )
        repo_root = git_ctx.get("repo_root") or ""
        if not repo_root:
            return {"decision": "allow"}
        rel_path = pb.rel_path_in_repo(target_file, git_ctx.get("checkout_root", ""), repo_root)
        my_cwd = git_ctx.get("checkout_root") or (ctx.cwd or "")

        conflicts = pb.find_file_conflicts(
            conn,
            repo_root=repo_root,
            rel_path=rel_path,
            my_cid=cid,
            my_cwd=my_cwd,
            now=now,
            query_ls=query_ls,
        )
        blocking = conflicts["blocking"]
        if not blocking:
            return {"decision": "allow"}

        top = blocking[0]
        peer_cid = top["conversation_id"]
        peer_title = top.get("title") or "(untitled)"
        peer_proj = top.get("project_id") or ""
        my_proj = peer.get("project_id") or ""
        age_str = pb.format_age(top["age_sec"])

        dedup = f"conflict:{repo_root}:{rel_path}:{cid}:{peer_cid}:{int((now or time.time()) // 120)}"
        pb.record_event(
            conn,
            bdir,
            group_key=peer.get("group_key") or "",
            repo_root=repo_root,
            repo_name=git_ctx.get("repo_name", ""),
            from_cid=cid,
            from_title=peer.get("title", ""),
            to_cid=peer_cid,
            channel="auto_file_conflict",
            tag="NEGOTIATE",
            summary=f"Paused edit on `{rel_path}` to negotiate with running peer `{pb.short_cid(peer_cid)}` ({peer_title})",
            files=[rel_path],
            dedup_key=dedup,
            now=now,
        )

        same_project = bool(my_proj and peer_proj and my_proj == peer_proj and my_proj != "outside-of-project")
        same_proj_or_unset = same_project or (not my_proj and not peer_proj)
        reason = i18n.pre_edit_deny_reason(
            rel_path=rel_path,
            age_str=age_str,
            peer_cid=peer_cid,
            peer_short=pb.short_cid(peer_cid),
            peer_title=peer_title,
            same_project_send_message=same_proj_or_unset,
            supports_send_message=ctx.supports_send_message,
            my_proj=my_proj,
            peer_proj=peer_proj,
            cli_name=ctx.resolved_cli_name(),
        )
        return {"decision": "deny", "reason": reason}
    finally:
        conn.close()


def on_post_tool(
    ctx: HookContext,
    *,
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    cid = (ctx.session_id or "").strip()
    if not cid or ctx.has_error or _is_ephemeral_relay_ctx(ctx):
        return {}

    target_file = ""
    cmd = ""
    is_commit = False
    is_push = False
    is_deploy = False

    # Pre-SQLite short-circuit: skip DB open and git inspection for non-matching calls
    if ctx.tool_kind in ("edit", "write"):
        target_file = (ctx.target_file or "").strip()
        if not target_file or pb.is_non_project_scratch(target_file):
            return {}
    elif ctx.tool_kind == "shell":
        cmd = (ctx.command or "").strip()
        if not cmd:
            return {}
        is_commit = bool(GIT_COMMIT_RE.search(cmd))
        is_push = bool(GIT_PUSH_RE.search(cmd))
        is_deploy = bool(DEPLOY_RE.search(cmd))
        if not (is_commit or is_push or is_deploy):
            return {}
    else:
        return {}

    bdir = pb.resolve_bus_dir(bus_dir)
    conn = pb.open_db(bdir)
    try:
        if ctx.tool_kind in ("edit", "write"):
            peer, git_ctx = _bootstrap_peer(
                conn, bdir, ctx, target_file=target_file, status="working", now=now, query_ls=False
            )
            repo_root = git_ctx.get("repo_root") or ""
            repo_name = git_ctx.get("repo_name") or peer.get("repo_name") or ""
            gkey = peer.get("group_key") or ""
            rel = ""
            if repo_root:
                rel = pb.rel_path_in_repo(target_file, git_ctx.get("checkout_root", ""), repo_root)
                pb.record_file_touch(
                    conn,
                    repo_root=repo_root,
                    rel_path=rel,
                    conversation_id=cid,
                    cwd=git_ctx.get("checkout_root") or (ctx.cwd or ""),
                    status="active",
                    now=now,
                )
            if gkey and cid:
                active_others = pb.get_active_peers(
                    conn,
                    group_key=gkey,
                    exclude_cid=cid,
                    max_age_sec=pb.BROADCAST_FRESH_WINDOW_SEC,
                    now=now,
                )
                if active_others:
                    pb.record_event(
                        conn,
                        bdir,
                        group_key=gkey,
                        repo_root=repo_root,
                        repo_name=repo_name,
                        from_cid=cid,
                        from_title=peer.get("title", ""),
                        channel="peer_join",
                        tag="SYNC",
                        summary=f"Joined `{repo_name or 'workspace'}@{git_ctx.get('git_branch') or 'HEAD'}`: {peer.get('title') or peer.get('intent') or 'active edit'}",
                        files=[rel] if rel else [],
                        dedup_key=f"join:{cid}:{gkey}",
                        now=now,
                    )
            return {}

        cmd_repo = _detect_git_repo_from_cmd(cmd, (ctx.cwd or "").strip())
        peer, git_ctx = _bootstrap_peer(
            conn, bdir, ctx, target_file=cmd_repo, status="working", now=now, query_ls=False
        )
        repo_root = git_ctx.get("repo_root") or peer.get("repo_root") or ""
        repo_name = git_ctx.get("repo_name") or peer.get("repo_name") or ""
        gkey = peer.get("group_key") or ""

        if is_commit and repo_root:
            short_sha, head12, subj, files = _read_latest_commit(git_ctx.get("checkout_root") or repo_root)
            if short_sha:
                conn.execute(
                    "UPDATE peers SET base_head = ? WHERE conversation_id = ?",
                    (head12 or short_sha, cid),
                )
                if files:
                    placeholders = ",".join("?" for _ in files)
                    conn.execute(
                        f"UPDATE file_touches SET status = 'committed' WHERE repo_root = ? AND conversation_id = ? AND rel_path IN ({placeholders})",
                        [repo_root, cid, *files],
                    )
                conn.commit()
                pb.record_event(
                    conn,
                    bdir,
                    group_key=gkey,
                    repo_root=repo_root,
                    repo_name=repo_name,
                    from_cid=cid,
                    from_title=peer.get("title", ""),
                    channel="auto_commit",
                    tag="COMMIT",
                    summary=f"Committed `{short_sha}` ({git_ctx.get('git_branch') or 'HEAD'}): {subj}",
                    files=files,
                    dedup_key=f"commit:{repo_root}:{short_sha}",
                    now=now,
                )
        elif is_push and repo_root:
            head = git_ctx.get("head") or ""
            pb.record_event(
                conn,
                bdir,
                group_key=gkey,
                repo_root=repo_root,
                repo_name=repo_name,
                from_cid=cid,
                from_title=peer.get("title", ""),
                channel="auto_commit",
                tag="FYI",
                summary=f"Pushed `{repo_name}` `{git_ctx.get('git_branch') or 'HEAD'}` (`{head[:8]}`) to remote",
                dedup_key=f"push:{repo_root}:{head}:{int((now or time.time()) // 30)}",
                now=now,
            )
        elif is_deploy and gkey:
            pb.record_event(
                conn,
                bdir,
                group_key=gkey,
                repo_root=repo_root,
                repo_name=repo_name,
                from_cid=cid,
                from_title=peer.get("title", ""),
                channel="auto_commit",
                tag="FYI",
                summary=f"Deployed `{repo_name or 'service'}` via `{pb.clean_one_line(cmd, 80)}`",
                dedup_key=f"deploy:{repo_root}:{cid}:{int((now or time.time()) // 60)}",
                now=now,
            )
        return {}
    finally:
        conn.close()


def on_stop(
    ctx: HookContext,
    *,
    bus_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    cid = (ctx.session_id or "").strip()
    if not cid or _is_ephemeral_relay_ctx(ctx):
        return {}
    bdir = pb.resolve_bus_dir(bus_dir)
    conn = pb.open_db(bdir)
    try:
        _bootstrap_peer(conn, bdir, ctx, status="idle", now=now, query_ls=False)
        conn.execute(
            "UPDATE file_touches SET status = 'idle_dirty' WHERE conversation_id = ? AND status = 'active'",
            (cid,),
        )
        conn.commit()
        pb.maybe_auto_prune(conn, bdir, now=now)
        return {}
    finally:
        conn.close()
