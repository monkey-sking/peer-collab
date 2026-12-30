"""Core SQLite WAL coordination bus for concurrent AI coding sessions.

Zero external dependencies (Python 3.9+ stdlib + sqlite3 WAL).

Bus directory resolution order:
  1. Explicit `bus_dir` argument
  2. `PEER_BUS_DIR` environment variable
  3. Optional `~/.peer-collab/config.json` (`{"bus_dir": "..."}`)
  4. Auto-detected AI Memory Hub (`~/.ai-memory/peer-bus/` when directory exists)
  5. Standalone default (`~/.peer-collab/`)

Shared state layout (Schema v2 — 100% compatible with AI Memory Hub Dashboard):
  - bus.sqlite          : peers roster, file_touches, negotiations, events
  - groups.json         : optional cross-repo project group bindings
  - logs/YYYY-MM-DD.md  : human-readable daily peer exchange log
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Optional
import urllib.request


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


DEFAULT_STANDALONE_DIR = Path.home() / ".peer-collab"
DEFAULT_AMH_BUS_DIR = Path.home() / ".ai-memory" / "peer-bus"
SCHEMA_VERSION = 2

ACTIVE_WORKING_TTL_SEC = _env_float("PEER_BUS_WORKING_TTL_SEC", 300.0)          # 5 min: working peer / hot touch
IDLE_DIRTY_TTL_SEC = _env_float("PEER_BUS_IDLE_DIRTY_TTL_SEC", 2 * 3600.0)      # 2 hr: idle peer dirty file touch
SESSION_ROSTER_TTL_SEC = _env_float("PEER_BUS_SESSION_ROSTER_TTL_SEC", 1800.0)  # 30 min: prompt auto-injection roster
ROSTER_VISIBLE_TTL_SEC = _env_float("PEER_BUS_ROSTER_TTL_SEC", 24 * 3600.0)     # 24 hr: CLI / dashboard roster window
NEGOTIATION_TTL_SEC = _env_float("PEER_BUS_NEGOTIATION_TTL_SEC", 1800.0)        # 30 min: negotiation unlock window

DIRECT_NOTE_WINDOW_SEC = _env_float("PEER_BUS_DIRECT_TTL_SEC", 12 * 3600.0)     # 12 hr: directed to_cid notes
BROADCAST_FRESH_WINDOW_SEC = _env_float("PEER_BUS_BROADCAST_TTL_SEC", 2 * 3600.0)  # 2 hr: group broadcasts
SESSION_START_WINDOW_SEC = _env_float("PEER_BUS_SESSION_START_TTL_SEC", 3600.0) # 1 hr: SessionStart broadcasts
EVENT_DEFAULT_WINDOW_SEC = DIRECT_NOTE_WINDOW_SEC
AUTO_PRUNE_INTERVAL_SEC = _env_float("PEER_BUS_PRUNE_INTERVAL_SEC", 6 * 3600.0) # 6 hr: throttled Stop pruning
CONVERSATION_API_TIMEOUT_SEC = 0.35

DEFAULT_GROUPS: dict[str, list[str]] = {}

PROTOCOL_TAG_RE = re.compile(
    r"^\s*\[(?P<tag>FYI|ASK|NEGOTIATE|HANDOFF|DONE|ACK|REPLY|COMMIT|CONFLICT|SYNC)"
    r"(?:\|(?P<flag>NO_REPLY|EXPECT_REPLY))?\]",
    re.I,
)
INCOMING_PEER_MSG_RE = re.compile(
    r"\[Message\]\s+timestamp=(?P<ts>\S+)\s+sender=(?P<sender>[0-9a-f-]{8,})\s+priority=\S+\s+content=(?P<content>.*)",
    re.S,
)

_SINGLE_CHAR_ESCAPES: dict[str, int] = {
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    '"': 0x22,
    "'": 0x27,
    "\\": 0x5C,
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "v": 0x0B,
    "?": 0x3F,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS peers (
    conversation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    group_key TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    git_branch TEXT NOT NULL DEFAULT '',
    base_head TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    intent TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'working',
    transcript_path TEXT NOT NULL DEFAULT '',
    transcript_offset INTEGER NOT NULL DEFAULT 0,
    last_seen_event_id INTEGER NOT NULL DEFAULT 0,
    last_heartbeat REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS file_touches (
    repo_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    touched_at REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_root, rel_path, conversation_id)
);

CREATE TABLE IF NOT EXISTS negotiations (
    repo_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    from_cid TEXT NOT NULL,
    to_cid TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'sent_message',
    note TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_root, rel_path, from_cid, to_cid)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    epoch REAL NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    repo_name TEXT NOT NULL DEFAULT '',
    from_cid TEXT NOT NULL DEFAULT '',
    from_title TEXT NOT NULL DEFAULT '',
    to_cid TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'bus_broadcast',
    tag TEXT NOT NULL DEFAULT 'FYI',
    summary TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    dedup_key TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_peers_group ON peers(group_key, last_heartbeat DESC);
CREATE INDEX IF NOT EXISTS idx_touches_lookup ON file_touches(repo_root, rel_path, touched_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_group ON events(group_key, id DESC);
CREATE INDEX IF NOT EXISTS idx_events_to ON events(to_cid, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedup ON events(dedup_key) WHERE dedup_key != '';
"""


def utc_now_iso(now: Optional[float] = None) -> str:
    t = time.gmtime(now if now is not None else time.time())
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", t)


def local_day_str(now: Optional[float] = None) -> str:
    t = time.localtime(now if now is not None else time.time())
    return time.strftime("%Y-%m-%d", t)


def local_hms_str(now: Optional[float] = None) -> str:
    t = time.localtime(now if now is not None else time.time())
    return time.strftime("%H:%M:%S", t)


def short_cid(cid: str) -> str:
    s = (cid or "").strip()
    return s[:8] if len(s) >= 8 else (s or "unknown")


