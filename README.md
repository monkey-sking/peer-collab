# peer-collab

**Zero-dependency SQLite coordination bus, `PreToolUse` edit-conflict guard, and 4-tier cross-project wakeup router for concurrent AI coding sessions.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](pyproject.toml)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](pyproject.toml)

English | [简体中文](README.zh-CN.md)

Running 2–5 parallel AI coding windows (Claude Code, Antigravity, or both at once) on the same codebase — or across paired frontend/backend/mobile repos — usually ends in clobbered files, stale `HEAD` assumptions, or burned tokens from copy-pasting status updates between tabs.

`peer-collab` solves this with **zero MCP servers, zero background daemons, and zero third-party dependencies** (pure Python 3.9+ stdlib + SQLite WAL):

- **`PreToolUse` negotiate-before-edit guard**: pauses once before editing a file actively touched by a `RUNNING` sibling in the same checkout — while never blocking on idle peers or separate `git worktree` checkouts.
- **Passive zero-wakeup SQLite bus**: incrementally injects unread broadcasts, `git commit` / `git push` / deploy milestones, directed async notes (`--notify` optional macOS banner), and external `HEAD` drift on the next turn without waking idle sessions.
- **4-tier cross-project wakeup (`peer-collab wake`)**: deterministically routes cross-project Antigravity wakeups — short-circuiting same-project targets to native `send_message`, `RUNNING` targets to instant next-step `bus_note`, blocking archived chats, and executing a ~2s self-deleting (`DeleteConversation`) `flash` relay with dual sentinels (zero AI Memory Hub or roster pollution) only when an `IDLE` cross-project chat truly needs immediate wakeup.
- **Cross-harness interoperability**: Claude Code and Antigravity sessions share the exact same `bus.sqlite`, so a Claude Code tab and an Antigravity tab prevent each other from colliding on the same file.
- **6-tag anti-loop protocol**: `[FYI|NO_REPLY]`, `[DONE|NO_REPLY]`, `[ACK|NO_REPLY]`, `[ASK]`, `[NEGOTIATE]`, `[HANDOFF]` prevent infinite agent-to-agent reply ping-pong.
- **Cross-repo Project Groups**: bind related repos (e.g. `ios-app` + `api-worker` + `web-site`) in `groups.json` so backend deploys and API changes show up automatically in client sessions.
- **Token-conscious by design**: lazy `peer_join` (read-only Q&A emits zero noise), tiered freshness TTLs (2h broadcasts vs 12h directed notes), burst commit/push coalescing (`(+N earlier)`), subagent chatter filtering, and throttled auto-pruning.
- **Seamless AI Memory Hub (AMH) compatibility**: works 100% standalone in `~/.peer-collab/`, and automatically reuses `~/.ai-memory/peer-bus/bus.sqlite` (Schema v2) when AMH is installed so the AMH Dashboard works out of the box.

---

## How It Works

```text
┌────────────────────────┐            ┌────────────────────────┐
│   Antigravity Window   │            │   Claude Code Window   │
│  SessionStart / Turn   │            │  SessionStart / Prompt │
│  PreToolUse / PostTool │            │  PreToolUse / PostTool │
└───────────┬────────────┘            └───────────┬────────────┘
            │ stdin/stdout JSON                   │ hookSpecificOutput JSON
            ▼                                     ▼
┌──────────────────────────────────────────────────────────────┐
│                 peer-collab (Python stdlib)                  │
│  adapters/antigravity.py │ adapters/claude_code.py │ wake.py │
└──────────────────────────────┬───────────────────────────────┘
                               ▼
              ~/.peer-collab/bus.sqlite  (SQLite WAL)
         (or ~/.ai-memory/peer-bus/bus.sqlite if AMH exists)
              ├── peers           (roster, branch, HEAD, cursor)
              ├── file_touches    (active / idle_dirty / committed)
              ├── negotiations    (30m shared-file unlock leases)
              ├── events          (deduped broadcasts, notes, wakes)
              └── logs/YYYY-MM-DD.md
```

---

## Quick Start

### 1. Clone & install CLI

```bash
git clone https://github.com/monkey-sking/peer-collab.git
cd peer-collab
./scripts/install.sh
peer-collab doctor
```

Or install via `pipx` / `uv`:

```bash
pipx install .
# or: uv tool install .
```

### 2. Enable for Antigravity (First-Class Plugin)

```bash
./scripts/install.sh --antigravity
# Optional: also create ~/.local/bin/peer-bus symlink for legacy scripts
./scripts/install.sh --antigravity --link-legacy-peer-bus
```

This installs `plugin.json`, `hooks.json`, `rules/AGENTS.md` (strictly `<= 900B`), `skills/peer-collab/SKILL.md`, and hook shims into `~/.gemini/config/plugins/peer-collab/`.

### 3. Enable for Claude Code

Safely merge the hook definitions into `~/.claude/settings.json` (creates an automatic backup first):

```bash
./scripts/install.sh --merge-claude-settings
```

Or inspect the snippet first via `./scripts/install.sh --claude-code` (see [plugins/claude-code/settings.hooks.example.json](plugins/claude-code/settings.hooks.example.json)) and append [plugins/claude-code/CLAUDE.md.snippet](plugins/claude-code/CLAUDE.md.snippet) to your `CLAUDE.md`.

> During Claude Code `SessionStart`, `peer-collab` automatically exports `PEER_COLLAB_SESSION_ID` to `CLAUDE_ENV_FILE` so every subsequent `Bash` tool call knows its session ID.

