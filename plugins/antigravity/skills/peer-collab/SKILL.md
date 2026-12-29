---
name: peer-collab
description: >-
  Coordinate and exchange live state between concurrent AI coding sessions
  working on the same repository or cross-repo project group (e.g. my-app:
  ios-app + api-worker + web-site). Use when checking sibling sessions,
  broadcasting non-waking milestones, leaving async notes, negotiating shared
  files before edits, pruning stale bus history, or inspecting the peer feed.
---

# Peer Collab (`peer-collab`) — Multi-Session Coordination Bus

`peer-collab` combines two channels so concurrent sessions stay aligned without wasting wake-up quota or colliding on shared files:

1. **Passive Zero-Wakeup Bus (`~/.peer-collab/bus.sqlite`, auto-reuses `~/.ai-memory/peer-bus/` when AI Memory Hub is installed)**:
   - Automatically maintained by `SessionStart`, `PreInvocation` / `UserPromptSubmit`, `PostToolUse`, and `Stop` hooks.
   - **Lazy `peer_join`**: read-only Q&A turns emit zero join broadcasts; `peer_join` fires at most once per peer+group on the session's first non-scratch file write when active siblings exist.
   - Auto-broadcasts `git commit`, `git push`, and live deployments across the entire **Project Group**, coalescing push bursts and >2 commit bursts (`(+N earlier)`), and tagging injected lines with relative age (`[COMMIT|2m]`, `[FYI|15s]`).
2. **Active Pre-Edit Negotiation Guard (`PreToolUse`)**:
   - When `PreToolUse` detects a `RUNNING` sibling in the same checkout recently edited the same file, it pauses once and gives the exact session ID so you can negotiate via `send_message(Recipient="<cid>", Message="[NEGOTIATE] ...")` (Antigravity) or `peer-collab note --to <id> --unlock ...` (cross-project / Claude Code).
   - Sending a tagged `send_message` mirrors into the shared timeline (deduplicated across sender/receiver and filtered against untagged subagent chatter) and unlocks editing for 30 minutes.

## Tiered Freshness & Liveness Windows

All windows default to token-conscious cutoffs and can be tuned via environment variables:

| Window | Default | Env Override | Behavior |
|---|---|---|---|
| Directed notes (`to_cid == my_cid`) | `12h` | `PEER_BUS_DIRECT_TTL_SEC` | Prioritized ahead of broadcasts so async handoffs/notes aren't lost |
| Group broadcasts (`PreInvocation`) | `2h` | `PEER_BUS_BROADCAST_TTL_SEC` | Drops stale broadcasts while keeping active work fresh |
| `SessionStart` broadcasts | `1h` | `PEER_BUS_SESSION_START_TTL_SEC` | New sessions only see recent broadcasts (`<=1h`) + directed notes (`<=12h`) |
| Prompt roster auto-injection | `30m` | `PEER_BUS_SESSION_ROSTER_TTL_SEC` | Injects only verified `working` peers (`<=5m`) or `idle` peers (`<=30m`) with uncommitted files |
| Hot `working` liveness / file touch | `5m` (`2h` dirty) | `PEER_BUS_WORKING_TTL_SEC` / `PEER_BUS_IDLE_DIRTY_TTL_SEC` | Downgrades stale/finished ghosts immediately |

## CLI Reference (`peer-collab`)

```bash
# Inspect active sibling sessions (hides empty untitled subagents by default)
peer-collab roster
peer-collab roster --all --include-subagents

# Broadcast a non-waking update to the whole project group
peer-collab broadcast "[FYI] Deployed api-worker v2 telemetry endpoint (a1b2c3d); new fields: channel, region" --files src/index.ts
peer-collab broadcast --repo ~/projects/ios-app "[FYI] ..."

# Leave a non-waking async note for one session (12h retention, prioritized on its next turn)
peer-collab note --to 1111aaaa "[FYI] When you finish unit tests, check the new payload schema"

# Cross-project / Claude Code / explicit shared-file negotiation unlock
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] Editing scripts/gate.sh only; leaving src/ untouched"
peer-collab ack --peer 1111aaaa --file src/app/model.swift --note "Confirmed disjoint line ranges"

# Inspect unified human-readable peer exchange feed
peer-collab feed --limit 30
peer-collab feed --all

# Prune expired negotiations, stale file touches, old events, and stale idle peers
# (also runs automatically at most once every 6h on Stop via .last_prune)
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
| `[HANDOFF]` | Task transfer with SHA/scope/tests | Reply `[ACK\|NO_REPLY]` and execute |

## Human Visibility

- Inline sync chips appear directly in chat via `PreInvocation` `metadata.user_markdown` (Antigravity).
- Daily Markdown archive: `<bus_dir>/logs/YYYY-MM-DD.md`.
- Optional AI Memory Hub integration: if `~/.ai-memory/peer-bus/` exists (or `PEER_BUS_DIR` points to it), AMH Dashboard reads the exact same `bus.sqlite` automatically.
