"""Unified CLI for peer-collab (also compatible with legacy `peer-bus` symlink)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Optional

from . import __version__
from . import bus as pb
from . import wake
from .adapters import antigravity as agy_adapter
from .adapters import claude_code as cc_adapter


def _cli_current_context(repo_arg: str = "") -> dict[str, str]:
    target = repo_arg or os.getcwd()
    git_ctx = pb.resolve_git_context(target)
    cid = pb.detect_current_session_id()
    proj = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    gkey = pb.resolve_group_key(git_ctx["repo_root"], git_ctx["repo_name"])
    return {
        "cid": cid,
        "project_id": proj,
        "group_key": gkey,
        **git_ctx,
    }


def cmd_roster(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        ctx = _cli_current_context(args.repo or "")
        gkey = "" if args.all else (f"group:{args.group}" if args.group else ctx["group_key"])
        peers = pb.get_active_peers(
            conn,
            group_key=gkey,
            exclude_cid="" if args.include_self else ctx["cid"],
            max_age_sec=float(args.hours) * 3600.0,
            verify_liveness=True,
            query_ls=bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()),
        )
        if not getattr(args, "include_subagents", False):
            peers = [p for p in peers if not pb.is_empty_subagent_peer(p)]

        if args.json:
            print(json.dumps({"group_key": gkey, "self": ctx["cid"], "peers": peers}, indent=2, ensure_ascii=False))
            return 0
        scope = gkey or "all"
        print(f"Peer Roster ({scope}) — {len(peers)} session(s):")
        if not peers:
            print("  (no other active sessions recorded)")
            return 0
        for p in peers:
            st = "RUNNING" if p["status"] == "working" else "IDLE"
            files = ", ".join(p["files"][:4]) if p["files"] else "-"
            same_proj = ""
            if ctx["project_id"] and p.get("project_id"):
                same_proj = (
                    " [same-project: send_message OK]"
                    if p["project_id"] == ctx["project_id"]
                    else " [cross-project: note (0-quota) | wake (if urgent & IDLE)]"
                )
            print(
                f"  - {p['conversation_id']} | {st} ({pb.format_age(p['age_sec'])} ago) | "
                f"{p['repo_name'] or '-'}@{p['git_branch'] or '-'} | {p['title'] or '(untitled)'}{same_proj}"
            )
            if p["files"] or p.get("intent"):
                print(f"      files: {files} | intent: {p.get('intent') or '-'}")
        return 0
    finally:
        conn.close()


def cmd_broadcast(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        ctx = _cli_current_context(args.repo or "")
        gkey = f"group:{args.group}" if args.group else ctx["group_key"]
        if not gkey:
            print("Error: could not determine git repo or --group. Pass --group <name> or --repo <path>.", file=sys.stderr)
            return 2
        from_cid = args.from_cid or ctx["cid"] or "cli-user"
        from_title = args.title or ""
        if not from_title and from_cid != "cli-user":
            row = conn.execute("SELECT title FROM peers WHERE conversation_id = ?", (from_cid,)).fetchone()
            from_title = (row["title"] if row else "") or pb.fetch_conversation_meta(from_cid).get("title", "")
        tag = (args.tag or "").upper()
        if not tag:
            tag, _ = pb.parse_protocol_tag(args.message, default_tag="FYI")
        files = [f.strip() for f in (args.files or "").split(",") if f.strip()]
        eid = pb.record_event(
            conn,
            bdir,
            group_key=gkey,
            repo_root=ctx["repo_root"],
            repo_name=ctx["repo_name"],
            from_cid=from_cid,
            from_title=from_title,
            to_cid="",
            channel="bus_broadcast",
            tag=tag,
            summary=args.message,
            files=files,
        )
        print(json.dumps({"ok": True, "event_id": eid, "group_key": gkey, "tag": tag}, ensure_ascii=False))
        return 0
    finally:
        conn.close()


def cmd_note(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        ctx = _cli_current_context(args.repo or "")
        to_cid = args.to.strip()
        target_row = conn.execute(
            "SELECT conversation_id, title, group_key, repo_root, repo_name FROM peers WHERE conversation_id = ? OR conversation_id LIKE ?",
            (to_cid, f"{to_cid}%"),
        ).fetchone()
        target_title = ""
        if target_row:
            to_cid = target_row["conversation_id"]
            target_title = target_row["title"] or ""
        gkey = ctx["group_key"] or (target_row["group_key"] if target_row else "")
        repo_root = ctx["repo_root"] or (target_row["repo_root"] if target_row else "")
        repo_name = ctx["repo_name"] or (target_row["repo_name"] if target_row else "")
        from_cid = args.from_cid or ctx["cid"] or "cli-user"
        row = conn.execute("SELECT title FROM peers WHERE conversation_id = ?", (from_cid,)).fetchone()
        from_title = (row["title"] if row else "") or ("User" if from_cid == "cli-user" else "")
        tag = (args.tag or "").upper()
        if not tag:
            tag, _ = pb.parse_protocol_tag(args.message, default_tag="FYI")
        eid = pb.record_event(
            conn,
            bdir,
            group_key=gkey,
            repo_root=repo_root,
            repo_name=repo_name,
            from_cid=from_cid,
            from_title=from_title,
            to_cid=to_cid,
            channel="bus_note",
            tag=tag,
            summary=args.message,
        )
        if args.unlock and from_cid and to_cid:
            pb.record_negotiation(
                conn,
                repo_root=repo_root or "*",
                rel_path="*",
                from_cid=from_cid,
                to_cid=to_cid,
                kind="bus_note",
                note=args.message[:160],
            )
        notified = False
        if getattr(args, "notify", False):
            if not target_title:
                target_title = pb.fetch_conversation_meta(to_cid).get("title", "")
            scope_label = repo_name or (gkey.replace("group:", "") if gkey.startswith("group:") else "workspace")
            notified = wake.send_macos_notification(
                title=f"Peer Collab → {target_title or pb.short_cid(to_cid)}",
                subtitle=f"{scope_label} · {pb.short_cid(to_cid)}",
                body=args.message,
            )
        payload = {"ok": True, "event_id": eid, "to_cid": to_cid, "tag": tag}
        if getattr(args, "notify", False):
            payload["notified"] = notified
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    finally:
        conn.close()


def cmd_wake(args: argparse.Namespace) -> int:
    res = wake.wake_peer(
        to_cid=args.to,
        message=args.message,
        tag=args.tag,
        from_cid=args.from_cid,
        repo=args.repo,
        unlock=bool(args.unlock),
        timeout_sec=float(args.timeout),
        notify=bool(args.notify),
        allow_archived=bool(args.allow_archived),
        force_relay=bool(args.force_relay),
        keep_on_error=bool(args.keep_on_error),
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        print(f"Error [{res.get('code', 'WAKE_FAILED')}]: {res.get('error', 'wake failed')}", file=sys.stderr)
        cands = res.get("candidates") or []
        if cands:
            print("Active unarchived candidates:", file=sys.stderr)
            for c in cands:
                print(
                    f"  - {c['conversation_id']} ({c['title']}) [{c['status']}, {c.get('repo_name') or '-'}]",
                    file=sys.stderr,
                )
        return 1

    mode = res.get("mode", "")
    to_cid = res.get("to_cid", "")
    if res.get("dry_run"):
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if mode == "same_project_direct":
        print(
            f"[Peer Collab Wake · Tier 0 Same-Project] Target {to_cid} shares projectId {res.get('project_id')}; "
            f'no relay needed. Call native send_message(Recipient="{to_cid}", Message=...) directly.'
        )
    elif mode == "fastpath_running_note":
        print(
            f"[Peer Collab Wake · Tier 1 Running Fastpath] Target {to_cid} is RUN_STATE_RUNNING; "
            f"queued high-priority bus_note (#{res.get('event_id')}) for next PreInvocation step (0 relay chats)."
        )
    elif mode == "wake_relay":
        print(
            f"[Peer Collab Wake · Tier 3 Delivered] Woke {to_cid} via ephemeral flash relay "
            f"{pb.short_cid(res.get('relay_cid', ''))} (cleanup={res.get('cleanup')}, event=#{res.get('event_id')})."
        )
    else:
        warn = f" ({res.get('warning')})" if res.get("warning") else ""
        print(
            f"[Peer Collab Wake · Fallback {mode}] Stored durable bus_note (#{res.get('event_id')}) "
            f"for {to_cid}{warn}."
        )
    return 0


def cmd_ack(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        ctx = _cli_current_context(args.repo or "")
        my_cid = args.from_cid or ctx["cid"]
        if not my_cid:
            print(
                "Error: no active session ID found (set PEER_COLLAB_SESSION_ID / ANTIGRAVITY_CONVERSATION_ID or pass --from-cid).",
                file=sys.stderr,
            )
            return 2
        peer_arg = args.peer.strip()
        prow = conn.execute(
            "SELECT conversation_id, repo_root, repo_name, group_key FROM peers WHERE conversation_id = ? OR conversation_id LIKE ?",
            (peer_arg, f"{peer_arg}%"),
        ).fetchone()
        peer_cid = prow["conversation_id"] if prow else peer_arg
        repo_root = ctx["repo_root"] or (prow["repo_root"] if prow else "*")
        rel = pb.rel_path_in_repo(args.file, ctx["checkout_root"], repo_root) if args.file else "*"
        pb.record_negotiation(
            conn,
            repo_root=repo_root,
            rel_path=rel,
            from_cid=my_cid,
            to_cid=peer_cid,
            kind="acked",
            note=args.note or "explicit ack",
            ttl_sec=float(args.ttl),
        )
        pb.record_event(
            conn,
            bdir,
            group_key=ctx["group_key"] or (prow["group_key"] if prow else ""),
            repo_root=repo_root,
            repo_name=ctx["repo_name"] or (prow["repo_name"] if prow else ""),
            from_cid=my_cid,
            to_cid=peer_cid,
            channel="auto_negotiate",
            tag="ACK",
            summary=args.note or f"Confirmed shared-file boundary on {rel}",
            files=[rel] if rel != "*" else [],
        )
        print(json.dumps({"ok": True, "from_cid": my_cid, "peer_cid": peer_cid, "rel_path": rel}, ensure_ascii=False))
        return 0
    finally:
        conn.close()


def cmd_feed(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        ctx = _cli_current_context(args.repo or "")
        gkey = "" if args.all else (f"group:{args.group}" if args.group else ctx["group_key"])
        if gkey:
            rows = conn.execute(
                "SELECT * FROM events WHERE group_key = ? ORDER BY id DESC LIMIT ?",
                (gkey, args.limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (args.limit,),
            ).fetchall()
        items = [dict(r) for r in reversed(rows)]
        if args.json:
            print(json.dumps({"group_key": gkey, "events": items}, indent=2, ensure_ascii=False))
            return 0
        if not items:
            print("No peer-collab events yet.")
            return 0
        for ev in items:
            scope = ev["to_cid"][:8] if ev["to_cid"] else (ev["group_key"].replace("group:", "") or ev["repo_name"] or "global")
            title = f"({ev['from_title'][:28]})" if ev.get("from_title") else ""
            print(f"#{ev['id']} {ev['ts'][11:19]}Z [{ev['tag']}|{ev['channel']}] {pb.short_cid(ev['from_cid'])}{title} -> {scope}: {ev['summary']}")
        return 0
    finally:
        conn.close()


def cmd_groups(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    groups = pb.ensure_groups_file(bdir)
    changed = False
    if args.set:
        name, raw_members = args.set
        members = [m.strip() for m in raw_members.split(",") if m.strip()]
        groups[name.strip()] = members
        changed = True
    if getattr(args, "remove", ""):
        removed = args.remove.strip()
        if removed in groups:
            del groups[removed]
            changed = True
    if changed:
        pb.save_groups_file(bdir, groups)
    print(json.dumps({"path": str(bdir / "groups.json"), "groups": groups}, indent=2, ensure_ascii=False))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    bdir = pb.resolve_bus_dir()
    conn = pb.open_db(bdir)
    try:
        pruned = pb.prune_stale_data(
            conn,
            bdir,
            event_days=float(args.event_days),
            touch_hours=float(args.touch_hours),
            peer_days=float(args.peer_days),
        )
        if args.json:
            print(json.dumps({"ok": True, "bus_dir": str(bdir), "pruned": pruned}, indent=2, ensure_ascii=False))
        else:
            print(
                f"Pruned peer-collab bus ({bdir}): "
                f"events={pruned['events']}, file_touches={pruned['file_touches']}, "
                f"negotiations={pruned['negotiations']}, peers={pruned['peers']}"
            )
        return 0
    finally:
        conn.close()


def cmd_doctor(_args: argparse.Namespace) -> int:
    bdir, source = pb.resolve_bus_dir_with_source()
    amh_detected = (Path.home() / ".ai-memory" / "peer-bus").is_dir()
    conn = pb.open_db(bdir)
    try:
        groups = pb.ensure_groups_file(bdir)
        counts = {
            "peers": conn.execute("SELECT COUNT(*) FROM peers").fetchone()[0],
            "active_working_peers": conn.execute(
                "SELECT COUNT(*) FROM peers WHERE status = 'working' AND last_heartbeat >= ?",
                (time.time() - pb.ACTIVE_WORKING_TTL_SEC,),
            ).fetchone()[0],
            "file_touches": conn.execute("SELECT COUNT(*) FROM file_touches").fetchone()[0],
            "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        }
        print(
            json.dumps(
                {
                    "ok": True,
                    "version": __version__,
                    "bus_dir": str(bdir),
                    "bus_dir_source": source,
                    "amh_detected": amh_detected,
                    "db_exists": (bdir / "bus.sqlite").is_file(),
                    "schema_version": pb.SCHEMA_VERSION,
                    "groups": groups,
                    "counts": counts,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        conn.close()


def cmd_hook(args: argparse.Namespace) -> int:
    forwarded: list[str] = []
    if args.event:
        forwarded.extend(["--event", args.event])
    if args.harness == "antigravity":
        return agy_adapter.main(forwarded)
    if args.harness == "claude-code":
        return cc_adapter.main(forwarded)
    print(f"Unsupported harness: {args.harness}", file=sys.stderr)
    return 2


def main(argv: Optional[list[str]] = None) -> int:
    prog = Path(sys.argv[0]).name if sys.argv else "peer-collab"
    if prog not in ("peer-collab", "peer-bus"):
        prog = "peer-collab"
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Zero-dependency SQLite coordination bus for concurrent AI coding sessions",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_roster = sub.add_parser("roster", help="List active sibling sessions in this project/group")
    p_roster.add_argument("--repo", default="")
    p_roster.add_argument("--group", default="")
    p_roster.add_argument("--all", action="store_true")
    p_roster.add_argument("--include-self", action="store_true")
    p_roster.add_argument("--include-subagents", action="store_true", help="Include untitled subagent rows without files or intent")
    p_roster.add_argument("--hours", type=float, default=24.0)
    p_roster.add_argument("--json", action="store_true")
    p_roster.set_defaults(func=cmd_roster)

    p_bc = sub.add_parser("broadcast", help="Post a non-waking broadcast to the current project group")
    p_bc.add_argument("message")
    p_bc.add_argument("--tag", default="")
    p_bc.add_argument("--group", default="")
    p_bc.add_argument("--repo", default="")
    p_bc.add_argument("--files", default="")
    p_bc.add_argument("--from-cid", default="")
    p_bc.add_argument("--title", default="")
    p_bc.set_defaults(func=cmd_broadcast)

    p_note = sub.add_parser("note", help="Leave a non-waking async note for a specific sibling session")
    p_note.add_argument("--to", required=True, help="Recipient session/conversation ID (full or 8-char prefix)")
    p_note.add_argument("message")
    p_note.add_argument("--tag", default="")
    p_note.add_argument("--repo", default="")
    p_note.add_argument("--from-cid", default="")
    p_note.add_argument("--unlock", action="store_true", help="Also mark shared-file negotiation unlocked for this peer")
    p_note.add_argument("--notify", action="store_true", help="Send a lightweight macOS notification")
    p_note.set_defaults(func=cmd_note)

    p_wake = sub.add_parser(
        "wake",
        help="Wake an IDLE cross-project Antigravity session via 4-tier routing and self-deleting relay",
    )
    p_wake.add_argument("--to", required=True, help="Recipient conversation ID (full UUID or prefix)")
    p_wake.add_argument("message")
    p_wake.add_argument("--tag", default="")
    p_wake.add_argument("--from-cid", default="")
    p_wake.add_argument("--repo", default="")
    p_wake.add_argument("--unlock", action="store_true", help="Also unlock shared-file negotiation with target")
    p_wake.add_argument("--timeout", type=float, default=wake.DEFAULT_WAKE_TIMEOUT_SEC)
    p_wake.add_argument("--notify", action="store_true", help="Also send a lightweight macOS notification")
    p_wake.add_argument("--allow-archived", action="store_true", help="Allow waking an archived target conversation")
    p_wake.add_argument("--force-relay", action="store_true", help="Bypass RUNNING fastpath and 60s wake cooldown")
    p_wake.add_argument("--keep-on-error", action="store_true", help="Skip DeleteConversation if delivery fails")
    p_wake.add_argument("--dry-run", action="store_true", help="Run preflight routing checks without creating a relay")
    p_wake.add_argument("--json", action="store_true", help="Output structured JSON result")
    p_wake.set_defaults(func=cmd_wake)

    p_ack = sub.add_parser("ack", help="Record explicit negotiation ack to unlock a shared file edit")
    p_ack.add_argument("--peer", required=True)
    p_ack.add_argument("--file", default="")
    p_ack.add_argument("--note", default="")
    p_ack.add_argument("--repo", default="")
    p_ack.add_argument("--from-cid", default="")
    p_ack.add_argument("--ttl", type=float, default=pb.NEGOTIATION_TTL_SEC)
    p_ack.set_defaults(func=cmd_ack)

    p_feed = sub.add_parser("feed", help="Show recent peer exchanges and broadcasts")
    p_feed.add_argument("--repo", default="")
    p_feed.add_argument("--group", default="")
    p_feed.add_argument("--all", action="store_true")
    p_feed.add_argument("--limit", type=int, default=30)
    p_feed.add_argument("--json", action="store_true")
    p_feed.set_defaults(func=cmd_feed)

    p_grp = sub.add_parser("groups", help="Show or update cross-repo project groups")
    p_grp.add_argument("--set", nargs=2, metavar=("GROUP_NAME", "REPO1,REPO2"))
    p_grp.add_argument("--remove", default="", metavar="GROUP_NAME")
    p_grp.set_defaults(func=cmd_groups)

    p_prune = sub.add_parser("prune", help="Prune expired negotiations, stale touches, old events, and stale peers")
    p_prune.add_argument("--event-days", type=float, default=7.0)
    p_prune.add_argument("--touch-hours", type=float, default=24.0)
    p_prune.add_argument("--peer-days", type=float, default=14.0)
    p_prune.add_argument("--json", action="store_true")
    p_prune.set_defaults(func=cmd_prune)

    p_doc = sub.add_parser("doctor", help="Check peer-collab SQLite health, bus path resolution, and counts")
    p_doc.set_defaults(func=cmd_doctor)

    p_hook = sub.add_parser("hook", help="Run a lifecycle hook adapter reading JSON from stdin")
    p_hook.add_argument("--harness", choices=("antigravity", "claude-code"), required=True)
    p_hook.add_argument("--event", default="", help="Lifecycle event name (optional for claude-code when hook_event_name is in stdin)")
    p_hook.set_defaults(func=cmd_hook)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