def detect_current_session_id() -> str:
    """Resolve current session/conversation ID across Antigravity, Claude Code, and generic CLI."""
    for env_key in (
        "PEER_COLLAB_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "CLAUDE_CODE_SESSION_ID",
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return ""


def _read_config_bus_dir(home_dir: Path) -> Optional[Path]:
    cfg_path = home_dir / ".peer-collab" / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = str(loaded.get("bus_dir") or "").strip()
            if raw:
                return Path(raw).expanduser()
    except Exception:
        return None
    return None


def resolve_bus_dir_with_source(
    bus_dir: Optional[Path] = None,
    *,
    home: Optional[Path] = None,
) -> tuple[Path, str]:
    """Resolve the active peer-bus directory and return `(path, source)`."""
    if bus_dir is not None:
        return Path(bus_dir), "arg"
    env_dir = os.environ.get("PEER_BUS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser(), "env"
    home_dir = Path(home) if home is not None else Path.home()
    cfg_dir = _read_config_bus_dir(home_dir)
    if cfg_dir is not None:
        return cfg_dir, "config"
    amh_dir = home_dir / ".ai-memory" / "peer-bus"
    if amh_dir.is_dir():
        return amh_dir, "amh_auto"
    return home_dir / ".peer-collab", "standalone"


def resolve_bus_dir(bus_dir: Optional[Path] = None, *, home: Optional[Path] = None) -> Path:
    path, _source = resolve_bus_dir_with_source(bus_dir, home=home)
    return path


def bus_dir_from_env(bus_dir: Optional[Path] = None) -> Path:
    """Backward-compatible alias for `resolve_bus_dir`."""
    return resolve_bus_dir(bus_dir)


def ensure_groups_file(bdir: Path) -> dict[str, list[str]]:
    bdir.mkdir(parents=True, exist_ok=True)
    gpath = bdir / "groups.json"
    if not gpath.exists():
        payload = {"groups": DEFAULT_GROUPS}
        try:
            tmp = bdir / f".groups.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, gpath)
        except OSError:
            return dict(DEFAULT_GROUPS)
        return dict(DEFAULT_GROUPS)
    try:
        loaded = json.loads(gpath.read_text(encoding="utf-8"))
        raw_groups = loaded.get("groups", loaded) if isinstance(loaded, dict) else {}
        out: dict[str, list[str]] = {}
        if isinstance(raw_groups, dict):
            for k, v in raw_groups.items():
                if isinstance(v, list):
                    out[str(k)] = [str(x).strip() for x in v if str(x).strip()]
        return out
    except Exception:
        return dict(DEFAULT_GROUPS)


def save_groups_file(bdir: Path, groups: dict[str, list[str]]) -> Path:
    bdir.mkdir(parents=True, exist_ok=True)
    gpath = bdir / "groups.json"
    tmp = bdir / f".groups.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({"groups": groups}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, gpath)
    return gpath


def open_db(bus_dir: Optional[Path] = None) -> sqlite3.Connection:
    bdir = resolve_bus_dir(bus_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    db_path = bdir / "bus.sqlite"
    conn = sqlite3.connect(str(db_path), timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    ver_row = conn.execute("PRAGMA user_version;").fetchone()
    user_ver = int(ver_row[0]) if ver_row else 0
    if user_ver < SCHEMA_VERSION:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.commit()
    return conn


def resolve_git_context(start_path: str) -> dict[str, str]:
    """Fast filesystem walk to resolve canonical main repo root, checkout root, branch, and HEAD.

    Handles both normal checkouts (.git directory) and linked git worktrees (.git file).
    """
    if not start_path:
        return {"repo_root": "", "repo_name": "", "checkout_root": "", "git_branch": "", "head": ""}
    try:
        p = Path(start_path).expanduser().resolve()
    except OSError:
        p = Path(start_path).expanduser()
    cur = p if p.is_dir() else p.parent

    git_entry: Optional[Path] = None
    checkout_root: Optional[Path] = None
    for candidate in (cur, *cur.parents):
        probe = candidate / ".git"
        if probe.exists():
            git_entry = probe
            checkout_root = candidate
            break
    if git_entry is None or checkout_root is None:
        return {"repo_root": "", "repo_name": "", "checkout_root": str(cur), "git_branch": "", "head": ""}

    git_dir: Optional[Path] = None
    common_dir: Optional[Path] = None
    if git_entry.is_dir():
        git_dir = git_entry
        common_dir = git_entry
    elif git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            m = re.match(r"gitdir:\s*(.+)$", text)
            if m:
                raw_gd = Path(m.group(1).strip())
                git_dir = raw_gd if raw_gd.is_absolute() else (checkout_root / raw_gd).resolve()
                commondir_file = git_dir / "commondir"
                if commondir_file.is_file():
                    rel_cd = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    common_dir = (git_dir / rel_cd).resolve()
                else:
                    common_dir = git_dir
        except OSError:
            pass

    repo_root_path = common_dir.parent if (common_dir and common_dir.name == ".git") else checkout_root
    repo_root = str(repo_root_path)
    repo_name = repo_root_path.name

    branch = ""
    head_sha = ""
    if git_dir is not None:
        try:
            head_raw = (git_dir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
            if head_raw.startswith("ref:"):
                ref = head_raw.split(":", 1)[1].strip()
                branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
                ref_file = (common_dir or git_dir) / ref
                if ref_file.is_file():
                    head_sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()[:12]
                else:
                    packed = (common_dir or git_dir) / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if not line or line.startswith("#") or line.startswith("^"):
                                continue
                            parts = line.split(" ", 1)
                            if len(parts) == 2 and parts[1].strip() == ref:
                                head_sha = parts[0].strip()[:12]
                                break
            else:
                branch = "detached"
                head_sha = head_raw[:12]
        except OSError:
            pass

    return {
        "repo_root": repo_root,
        "repo_name": repo_name,
        "checkout_root": str(checkout_root),
        "git_branch": branch,
        "head": head_sha,
    }


def resolve_group_key(repo_root: str, repo_name: str, bus_dir: Optional[Path] = None) -> str:
    if not repo_root and not repo_name:
        return ""
    bdir = resolve_bus_dir(bus_dir)
    groups = ensure_groups_file(bdir)
    low_name = (repo_name or "").lower()
    low_root = (repo_root or "").lower()
    for gname, members in groups.items():
        for member in members:
            ml = member.lower()
            if ml == low_name or (low_root and low_root.endswith("/" + ml)):
                return f"group:{gname}"
    if repo_root:
        return f"repo:{repo_root}"
    return f"repo:{repo_name}"


def rel_path_in_repo(file_path: str, checkout_root: str, repo_root: str) -> str:
    if not file_path:
        return ""
    try:
        fp = Path(file_path).expanduser().resolve()
    except OSError:
        fp = Path(file_path).expanduser()
    for base_str in (checkout_root, repo_root):
        if not base_str:
            continue
        try:
            base = Path(base_str).expanduser().resolve()
            return str(fp.relative_to(base))
        except Exception:
            continue
    return str(fp)


def is_non_project_scratch(file_path: str) -> bool:
    """Return True for agent internal state dirs and non-repo OS temp files."""
    if not file_path:
        return True
    norm = file_path.replace("\\", "/")
    if "/.gemini/" in norm or "/.ai-memory/" in norm or "/.peer-collab/" in norm:
        return True
    if any(seg in norm for seg in ("/.claude/projects/", "/.claude/todos/", "/.claude/plans/")):
        return True
    if norm.startswith("/tmp/") or norm.startswith("/private/tmp/"):
        # Allow real git repositories located under /tmp (common on Linux and CI)
        return not bool(resolve_git_context(file_path).get("repo_root"))
    return False


def _unescape_pbtxt_string(raw: str) -> str:
    """Decode C/protobuf TextFormat string escapes (octal, hex, unicode, standard) as UTF-8."""
    if not raw or "\\" not in raw:
        return raw or ""
    buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\" or i + 1 >= n:
            buf.extend(ch.encode("utf-8"))
            i += 1
            continue

        nxt = raw[i + 1]
        if "0" <= nxt <= "7":
            max_digits = 3 if nxt <= "3" else 2
            j = i + 2
            while j < n and (j - (i + 1)) < max_digits and ("0" <= raw[j] <= "7"):
                j += 1
            buf.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
            continue

        if nxt in ("x", "X") and i + 2 < n:
            j = i + 2
            while j < n and (j - (i + 2)) < 2 and raw[j] in "0123456789abcdefABCDEF":
                j += 1
            if j > i + 2:
                buf.append(int(raw[i + 2 : j], 16) & 0xFF)
                i = j
                continue

        if nxt == "u" and i + 6 <= n and all(c in "0123456789abcdefABCDEF" for c in raw[i + 2 : i + 6]):
            cp = int(raw[i + 2 : i + 6], 16)
            buf.extend(chr(cp).encode("utf-8", errors="replace"))
            i += 6
            continue
        if nxt == "U" and i + 10 <= n and all(c in "0123456789abcdefABCDEF" for c in raw[i + 2 : i + 10]):
            cp = int(raw[i + 2 : i + 10], 16)
            if cp <= 0x10FFFF:
                buf.extend(chr(cp).encode("utf-8", errors="replace"))
                i += 10
                continue

        if nxt in _SINGLE_CHAR_ESCAPES:
            buf.append(_SINGLE_CHAR_ESCAPES[nxt])
            i += 2
            continue

        buf.extend(nxt.encode("utf-8"))
        i += 2

    return bytes(buf).decode("utf-8", errors="replace")


def _read_local_conversation_meta(conversation_id: str) -> dict[str, str]:
    """Read-only fallback for Antigravity local state when LS env vars are unset."""
    if not conversation_id:
        return {}
    app_data = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(Path.home() / ".gemini" / "antigravity")))
    title = ""
    project_id = ""
    run_state = ""
    archived = "0"

    ann_file = app_data / "annotations" / f"{conversation_id}.pbtxt"
    try:
        if ann_file.is_file():
            raw = ann_file.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'\btitle:\s*"((?:\\.|[^"\\])*)"', raw)
            if m:
                title = _unescape_pbtxt_string(m.group(1)).strip()
            if re.search(r"\barchived:\s*true\b", raw, re.I):
                archived = "1"
    except OSError:
        pass

    db_file = app_data / "conversation_summaries.db"
    conn = None
    try:
        if db_file.is_file():
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=0.3)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT title, project_id, status FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row:
                if not title and row["title"]:
                    title = str(row["title"]).strip()
                if row["project_id"]:
                    project_id = str(row["project_id"]).strip()
                if row["status"]:
                    run_state = str(row["status"]).strip()
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not (title or project_id or run_state or archived == "1"):
        return {}
    return {
        "title": title,
        "project_id": project_id,
        "run_state": run_state,
        "archived": archived,
    }


def fetch_conversation_meta(conversation_id: str) -> dict[str, str]:
    """Best-effort fast lookup via Antigravity ConversationService API with read-only local fallback."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if addr and csrf and conversation_id:
        url = f"http://{addr}/product.v1.ConversationService/GetConversation"
        body = json.dumps({"conversationId": conversation_id}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=CONVERSATION_API_TIMEOUT_SEC) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            conv = data.get("conversation", data) if isinstance(data, dict) else {}
            meta = conv.get("metadata") or {}
            ann = conv.get("annotations") or {}
            st = conv.get("state") or {}
            title = (ann.get("title") or st.get("summary") or "").strip()
            run_state = (st.get("runState") or "").strip()
            return {
                "title": title,
                "project_id": (meta.get("projectId") or "").strip(),
                "run_state": run_state,
                "archived": "1" if ann.get("archived") else "0",
            }
        except Exception:
            pass
    return _read_local_conversation_meta(conversation_id)


def clean_one_line(text: str, limit: int = 180) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def parse_protocol_tag(message: str, default_tag: str = "FYI") -> tuple[str, bool]:
    """Return `(TAG, is_no_reply)` from message prefix like `[NEGOTIATE]` or `[FYI|NO_REPLY]`."""
    m = PROTOCOL_TAG_RE.match(message or "")
    if not m:
        return default_tag, False
    tag = m.group("tag").upper()
    flag = (m.group("flag") or "").upper()
    no_reply = flag == "NO_REPLY" or tag in ("FYI", "DONE", "ACK", "COMMIT")
    return tag, no_reply


def append_daily_log(
    bus_dir: Path,
    *,
    ts_epoch: float,
    group_key: str,
    repo_name: str,
    from_cid: str,
    from_title: str,
    to_cid: str,
    channel: str,
    tag: str,
    summary: str,
    files: Optional[list[str]] = None,
) -> None:
    logs_dir = bus_dir / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        day_file = logs_dir / f"{local_day_str(ts_epoch)}.md"
        header_needed = not day_file.exists() or day_file.stat().st_size == 0
        scope = group_key.replace("group:", "") if group_key.startswith("group:") else (repo_name or "global")
        sender = f"`{short_cid(from_cid)}`" + (f" ({clean_one_line(from_title, 36)})" if from_title else "")
        target = f"→ `{short_cid(to_cid)}`" if to_cid else f"→ **{scope}**"
        file_suffix = ""
        if files:
            shown = ", ".join(f"`{f}`" for f in files[:4])
            if len(files) > 4:
                shown += f" +{len(files) - 4}"
            file_suffix = f" · files: {shown}"
        line = f"- `{local_hms_str(ts_epoch)}` `[{tag}]` ({channel}) {sender} {target}: {clean_one_line(summary, 280)}{file_suffix}\n"
        with day_file.open("a", encoding="utf-8") as fh:
            if header_needed:
                fh.write(f"# Peer Collab Feed — {local_day_str(ts_epoch)}\n\n")
            fh.write(line)
    except OSError:
        pass


def record_event(
    conn: sqlite3.Connection,
    bus_dir: Path,
    *,
    group_key: str,
    repo_root: str = "",
    repo_name: str = "",
    from_cid: str = "",
    from_title: str = "",
    to_cid: str = "",
    channel: str = "bus_broadcast",
    tag: str = "FYI",
    summary: str = "",
    files: Optional[list[str]] = None,
    dedup_key: str = "",
    now: Optional[float] = None,
    write_log: bool = True,
) -> Optional[int]:
    ts_epoch = now if now is not None else time.time()
    ts_iso = utc_now_iso(ts_epoch)
    files_list = [str(f) for f in (files or []) if str(f).strip()]
    clean_summary = clean_one_line(summary, 500)
    try:
        cur = conn.execute(
            """
            INSERT INTO events (
                ts, epoch, group_key, repo_root, repo_name,
                from_cid, from_title, to_cid, channel, tag,
                summary, files_json, dedup_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_iso,
                ts_epoch,
                group_key,
                repo_root,
                repo_name,
                from_cid,
                clean_one_line(from_title, 80),
                to_cid,
                channel,
                tag.upper(),
                clean_summary,
                json.dumps(files_list, ensure_ascii=False),
                dedup_key,
            ),
        )
        conn.commit()
        event_id = cur.lastrowid
    except sqlite3.IntegrityError:
        return None

    if write_log and event_id is not None:
        append_daily_log(
            bus_dir,
            ts_epoch=ts_epoch,
            group_key=group_key,
            repo_name=repo_name,
            from_cid=from_cid,
            from_title=from_title,
            to_cid=to_cid,
            channel=channel,
            tag=tag.upper(),
            summary=clean_summary,
            files=files_list,
        )
    return event_id


