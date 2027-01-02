---
name: peer-collab
description: >-
  Coordinate and exchange live state between concurrent AI coding sessions
  working on the same repository or cross-repo project group (e.g. my-app:
  ios-app + api-worker + web-site). Use when checking sibling sessions,
  broadcasting non-waking milestones, leaving async notes, waking an idle
  cross-project Antigravity session via `peer-collab wake`, negotiating shared
  files before edits, pruning stale bus history, or inspecting the peer feed.
---

# Peer Collab (`peer-collab`) — Multi-Session Coordination Bus

`peer-collab` coordinates concurrent sessions without wasting wake-up quota, polluting memory/rosters, or colliding on shared files:

1. **Passive Zero-Wakeup Bus (`~/.peer-collab/bus.sqlite`, auto-reuses `~/.ai-memory/peer-bus/` when AI Memory Hub is installed)**:
   - Automatically maintained by `SessionStart`, `PreInvocation` / `UserPromptSubmit`, `PostToolUse`, and `Stop` hooks.
   - **Lazy `peer_join`**: read-only Q&A turns emit zero join broadcasts; `peer_join` fires at most once per peer+group on the session's first non-scratch file write when active siblings exist.
   - Auto-broadcasts `git commit`, `git push`, and live deployments across the entire **Project Group**, coalescing push bursts and >2 commit bursts (`(+N earlier)`), and tagging injected lines with relative age (`[COMMIT|2m]`, `[FYI|15s]`).
2. **Active Pre-Edit Negotiation Guard (`PreToolUse`)**:
   - When `PreToolUse` detects a `RUNNING` sibling in the same checkout recently edited the same file, it pauses once and gives the exact session ID so you can negotiate via `send_message(Recipient="<cid>", Message="[NEGOTIATE] ...")` (same-project Antigravity) or `peer-collab note --to <id> --unlock ...` (cross-project / Claude Code).
3. **4-Tier Cross-Project Routing & Self-Deleting `wake` CLI**:
   - **Never hand-roll `curl` scripts** against `ConversationService/CreateConversation`. Always follow the 4-tier routing table below; `peer-collab wake` enforces preflight short-circuits automatically.

## 4-Tier Routing Decision Table

| Tier | Condition | Required Action | Relay Chats Created |
|---|---|---|:---:|
| **Tier 0 — Same Project** | Same Antigravity `projectId` | Call native `send_message(Recipient="<cid>", Message="<TAG> ...")` (`peer-collab wake` short-circuits with `same_project_direct`) | `0` |
| **Tier 1 — Target `RUNNING`** | Cross-project, target `runState == RUN_STATE_RUNNING` | `peer-collab note --to <cid> [--unlock] "<TAG> ..."` — auto-injected on target's next `PreInvocation` step within seconds (`wake` short-circuits with `fastpath_running_note`) | `0` |
| **Tier 2 — Routine Async Sync (Default)** | Broadcasts, read-only research handoffs, non-blocking memos, shared-file `--unlock` | `peer-collab broadcast "<TAG> ..."` or `peer-collab note --to <cid> [--notify] "<TAG> ..."` (`--notify` sends a lightweight macOS banner) | `0` |
| **Tier 3 — Urgent `IDLE` Cross-Project Wake** | User explicitly asks to wake an unarchived `RUN_STATE_IDLE` session in another `projectId` right now | `peer-collab wake --to <cid> "<TAG> ..."` — atomic unpinned `flash` relay with dual AMH/hook sentinels, origin reply envelope, 60s cooldown, verified delivery, and `try...finally` `DeleteConversation` (`bus_note` fallback on timeout) | `0` residual (auto-deleted in ~2s) |

> **Workspace Tip**: Grouping related repositories (e.g. mobile + backend + web) into a multi-folder Antigravity Project gives sibling chats the same `projectId`, unlocking Tier 0 native `send_message` everywhere.

## Tiered Freshness & Liveness Windows

