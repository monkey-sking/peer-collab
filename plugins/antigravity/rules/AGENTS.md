# Peer Collab Protocol

When `[Peer Collab]` shows active siblings:

1. **Channels (never hand-roll `curl` relays)**:
   - **Default / cross-repo**: `peer-collab broadcast "<msg>"` or `peer-collab note --to <cid> "<msg>"` (0 wake quota).
   - **Urgent same-project**: `send_message(Recipient="<cid>", Message="<TAG> ...")`.
   - **User-explicit cross-project wake**: `peer-collab wake --to <cid> "<TAG> ..."` (only when user asks to wake an `IDLE` chat now).
2. **Tags (anti-loop)**:
   - `[FYI|NO_REPLY]`, `[DONE|NO_REPLY]`, `[ACK|NO_REPLY]`: absorb; **DO NOT reply** via `send_message`.
   - `[NEGOTIATE]`: confirm once with `[ACK|NO_REPLY]`.
   - `[ASK]`: reply once with `[REPLY|NO_REPLY]`.
   - `[HANDOFF]`: pass branch/SHA/scope; ack `[ACK|NO_REPLY]`.
3. **Pre-edit guard**: On `RUNNING` peer conflict, send `[NEGOTIATE]` via `send_message` or `peer-collab note --to <cid> --unlock`.