def upsert_peer(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    project_id: str = "",
    repo_root: str = "",
    repo_name: str = "",
    group_key: str = "",
    cwd: str = "",
    git_branch: str = "",
    base_head: str = "",
    title: str = "",
    intent: str = "",
    status: str = "working",
    transcript_path: str = "",
    now: Optional[float] = None,
    init_cursor_to_latest: bool = False,
) -> dict[str, Any]:
    ts_epoch = now if now is not None else time.time()
    ts_iso = utc_now_iso(ts_epoch)
    existing = conn.execute(
        "SELECT * FROM peers WHERE conversation_id = ?", (conversation_id,)
    ).fetchone()

    if existing is None:
        init_seen = 0
        if init_cursor_to_latest and group_key:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM events WHERE group_key = ?",
                (group_key,),
            ).fetchone()
            init_seen = int(row["m"]) if row else 0
        conn.execute(
            """
            INSERT INTO peers (
                conversation_id, project_id, repo_root, repo_name, group_key,
                cwd, git_branch, base_head, title, intent, status,
                transcript_path, transcript_offset, last_seen_event_id,
                last_heartbeat, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                conversation_id,
                project_id,
                repo_root,
                repo_name,
                group_key,
                cwd,
                git_branch,
                base_head,
                clean_one_line(title, 90),
                clean_one_line(intent, 160),
                status,
                transcript_path,
                init_seen,
                ts_epoch,
                ts_iso,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE peers SET
                project_id = CASE WHEN ? != '' THEN ? ELSE project_id END,
                repo_root = CASE WHEN ? != '' THEN ? ELSE repo_root END,
                repo_name = CASE WHEN ? != '' THEN ? ELSE repo_name END,
                group_key = CASE WHEN ? != '' THEN ? ELSE group_key END,
                cwd = CASE WHEN ? != '' THEN ? ELSE cwd END,
                git_branch = CASE WHEN ? != '' THEN ? ELSE git_branch END,
                base_head = CASE WHEN ? != '' THEN ? ELSE base_head END,
                title = CASE WHEN ? != '' THEN ? ELSE title END,
                intent = CASE WHEN ? != '' THEN ? ELSE intent END,
                status = CASE WHEN ? != '' THEN ? ELSE status END,
                transcript_path = CASE WHEN ? != '' THEN ? ELSE transcript_path END,
                last_heartbeat = ?,
                updated_at = ?
            WHERE conversation_id = ?
            """,
            (
                project_id, project_id,
                repo_root, repo_root,
                repo_name, repo_name,
                group_key, group_key,
                cwd, cwd,
                git_branch, git_branch,
                base_head, base_head,
                clean_one_line(title, 90), clean_one_line(title, 90),
                clean_one_line(intent, 160), clean_one_line(intent, 160),
                status, status,
                transcript_path, transcript_path,
                ts_epoch,
                ts_iso,
                conversation_id,
            ),
        )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM peers WHERE conversation_id = ?", (conversation_id,)
    ).fetchone()
    return dict(row) if row else {}


