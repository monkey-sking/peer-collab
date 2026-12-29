"""Lightweight English-default UI/guard text helpers (optional PEER_COLLAB_LANG=zh)."""
from __future__ import annotations

import os


def current_lang() -> str:
    raw = os.environ.get("PEER_COLLAB_LANG", "").strip().lower()
    if raw.startswith("zh"):
        return "zh"
    return "en"


def session_start_user_markdown(scope: str, sibling_count: int, working_count: int, unread_count: int) -> str:
    if current_lang() == "zh":
        bits = []
        if sibling_count:
            bits.append(f"{sibling_count} 个同行对话（{working_count} 运行中）")
        if unread_count:
            bits.append(f"{unread_count} 条近期广播")
        return f"> 🤝 **Peer Collab ({scope})**：已接入 · " + " · ".join(bits)

    bits = []
    if sibling_count:
        plural = "s" if sibling_count != 1 else ""
        bits.append(f"{sibling_count} active peer{plural} ({working_count} running)")
    if unread_count:
        plural = "s" if unread_count != 1 else ""
        bits.append(f"{unread_count} recent update{plural}")
    return f"> 🤝 **Peer Collab ({scope})**: connected · " + " · ".join(bits)


def turn_sync_user_markdown(
    scope: str,
    *,
    head_short: str,
    event_highlights: list[str],
    total_unread: int,
    sibling_count: int,
) -> str:
    if current_lang() == "zh":
        highlights: list[str] = []
        if head_short:
            highlights.append(f"`HEAD` 推进至 `{head_short}`")
        highlights.extend(event_highlights)
        if not highlights and sibling_count:
            highlights.append(f"发现 {sibling_count} 个同项目活跃对话")
        more = f" 等 {total_unread} 条" if total_unread > 2 else ""
        return f"> 🤝 **Peer Collab ({scope})**：" + " · ".join(highlights) + more

    highlights = []
    if head_short:
        highlights.append(f"`HEAD` advanced to `{head_short}`")
    highlights.extend(event_highlights)
    if not highlights and sibling_count:
        plural = "s" if sibling_count != 1 else ""
        highlights.append(f"{sibling_count} active sibling session{plural}")
    more = f" (+{total_unread - 2} more)" if total_unread > 2 else ""
    return f"> 🤝 **Peer Collab ({scope})**: " + " · ".join(highlights) + more


def pre_edit_deny_reason(
    *,
    rel_path: str,
    age_str: str,
    peer_cid: str,
    peer_short: str,
    peer_title: str,
    same_project_send_message: bool,
    supports_send_message: bool,
    my_proj: str,
    peer_proj: str,
    cli_name: str = "peer-collab",
) -> str:
    if current_lang() == "zh":
        if supports_send_message and same_project_send_message:
            action_hint = (
                f'请先用 `send_message(Recipient="{peer_cid}", Message="[NEGOTIATE] 我准备修改 `{rel_path}`（说明你的改动范围），请确认是否冲突或分工。")` 与对方协商；'
                f"发出 `send_message` 后本次编辑护栏会自动解锁（如已当面确认也可执行 `{cli_name} ack --peer {peer_short} --file {rel_path}`）。"
            )
        elif supports_send_message:
            action_hint = (
                f"当前对话与对方处于不同项目上下文（`{my_proj or 'unknown'}` vs `{peer_proj or 'unknown'}`），原生 `send_message` 跨项目受限。"
                f'请先通过 `{cli_name} note --to {peer_short} --unlock "[NEGOTIATE] 我将修改 {rel_path}（说明范围）"` 留协调便签（或先征得用户同意），再继续编辑。'
            )
        else:
            action_hint = (
                f'请先通过 `{cli_name} note --to {peer_short} --unlock "[NEGOTIATE] 我将修改 {rel_path}（说明范围）"` 留协调便签'
                f"（或运行 `{cli_name} ack --peer {peer_short} --file {rel_path}` 解锁），确认不冲突后再继续编辑。"
            )
        return (
            f"[Peer Collab 写前协商拦截] `{rel_path}` 在 {age_str} 前刚被同目录运行中的对话 "
            f"`{peer_cid}`（{peer_title}）修改。\n{action_hint}"
        )

    if supports_send_message and same_project_send_message:
        action_hint = (
            f'Negotiate first via `send_message(Recipient="{peer_cid}", Message="[NEGOTIATE] Planning to edit `{rel_path}` (describe scope); please confirm boundaries.")`. '
            f"Sending that message auto-unlocks this guard for 30m (or run `{cli_name} ack --peer {peer_short} --file {rel_path}` if already coordinated)."
        )
    elif supports_send_message:
        action_hint = (
            f"Different project contexts (`{my_proj or 'unknown'}` vs `{peer_proj or 'unknown'}`), where native `send_message` cannot cross projects. "
            f'Leave an async coordination note with `{cli_name} note --to {peer_short} --unlock "[NEGOTIATE] Editing {rel_path} (scope)"` (or confirm with the user) before retrying.'
        )
    else:
        action_hint = (
            f'Leave a coordination note with `{cli_name} note --to {peer_short} --unlock "[NEGOTIATE] Editing {rel_path} (scope)"` '
            f"(or run `{cli_name} ack --peer {peer_short} --file {rel_path}` once boundaries are confirmed) before retrying."
        )
    return (
        f"[Peer Collab Pre-Edit Guard] `{rel_path}` was modified {age_str} ago by an active sibling session "
        f"`{peer_cid}` ({peer_title}) in the same checkout.\n{action_hint}"
    )
