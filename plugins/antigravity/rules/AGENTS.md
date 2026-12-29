# Peer Collab Protocol

When `[Peer Collab]` shows active siblings:

1. **Channels**:
   - **Non-waking / cross-repo**: `peer-collab broadcast "<msg>"` or `peer-collab note --to <cid> "<msg>"` (0 wake quota; works across group repos & harnesses).
   - **Urgent same-project**: `send_message(Recipient="<cid>", Message="<TAG> ...")`. Never spawn relay chats.
2. **Tags (anti-loop)**:
   - `[FYI|NO_REPLY]`, `[DONE|NO_REPLY]`, `[ACK|NO_REPLY]`: absorb; **DO NOT reply** via `send_message`.
   - `[NEGOTIATE]`: confirm boundary once with `[ACK|NO_REPLY]`.
   - `[ASK]`: reply once with `[REPLY|NO_REPLY]`.
   - `[HANDOFF]`: pass branch, SHA, verified items, remaining scope; ack `[ACK|NO_REPLY]`.
3. **Pre-edit guard**: If `PreToolUse` pauses on a `RUNNING` peer's file, send `[NEGOTIATE]` via `send_message` (auto-unlocks) or `peer-collab note --to <cid> --unlock`.