def record_file_touch(
    conn: sqlite3.Connection,
    *,
    repo_root: str,
    rel_path: str,
    conversation_id: str,
    cwd: str,
    status: str = "active",
    now: Optional[float] = None,
) -> None:
    if not repo_root or not rel_path or not conversation_id:
        return
    ts_epoch = now if now is not None else time.time()
    conn.execute(
        """
        INSERT INTO file_touches (repo_root, rel_path, conversation_id, cwd, status, touched_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo_root, rel_path, conversation_id) DO UPDATE SET
            cwd = excluded.cwd,
            status = excluded.status,
            touched_at = excluded.touched_at,
            updated_at = excluded.updated_at
        """,
        (repo_root, rel_path, conversation_id, cwd, status, ts_epoch, utc_now_iso(ts_epoch)),
    )
    conn.commit()


def record_negotiation(
    conn: sqlite3.Connection,
    *,
    repo_root: str,
    rel_path: str,
    from_cid: str,
    to_cid: str,
    kind: str = "sent_message",
    note: str = "",
    ttl_sec: float = NEGOTIATION_TTL_SEC,
    now: Optional[float] = None,
) -> None:
    if not from_cid or not to_cid:
        return
    ts_epoch = now if now is not None else time.time()
    conn.execute(
        """
        INSERT INTO negotiations (repo_root, rel_path, from_cid, to_cid, kind, note, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo_root, rel_path, from_cid, to_cid) DO UPDATE SET
            kind = excluded.kind,
            note = excluded.note,
            expires_at = excluded.expires_at,
            created_at = excluded.created_at
        """,
        (
            repo_root or "*",
            rel_path or "*",
            from_cid,
            to_cid,
            kind,
            clean_one_line(note, 200),
            ts_epoch + ttl_sec,
            utc_now_iso(ts_epoch),
        ),
    )
    conn.commit()