| Window | Default | Env Override | Behavior |
|---|---|---|---|
| Directed notes (`to_cid == my_cid`) | `12h` | `PEER_BUS_DIRECT_TTL_SEC` | Prioritized ahead of broadcasts so async handoffs/notes aren't lost |
| Group broadcasts (`PreInvocation`) | `2h` | `PEER_BUS_BROADCAST_TTL_SEC` | Drops stale broadcasts while keeping active work fresh |
| `SessionStart` broadcasts | `1h` | `PEER_BUS_SESSION_START_TTL_SEC` | New sessions only see recent broadcasts (`<=1h`) + directed notes (`<=12h`) |
| Prompt roster auto-injection | `30m` | `PEER_BUS_SESSION_ROSTER_TTL_SEC` | Injects only verified `working` peers (`<=5m`) or `idle` peers (`<=30m`) with uncommitted files |
| Hot `working` liveness / file touch | `5m` (`2h` dirty) | `PEER_BUS_WORKING_TTL_SEC` / `PEER_BUS_IDLE_DIRTY_TTL_SEC` | Downgrades stale/finished ghosts immediately |

## CLI Reference (`peer-collab`)

```bash
# Inspect active sibling sessions (shows same-project vs cross-project routing hints)
peer-collab roster
peer-collab roster --all --include-subagents

# Tier 2: Broadcast a non-waking update to the whole project group
peer-collab broadcast "[FYI|NO_REPLY] Deployed api-worker v2 telemetry endpoint (a1b2c3d)" --files src/index.ts

# Tier 2: Leave a non-waking async note for one session (optional --notify macOS banner)
peer-collab note --to 1111aaaa "[FYI|NO_REPLY] Check the new payload schema before running QA"
peer-collab note --to 1111aaaa --notify "[HANDOFF] Ready for your review on branch feat/v2"

# Tier 1/2: Cross-project / Claude Code shared-file negotiation unlock
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] Editing scripts/gate.sh only; leaving src/ untouched"
peer-collab ack --peer 1111aaaa --file src/app/model.swift --note "Confirmed disjoint line ranges"

# Tier 3: Deterministically wake an IDLE cross-project Antigravity session (never hand-roll curl!)
peer-collab wake --to 1111aaaa "[HANDOFF] Schema v2 committed (a1b2c3d); please run client migration tests"
peer-collab wake --to 1111aaaa --dry-run --json

# Inspect unified human-readable peer exchange feed
peer-collab feed --limit 30
peer-collab feed --all

# Prune expired negotiations, stale file touches, old events, and stale idle peers
peer-collab prune
peer-collab prune --event-days 7 --touch-hours 24 --peer-days 14 --json

# View or update cross-repo project groups (groups.json)
peer-collab groups
peer-collab groups --set my-app ios-app,api-worker,web-site

# Health, bus path resolution & counts
peer-collab doctor
```

## Protocol Tags (Anti-Loop Contract)

| Tag | Meaning | Recipient Behavior |
|---|---|---|
| `[FYI\|NO_REPLY]` | Status/milestone update | Absorb silently; **never send a reply** |
| `[DONE\|NO_REPLY]` | Completion receipt | Absorb silently; **never send a reply** |
| `[ACK\|NO_REPLY]` | Negotiation agreement | Absorb silently; **never send a reply** |
| `[ASK]` | Focused question | Reply once with `[REPLY\|NO_REPLY]` |
| `[NEGOTIATE]` | Shared file/resource coordination | Reply once with `[ACK\|NO_REPLY]` stating boundary |
| `[HANDOFF]` | Task transfer with SHA/scope/tests | Reply `[ACK\|NO_REPLY]` (via `peer-collab note` when woken cross-project) and execute |

## Human Visibility

- Inline sync chips appear directly in chat via `PreInvocation` `metadata.user_markdown` (Antigravity).
- Daily Markdown archive: `<bus_dir>/logs/YYYY-MM-DD.md`.
- Optional AI Memory Hub integration: if `~/.ai-memory/peer-bus/` exists (or `PEER_BUS_DIR` points to it), AMH Dashboard reads the exact same `bus.sqlite` automatically.
- **Honest delivery reporting**: `peer-collab note` returns `{"ok": true}` as soon as the row is written to `bus.sqlite` — it is **passive/async** (injected on the target's next turn; does not wake an `IDLE` chat). When telling the user you notified another conversation, link it via `[<title>](conversation://<cid>)` and state clearly whether it was queued asynchronously (`peer-collab note`, pending next turn) or delivered immediately (`send_message` / `peer-collab wake`). If a target chat ran turns after the note and still appears unaware, verify `peers.last_seen_event_id` in `bus.sqlite` before claiming delivery.
