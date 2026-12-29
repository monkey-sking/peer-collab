---
name: peer-collab
description: >-
  Coordinate concurrent Claude Code (and cross-harness Antigravity) sessions on
  the same repository or multi-repo project group via the local SQLite peer-collab bus.
---

# Peer Collab for Claude Code

Use `peer-collab` to avoid clobbering files edited by another running session and to exchange non-waking updates across repositories.

## Common Commands

```bash
# See active sibling sessions and their uncommitted files
peer-collab roster

# Broadcast a milestone to the repo or cross-repo project group
peer-collab broadcast "[FYI|NO_REPLY] Updated /v2/events response schema" --files src/api/events.ts

# Leave an async note for one sibling session (kept 12h, shown on its next prompt)
peer-collab note --to 1111aaaa "[FYI|NO_REPLY] Rebased auth middleware on main"

# Unlock a PreToolUse shared-file guard after coordinating scope
peer-collab note --to 1111aaaa --unlock "[NEGOTIATE] Only touching lines 120-160 in src/server.ts"
peer-collab ack --peer 1111aaaa --file src/server.ts --note "Disjoint sections confirmed"

# Bind related repositories into one project group
peer-collab groups --set my-app ios-app,api-worker,web-site

# Inspect timeline or check health
peer-collab feed --limit 20
peer-collab doctor
```

`SessionStart` automatically exports `PEER_COLLAB_SESSION_ID` via `CLAUDE_ENV_FILE`, so `Bash` calls inherit your session ID automatically.