def has_active_negotiation(
    conn: sqlite3.Connection,
    *,
    repo_root: str,
    rel_path: str,
    from_cid: str,
    to_cid: str,
    now: Optional[float] = None,
) -> bool:
    ts_epoch = now if now is not None else time.time()
    row = conn.execute(
        """
        SELECT 1 FROM negotiations
        WHERE expires_at > ?
          AND repo_root IN (?, '*')
          AND rel_path IN (?, '*')
          AND (
              (from_cid = ? AND to_cid = ?)
              OR (from_cid = ? AND to_cid = ?)
          )
        LIMIT 1
        """,
        (ts_epoch, repo_root, rel_path, from_cid, to_cid, to_cid, from_cid),
    ).fetchone()
    return row is not None


def _send_message_dedup_key(
    conn: sqlite3.Connection,
    *,
    sender: str,
    recipient: str,
    body: str,
    ts_epoch: float,
) -> str:
    """Shared deterministic dedup key across outgoing tool_calls and incoming SYSTEM_MESSAGE."""
    norm_body = clean_one_line(body, 100)
    bucket = int(ts_epoch // 120)
    cur_key = "sm2:" + hashlib.sha1(
        f"{sender}:{recipient}:{bucket}:{norm_body}".encode("utf-8")
    ).hexdigest()[:20]
    prev_key = "sm2:" + hashlib.sha1(
        f"{sender}:{recipient}:{bucket - 1}:{norm_body}".encode("utf-8")
    ).hexdigest()[:20]
    if conn.execute("SELECT 1 FROM events WHERE dedup_key = ? LIMIT 1", (prev_key,)).fetchone():
        return prev_key
    return cur_key


def _lookup_registered_peer(conn: sqlite3.Connection, cid: str) -> Optional[sqlite3.Row]:
    if not cid:
        return None
    return conn.execute(
        "SELECT title, group_key, repo_root, repo_name FROM peers WHERE conversation_id = ?",
        (cid,),
    ).fetchone()


def _is_bound_peer_row(row: Optional[sqlite3.Row]) -> bool:
    if row is None:
        return False
    return bool((row["repo_root"] or "").strip() or (row["group_key"] or "").strip())


_RELAY_MIRROR_SKIP_TOKENS = (
    "__PEER_COLLAB_WAKE_RELAY__",
    "[PEER_COLLAB_WAKE_RELAY]",
    "[Peer Collab Wakeup Envelope]",
)


def mirror_transcript_peer_messages(
    conn: sqlite3.Connection,
    bus_dir: Path,
    peer_row: dict[str, Any],
    now: Optional[float] = None,
) -> int:
    """Incrementally scan only newly appended bytes of Antigravity transcript.jsonl for send_message exchanges.

    Deduplicates sender/receiver mirroring via shared sm2:<sha1> key, filters out unregistered
    subagent prompts lacking protocol tags, and auto-unlocks shared-file negotiations.
    """
    tpath_str = peer_row.get("transcript_path") or ""
    cid = peer_row.get("conversation_id") or ""
    if not tpath_str or not cid:
        return 0
    tpath = Path(tpath_str)
    if not tpath.is_file():
        return 0
    try:
        size = tpath.stat().st_size
    except OSError:
        return 0
    prev_offset = int(peer_row.get("transcript_offset") or 0)
    if prev_offset > size:
        prev_offset = 0
    if prev_offset == size:
        return 0

    read_start = prev_offset
    if prev_offset == 0 and size > 512 * 1024:
        read_start = size - 512 * 1024

    try:
        with tpath.open("rb") as fh:
            fh.seek(read_start)
            chunk = fh.read()
        new_offset = read_start + len(chunk)
    except OSError:
        return 0

    text = chunk.decode("utf-8", errors="ignore")
    lines = text.splitlines()
    if read_start > prev_offset and lines:
        lines = lines[1:]

    ts_epoch = now if now is not None else time.time()
    group_key = peer_row.get("group_key") or ""
    repo_root = peer_row.get("repo_root") or ""
    repo_name = peer_row.get("repo_name") or ""
    my_title = peer_row.get("title") or ""
    mirrored = 0

    for raw_line in lines:
        if "send_message" not in raw_line and "[Message] timestamp=" not in raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        for call in obj.get("tool_calls") or []:
            if not isinstance(call, dict) or call.get("name") != "send_message":
                continue
            args = call.get("args") or {}
            if not isinstance(args, dict):
                continue
            recipient = str(args.get("Recipient") or "").strip().strip('"')
            msg_raw = str(args.get("Message") or "")
            if msg_raw.startswith('"') and msg_raw.endswith('"'):
                try:
                    msg_raw = json.loads(msg_raw)
                except Exception:
                    pass
            if not recipient or "/" in recipient or recipient == cid:
                continue
            msg_clean = msg_raw.strip()
            if any(tok in msg_clean or tok in raw_line for tok in _RELAY_MIRROR_SKIP_TOKENS):
                continue
            rrow = _lookup_registered_peer(conn, recipient)
            has_tag = bool(PROTOCOL_TAG_RE.match(msg_clean))
            if not (_is_bound_peer_row(rrow) or has_tag):
                continue

            tag, _ = parse_protocol_tag(msg_clean, default_tag="SYNC")
            ev_group = group_key or (rrow["group_key"] if rrow else "")
            ev_repo_root = repo_root or (rrow["repo_root"] if rrow else "")
            ev_repo_name = repo_name or (rrow["repo_name"] if rrow else "")
            dedup = _send_message_dedup_key(
                conn, sender=cid, recipient=recipient, body=msg_clean, ts_epoch=ts_epoch
            )
            eid = record_event(
                conn,
                bus_dir,
                group_key=ev_group,
                repo_root=ev_repo_root,
                repo_name=ev_repo_name,
                from_cid=cid,
                from_title=my_title,
                to_cid=recipient,
                channel="send_message",
                tag=tag,
                summary=msg_clean,
                dedup_key=dedup,
                now=ts_epoch,
            )
            record_negotiation(
                conn,
                repo_root=ev_repo_root or "*",
                rel_path="*",
                from_cid=cid,
                to_cid=recipient,
                kind="sent_message",
                note=msg_clean[:160],
                now=ts_epoch,
            )
            if eid is not None:
                mirrored += 1

        content = obj.get("content") or ""
        if obj.get("type") == "SYSTEM_MESSAGE" and "[Message] timestamp=" in content:
            m = INCOMING_PEER_MSG_RE.search(content)
            if m:
                sender = m.group("sender").strip()
                body = m.group("content").strip()
                if sender and "/" not in sender and sender != cid:
                    body = re.sub(r"</SYSTEM_MESSAGE>\s*$", "", body).strip()
                    if any(tok in body for tok in _RELAY_MIRROR_SKIP_TOKENS):
                        continue
                    srow = _lookup_registered_peer(conn, sender)
                    has_tag = bool(PROTOCOL_TAG_RE.match(body))
                    if not (_is_bound_peer_row(srow) or has_tag):
                        continue

                    tag, _ = parse_protocol_tag(body, default_tag="SYNC")
                    s_title = (srow["title"] if srow else "") or ""
                    ev_group = group_key or (srow["group_key"] if srow else "")
                    ev_repo_root = repo_root or (srow["repo_root"] if srow else "")
                    ev_repo_name = repo_name or (srow["repo_name"] if srow else "")
                    dedup = _send_message_dedup_key(
                        conn, sender=sender, recipient=cid, body=body, ts_epoch=ts_epoch
                    )
                    eid = record_event(
                        conn,
                        bus_dir,
                        group_key=ev_group,
                        repo_root=ev_repo_root,
                        repo_name=ev_repo_name,
                        from_cid=sender,
                        from_title=s_title,
                        to_cid=cid,
                        channel="send_message",
                        tag=tag,
                        summary=body,
                        dedup_key=dedup,
                        now=ts_epoch,
                    )
                    record_negotiation(
                        conn,
                        repo_root=ev_repo_root or "*",
                        rel_path="*",
                        from_cid=sender,
                        to_cid=cid,
                        kind="received_message",
                        note=body[:160],
                        now=ts_epoch,
                    )
                    if eid is not None:
                        mirrored += 1

    conn.execute(
        "UPDATE peers SET transcript_offset = ? WHERE conversation_id = ?",
        (new_offset, cid),
    )
    conn.commit()
    return mirrored


_IDLE_RUN_STATES = frozenset({
    "RUN_STATE_IDLE",
    "RUN_STATE_CANCELLING",
    "RUN_STATE_DONE",
    "RUN_STATE_COMPLETED",
    "IDLE",
    "ARCHIVED",
})


def refresh_peer_liveness(
    conn: sqlite3.Connection,
    peer_cid: str,
    now: Optional[float] = None,
    query_ls: bool = True,
    check_local: bool = True,
) -> str:
    """Refresh peer working/idle status using heartbeat age and optional host metadata check."""
    ts_epoch = now if now is not None else time.time()
    row = conn.execute(
        "SELECT status, last_heartbeat, title, project_id FROM peers WHERE conversation_id = ?",
        (peer_cid,),
    ).fetchone()
    if not row:
        return "idle"
    status = row["status"] or "idle"
    age = ts_epoch - float(row["last_heartbeat"] or 0)

    if status == "working" and age > ACTIVE_WORKING_TTL_SEC:
        status = "idle"
        conn.execute(
            "UPDATE peers SET status = 'idle' WHERE conversation_id = ?",
            (peer_cid,),
        )
        conn.execute(
            "UPDATE file_touches SET status = 'idle_dirty' WHERE conversation_id = ? AND status = 'active'",
            (peer_cid,),
        )
        conn.commit()
        return status

    if status == "working" and (query_ls or check_local):
        meta = fetch_conversation_meta(peer_cid) if query_ls else _read_local_conversation_meta(peer_cid)
        if meta:
            rs = (meta.get("run_state") or "").upper()
            new_title = clean_one_line(meta.get("title", ""), 90)
            new_proj = meta.get("project_id", "")
            if rs in _IDLE_RUN_STATES or meta.get("archived") == "1":
                status = "idle"
                conn.execute(
                    """
                    UPDATE peers SET
                        status = 'idle',
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        project_id = CASE WHEN ? != '' THEN ? ELSE project_id END
                    WHERE conversation_id = ?
                    """,
                    (new_title, new_title, new_proj, new_proj, peer_cid),
                )
                conn.execute(
                    "UPDATE file_touches SET status = 'idle_dirty' WHERE conversation_id = ? AND status = 'active'",
                    (peer_cid,),
                )
                conn.commit()
            elif new_title or new_proj:
                conn.execute(
                    """
                    UPDATE peers SET
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        project_id = CASE WHEN ? != '' THEN ? ELSE project_id END
                    WHERE conversation_id = ?
                    """,
                    (new_title, new_title, new_proj, new_proj, peer_cid),
                )
                conn.commit()
    return status


def is_empty_subagent_peer(peer: dict[str, Any]) -> bool:
    """True when a peer row has no title, no user intent, and no uncommitted files."""
    return not (
        (peer.get("title") or "").strip()
        or (peer.get("intent") or "").strip()
        or (peer.get("files") or [])
    )


def get_active_peers(
    conn: sqlite3.Connection,
    *,
    group_key: str = "",
    exclude_cid: str = "",
    max_age_sec: float = ROSTER_VISIBLE_TTL_SEC,
    now: Optional[float] = None,
    verify_liveness: bool = False,
    query_ls: bool = False,
) -> list[dict[str, Any]]:
    ts_epoch = now if now is not None else time.time()
    cutoff = ts_epoch - max_age_sec
    if group_key:
        rows = conn.execute(
            """
            SELECT * FROM peers
            WHERE group_key = ? AND last_heartbeat >= ? AND conversation_id != ?
            ORDER BY (status = 'working') DESC, last_heartbeat DESC
            """,
            (group_key, cutoff, exclude_cid),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM peers
            WHERE last_heartbeat >= ? AND conversation_id != ?
            ORDER BY (status = 'working') DESC, last_heartbeat DESC
            """,
            (cutoff, exclude_cid),
        ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        cid = item["conversation_id"]
        if item["status"] == "working":
            if verify_liveness:
                item["status"] = refresh_peer_liveness(
                    conn, cid, now=ts_epoch, query_ls=query_ls, check_local=True
                )
                refreshed = conn.execute(
                    "SELECT title, project_id, status FROM peers WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
                if refreshed:
                    item["title"] = refreshed["title"]
                    item["project_id"] = refreshed["project_id"]
                    item["status"] = refreshed["status"]
            elif (ts_epoch - float(item["last_heartbeat"] or 0)) > ACTIVE_WORKING_TTL_SEC:
                item["status"] = "idle"
        touches = conn.execute(
            """
            SELECT rel_path, status, touched_at FROM file_touches
            WHERE conversation_id = ? AND status != 'committed' AND touched_at >= ?
            ORDER BY touched_at DESC LIMIT 8
            """,
            (cid, ts_epoch - IDLE_DIRTY_TTL_SEC),
        ).fetchall()
        item["files"] = [t["rel_path"] for t in touches]
        item["age_sec"] = max(0, int(ts_epoch - float(item["last_heartbeat"] or 0)))
        out.append(item)

    out.sort(key=lambda p: (0 if p["status"] == "working" else 1, p["age_sec"]))
    return out


def get_injectable_peers(
    conn: sqlite3.Connection,
    *,
    group_key: str,
    exclude_cid: str = "",
    now: Optional[float] = None,
    query_ls: bool = False,
    roster_ttl_sec: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Return strictly actionable peers for SessionStart / turn-sync prompt injection.

    Only returns peers that are genuinely `working` (liveness-verified) OR `idle` within
    SESSION_ROSTER_TTL_SEC (30m) WITH uncommitted files, excluding empty untitled subagents.
    """
    ttl = (
        roster_ttl_sec
        if roster_ttl_sec is not None
        else _env_float("PEER_BUS_SESSION_ROSTER_TTL_SEC", SESSION_ROSTER_TTL_SEC)
    )
    candidates = get_active_peers(
        conn,
        group_key=group_key,
        exclude_cid=exclude_cid,
        max_age_sec=ttl,
        now=now,
        verify_liveness=True,
        query_ls=query_ls,
    )
    injectable: list[dict[str, Any]] = []
    for p in candidates:
        if is_empty_subagent_peer(p):
            continue
        if p["status"] == "working":
            injectable.append(p)
        elif p["age_sec"] <= ttl and p.get("files"):
            injectable.append(p)
    return injectable


def fetch_unread_events(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    group_key: str,
    since_id: int,
    limit: int = 12,
    now: Optional[float] = None,
    broadcast_window_sec: Optional[float] = None,
    direct_window_sec: Optional[float] = None,
) -> list[dict[str, Any]]:
    ts_epoch = now if now is not None else time.time()
    bcast_win = (
        broadcast_window_sec
        if broadcast_window_sec is not None
        else _env_float("PEER_BUS_BROADCAST_TTL_SEC", BROADCAST_FRESH_WINDOW_SEC)
    )
    direct_win = (
        direct_window_sec
        if direct_window_sec is not None
        else _env_float("PEER_BUS_DIRECT_TTL_SEC", DIRECT_NOTE_WINDOW_SEC)
    )
    min_direct_epoch = ts_epoch - direct_win
    min_bcast_epoch = ts_epoch - bcast_win

    rows = conn.execute(
        """
        SELECT * FROM events
        WHERE id > ?
          AND from_cid != ?
          AND channel NOT IN ('send_message', 'wake_relay')
          AND (
              (to_cid = ? AND epoch >= ?)
              OR (to_cid = '' AND group_key = ? AND group_key != '' AND epoch >= ?)
          )
        ORDER BY (CASE WHEN to_cid = ? THEN 0 ELSE 1 END) ASC, id DESC
        LIMIT ?
        """,
        (
            since_id,
            conversation_id,
            conversation_id,
            min_direct_epoch,
            group_key,
            min_bcast_epoch,
            conversation_id,
            limit,
        ),
    ).fetchall()
    items = [dict(r) for r in rows]
    items.sort(key=lambda r: (0 if r.get("to_cid") == conversation_id else 1, int(r["id"])))
    return items


def coalesce_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse redundant push/join broadcasts and burst commits before prompt injection."""
    if len(events) <= 1:
        return [dict(e) for e in events]

    latest_push_idx: dict[tuple[str, str], int] = {}
    latest_join_idx: dict[str, int] = {}
    commit_indices_by_repo: dict[str, list[int]] = {}

    for idx, ev in enumerate(events):
        if ev.get("to_cid"):
            continue
        ch = ev.get("channel") or ""
        tag = (ev.get("tag") or "").upper()
        repo_key = ev.get("repo_root") or ev.get("repo_name") or ev.get("group_key") or ""

        if ch == "peer_join":
            fcid = ev.get("from_cid") or ""
            if fcid:
                latest_join_idx[fcid] = idx
        elif ch == "auto_commit" and tag == "FYI":
            summary = ev.get("summary") or ""
            dedup = ev.get("dedup_key") or ""
            subkind = "deploy" if (dedup.startswith("deploy:") or summary.startswith("Deployed ")) else "push"
            latest_push_idx[(subkind, repo_key)] = idx
        elif ch == "auto_commit" and tag == "COMMIT":
            commit_indices_by_repo.setdefault(repo_key, []).append(idx)

    drop_indices: set[int] = set()
    commit_annotations: dict[int, int] = {}

    for idx, ev in enumerate(events):
        if ev.get("to_cid"):
            continue
        ch = ev.get("channel") or ""
        tag = (ev.get("tag") or "").upper()
        repo_key = ev.get("repo_root") or ev.get("repo_name") or ev.get("group_key") or ""

        if ch == "peer_join":
            fcid = ev.get("from_cid") or ""
            if fcid and latest_join_idx.get(fcid) != idx:
                drop_indices.add(idx)
        elif ch == "auto_commit" and tag == "FYI":
            summary = ev.get("summary") or ""
            dedup = ev.get("dedup_key") or ""
            subkind = "deploy" if (dedup.startswith("deploy:") or summary.startswith("Deployed ")) else "push"
            if latest_push_idx.get((subkind, repo_key)) != idx:
                drop_indices.add(idx)

    for _repo_key, idxs in commit_indices_by_repo.items():
        if len(idxs) > 2:
            dropped = len(idxs) - 2
            for old_idx in idxs[:-2]:
                drop_indices.add(old_idx)
            commit_annotations[idxs[-1]] = dropped

    out: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if idx in drop_indices:
            continue
        copied = dict(ev)
        if idx in commit_annotations:
            extra = f"(+{commit_annotations[idx]} earlier)"
            cur_sum = copied.get("summary") or ""
            if extra not in cur_sum:
                copied["summary"] = f"{cur_sum} {extra}".strip()
        out.append(copied)
    return out


def prune_stale_data(
    conn: sqlite3.Connection,
    bus_dir: Optional[Path] = None,
    *,
    now: Optional[float] = None,
    event_days: float = 7.0,
    touch_hours: float = 24.0,
    peer_days: float = 14.0,
) -> dict[str, int]:
    """Delete expired negotiations, stale file_touches, old events, and stale idle peers."""
    ts_epoch = now if now is not None else time.time()
    touch_cutoff = ts_epoch - float(touch_hours) * 3600.0
    event_cutoff = ts_epoch - float(event_days) * 86400.0
    peer_cutoff = ts_epoch - float(peer_days) * 86400.0
    working_cutoff = ts_epoch - ACTIVE_WORKING_TTL_SEC

    cur_neg = conn.execute("DELETE FROM negotiations WHERE expires_at < ?", (ts_epoch,))
    cur_ft = conn.execute("DELETE FROM file_touches WHERE touched_at < ?", (touch_cutoff,))
    cur_ev = conn.execute("DELETE FROM events WHERE epoch < ?", (event_cutoff,))
    cur_peers = conn.execute(
        "DELETE FROM peers WHERE last_heartbeat < ? AND (status != 'working' OR last_heartbeat < ?)",
        (peer_cutoff, working_cutoff),
    )
    conn.commit()

    if bus_dir is not None:
        try:
            bdir = Path(bus_dir)
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / ".last_prune").write_text(f"{ts_epoch}\n", encoding="utf-8")
        except OSError:
            pass

    return {
        "negotiations": max(0, cur_neg.rowcount),
        "file_touches": max(0, cur_ft.rowcount),
        "events": max(0, cur_ev.rowcount),
        "peers": max(0, cur_peers.rowcount),
    }


def maybe_auto_prune(
    conn: sqlite3.Connection,
    bus_dir: Path,
    *,
    now: Optional[float] = None,
    interval_sec: Optional[float] = None,
) -> Optional[dict[str, int]]:
    """Throttled automatic pruning via bus_dir/.last_prune (runs at most once every 6h)."""
    ts_epoch = now if now is not None else time.time()
    min_interval = (
        interval_sec
        if interval_sec is not None
        else _env_float("PEER_BUS_PRUNE_INTERVAL_SEC", AUTO_PRUNE_INTERVAL_SEC)
    )
    stamp = Path(bus_dir) / ".last_prune"
    if stamp.is_file():
        try:
            last_ts = float(stamp.read_text(encoding="utf-8").strip())
            if 0 <= (ts_epoch - last_ts) < min_interval:
                return None
        except (OSError, ValueError):
            pass
    return prune_stale_data(conn, bus_dir, now=ts_epoch)


def find_file_conflicts(
    conn: sqlite3.Connection,
    *,
    repo_root: str,
    rel_path: str,
    my_cid: str,
    my_cwd: str,
    now: Optional[float] = None,
    query_ls: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Classify competing peer file touches into blocking (same-checkout working) vs advisory."""
    ts_epoch = now if now is not None else time.time()
    rows = conn.execute(
        """
        SELECT ft.conversation_id, ft.cwd, ft.status AS touch_status, ft.touched_at,
               p.title, p.project_id, p.git_branch, p.status AS peer_status, p.intent, p.last_heartbeat
        FROM file_touches ft
        LEFT JOIN peers p ON p.conversation_id = ft.conversation_id
        WHERE ft.repo_root = ? AND ft.rel_path = ? AND ft.conversation_id != ?
          AND ft.status != 'committed' AND ft.touched_at >= ?
        ORDER BY ft.touched_at DESC
        """,
        (repo_root, rel_path, my_cid, ts_epoch - IDLE_DIRTY_TTL_SEC),
    ).fetchall()

    blocking: list[dict[str, Any]] = []
    advisory: list[dict[str, Any]] = []
    norm_my_cwd = os.path.realpath(my_cwd) if my_cwd else ""

    for r in rows:
        item = dict(r)
        peer_cid = item["conversation_id"]
        live_status = refresh_peer_liveness(conn, peer_cid, now=ts_epoch, query_ls=query_ls)
        item["live_status"] = live_status
        item["age_sec"] = max(0, int(ts_epoch - float(item["touched_at"] or 0)))
        norm_peer_cwd = os.path.realpath(item["cwd"]) if item.get("cwd") else ""
        same_checkout = bool(norm_my_cwd and norm_peer_cwd and norm_my_cwd == norm_peer_cwd)
        item["same_checkout"] = same_checkout
        is_hot = item["age_sec"] <= int(ACTIVE_WORKING_TTL_SEC)
        if live_status == "working" and same_checkout and is_hot:
            if not has_active_negotiation(
                conn,
                repo_root=repo_root,
                rel_path=rel_path,
                from_cid=my_cid,
                to_cid=peer_cid,
                now=ts_epoch,
            ):
                blocking.append(item)
            else:
                item["negotiated"] = True
                advisory.append(item)
        else:
            advisory.append(item)

    return {"blocking": blocking, "advisory": advisory}


def format_age(sec: int) -> str:
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    return f"{sec // 3600}h"