### 4. Generic CLI (Codex, Cursor, Windsurf, Shell Scripts)

Any agent with shell access can participate immediately:

```bash
export PEER_COLLAB_SESSION_ID="codex-window-1"
peer-collab roster
peer-collab broadcast "[FYI|NO_REPLY] Migrated auth middleware to v2" --files src/auth.ts
peer-collab note --to 1111aaaa --notify "[FYI|NO_REPLY] Ready for integration check"
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] Editing lines 120-160 of src/server.ts only"
peer-collab wake --to 1111aaaa "[HANDOFF] Schema v2 merged; run regression suite"
peer-collab feed --limit 20
```

---

## 4-Tier Cross-Project Routing (`note` vs `send_message` vs `wake`)

Never hand-roll `curl` relay scripts against `ConversationService`. Follow the 4-tier routing strategy (also enforced automatically inside `peer-collab wake`):

| Tier | Scenario | Route | Side Effects |
|---|---|---|---|
| **Tier 0** | Same Antigravity `projectId` | Native `send_message(Recipient="<cid>", Message="<TAG> ...")` | 0 extra chats (`wake` short-circuits to `same_project_direct`) |
| **Tier 1** | Cross-project, target is `RUN_STATE_RUNNING` | `peer-collab note --to <cid> "<TAG> ..."` | 0 extra chats — auto-injected on target's next `PreInvocation` step (`wake` short-circuits to `fastpath_running_note`) |
| **Tier 2** | Default cross-project / cross-harness sync (~90%) | `peer-collab note --to <cid> [--notify] [--unlock] "<TAG> ..."` or `broadcast` | 0 wake quota; optional macOS banner (`--notify`) |
| **Tier 3** | Urgent wakeup of an `IDLE`, unarchived cross-project Antigravity chat | `peer-collab wake --to <cid> "<TAG> ..."` | Unpinned 1-shot `flash` relay with dual AMH/hook sentinels, origin reply envelope, 60s cooldown, and `try...finally` `DeleteConversation` (`bus_note` fallback on timeout) |

---

## Cross-Repo Project Groups

Bind multiple repositories that evolve together so commits, deploys, and broadcasts flow across all of them:

```bash
peer-collab groups --set my-app ios-app,api-worker,web-site
peer-collab groups
```

Stored in `<bus_dir>/groups.json` (see [examples/groups.example.json](examples/groups.example.json)).

---

## 6-Tag Anti-Loop Protocol

| Tag | Intent | Recipient Rule |
|---|---|---|
| `[FYI\|NO_REPLY]` | Status or milestone broadcast | Absorb silently — **never reply** |
| `[DONE\|NO_REPLY]` | Task completion receipt | Absorb silently — **never reply** |
| `[ACK\|NO_REPLY]` | Negotiation confirmation | Absorb silently — **never reply** |
| `[ASK]` | Focused question | Reply once with `[REPLY\|NO_REPLY]` |
| `[NEGOTIATE]` | Shared-file boundary coordination | Reply once with `[ACK\|NO_REPLY]` |
| `[HANDOFF]` | Transfer work with branch/SHA/tests | Reply `[ACK\|NO_REPLY]` and execute |

---

## Seamless AI Memory Hub (AMH) Fusion

`peer-collab` resolves its state directory in strict order:

1. `PEER_BUS_DIR` environment variable
2. `~/.peer-collab/config.json` (`{"bus_dir": "/custom/path"}`)
3. Auto-detect `~/.ai-memory/peer-bus/` when present (zero-config AMH integration)
4. Standalone default `~/.peer-collab/` (never touches `~/.ai-memory/`)

Both tools share the exact **Schema v2** SQLite layout (`peers`, `file_touches`, `negotiations`, `events`), so AI Memory Hub's live `/peer-collab` dashboard reads and writes the same bus without modifying AMH. Check active resolution anytime via `peer-collab doctor` (`bus_dir_source`: `standalone` | `amh_auto` | `config` | `env`).

---

## Configuration (Environment Variables)

| Variable | Default | Purpose |
|---|---|---|
| `PEER_BUS_DIR` | auto (`~/.peer-collab` or AMH) | Override bus state directory |
| `PEER_COLLAB_LANG` | `en` | Set `zh` for Chinese hook chips & guard messages |
| `PEER_COLLAB_SESSION_ID` | unset | Explicit session ID for CLI / custom harnesses |
| `PEER_BUS_WORKING_TTL_SEC` | `300` (5m) | Active `working` peer & hot file-lock window |
| `PEER_BUS_IDLE_DIRTY_TTL_SEC` | `7200` (2h) | Idle uncommitted file visibility window |
| `PEER_BUS_SESSION_ROSTER_TTL_SEC` | `1800` (30m) | Prompt roster injection cutoff |
| `PEER_BUS_BROADCAST_TTL_SEC` | `7200` (2h) | Turn-sync broadcast freshness cutoff |
| `PEER_BUS_SESSION_START_TTL_SEC` | `3600` (1h) | `SessionStart` broadcast freshness cutoff |
| `PEER_BUS_DIRECT_TTL_SEC` | `43200` (12h) | Directed `note --to` retention window |
| `PEER_BUS_NEGOTIATION_TTL_SEC` | `1800` (30m) | Shared-file unlock duration |
| `PEER_BUS_PRUNE_INTERVAL_SEC` | `21600` (6h) | Throttled automatic pruning on `Stop` |

---

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT © 2026 RunKing / ProcesszeroTeam
