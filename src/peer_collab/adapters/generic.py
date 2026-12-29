"""Generic CLI / custom-agent helper wrappers for non-hook harnesses (Codex, Cursor, Windsurf, scripts)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .. import events as ev


def check_file_before_edit(
    *,
    session_id: str,
    target_file: str,
    cwd: str = "",
    bus_dir: Optional[Path] = None,
) -> dict[str, str]:
    """Programmatic pre-edit check for custom agent loops or git/editor integrations."""
    ctx = ev.HookContext(
        harness="generic",
        session_id=session_id,
        cwd=cwd or str(Path(target_file).parent),
        tool_kind="edit",
        target_file=target_file,
        supports_send_message=False,
    )
    res = ev.on_pre_edit(ctx, bus_dir=bus_dir, query_ls=False)
    return {
        "decision": str(res.get("decision", "allow")),
        "reason": str(res.get("reason", "")),
    }
