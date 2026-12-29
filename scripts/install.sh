#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
AGY_PLUGIN_DIR="${HOME}/.gemini/config/plugins/peer-collab"
BACKUP_ROOT="${HOME}/.peer-collab-backup"

INSTALL_CLI=1
INSTALL_AGY=0
PRINT_CLAUDE=0
MERGE_CLAUDE=0
LINK_LEGACY_PEER_BUS=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --antigravity             Install/update Antigravity plugin (~/.gemini/config/plugins/peer-collab)
  --claude-code             Print Claude Code hooks snippet for ~/.claude/settings.json
  --merge-claude-settings   Safely merge peer-collab hooks into ~/.claude/settings.json (creates backup)
  --link-legacy-peer-bus    Also link ~/.local/bin/peer-bus -> peer-collab for backward compatibility
  --bin-dir <dir>           CLI install directory (default: ~/.local/bin)
  --dry-run                 Show planned actions without modifying files
  -h, --help                Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --antigravity) INSTALL_AGY=1 ;;
    --claude-code) PRINT_CLAUDE=1 ;;
    --merge-claude-settings) MERGE_CLAUDE=1 ;;
    --link-legacy-peer-bus) LINK_LEGACY_PEER_BUS=1 ;;
    --bin-dir)
      shift
      BIN_DIR="${1:-}"
      ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

chmod +x "${REPO_ROOT}/bin/peer-collab" \
  "${REPO_ROOT}/plugins/antigravity/scripts/peer_hook.py" \
  "${REPO_ROOT}/plugins/antigravity/scripts/peer_bus.py"

if [[ "$INSTALL_CLI" -eq 1 ]]; then
  run_cmd mkdir -p "$BIN_DIR"
  run_cmd ln -sfn "${REPO_ROOT}/bin/peer-collab" "${BIN_DIR}/peer-collab"
  echo "Installed CLI: ${BIN_DIR}/peer-collab -> ${REPO_ROOT}/bin/peer-collab"
  if [[ "$LINK_LEGACY_PEER_BUS" -eq 1 ]]; then
    run_cmd ln -sfn "${REPO_ROOT}/bin/peer-collab" "${BIN_DIR}/peer-bus"
    echo "Linked legacy alias: ${BIN_DIR}/peer-bus -> ${REPO_ROOT}/bin/peer-collab"
  fi
fi

if [[ "$INSTALL_AGY" -eq 1 ]]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  STAGE_DIR="${BACKUP_ROOT}/.staging-${TS}"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] Stage ${REPO_ROOT}/plugins/antigravity -> ${STAGE_DIR}"
    echo "[dry-run] Write ${STAGE_DIR}/scripts/_src_path -> ${REPO_ROOT}/src"
    echo "[dry-run] Backup existing ${AGY_PLUGIN_DIR} (if any) -> ${BACKUP_ROOT}/antigravity-plugin-${TS}"
    echo "[dry-run] Swap ${STAGE_DIR} -> ${AGY_PLUGIN_DIR}"
  else
    mkdir -p "$(dirname "$AGY_PLUGIN_DIR")" "$BACKUP_ROOT"
    rm -rf "$STAGE_DIR"
    cp -R "${REPO_ROOT}/plugins/antigravity" "$STAGE_DIR"
    printf '%s\n' "${REPO_ROOT}/src" > "${STAGE_DIR}/scripts/_src_path"
    chmod +x "${STAGE_DIR}/scripts/peer_hook.py" "${STAGE_DIR}/scripts/peer_bus.py"

    if [[ -e "$AGY_PLUGIN_DIR" || -L "$AGY_PLUGIN_DIR" ]]; then
      BACKUP_DEST="${BACKUP_ROOT}/antigravity-plugin-${TS}"
      mv "$AGY_PLUGIN_DIR" "$BACKUP_DEST"
      echo "Backed up previous plugin (outside plugins dir): ${BACKUP_DEST}"
    fi
    mv "$STAGE_DIR" "$AGY_PLUGIN_DIR"
    echo "Installed Antigravity plugin: ${AGY_PLUGIN_DIR}"
  fi
fi

if [[ "$MERGE_CLAUDE" -eq 1 ]]; then
  CLAUDE_SETTINGS="${HOME}/.claude/settings.json"
  EXAMPLE_FILE="${REPO_ROOT}/plugins/claude-code/settings.hooks.example.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] Merge ${EXAMPLE_FILE} into ${CLAUDE_SETTINGS}"
  else
    /usr/bin/python3 - "$CLAUDE_SETTINGS" "$EXAMPLE_FILE" "$BACKUP_ROOT" <<'PY'
import json, shutil, sys, time
from pathlib import Path

settings_path = Path(sys.argv[1])
example_path = Path(sys.argv[2])
backup_root = Path(sys.argv[3])

example = json.loads(example_path.read_text(encoding="utf-8"))
if settings_path.is_file():
    backup_root.mkdir(parents=True, exist_ok=True)
    bak = backup_root / f"claude-settings-{time.strftime('%Y%m%d-%H%M%S')}.json"
    shutil.copy2(settings_path, bak)
    current = json.loads(settings_path.read_text(encoding="utf-8"))
else:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    current = {}

hooks = current.setdefault("hooks", {})
for event_name, entries in example.get("hooks", {}).items():
    existing_list = hooks.setdefault(event_name, [])
    existing_json = json.dumps(existing_list, sort_keys=True)
    for entry in entries:
        marker = f"peer-collab hook --harness claude-code --event {event_name}"
        if marker not in existing_json:
            existing_list.append(entry)

tmp = settings_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
tmp.replace(settings_path)
print(f"Merged Claude Code hooks into {settings_path}")
PY
  fi
elif [[ "$PRINT_CLAUDE" -eq 1 ]]; then
  echo "Add the following hooks to ~/.claude/settings.json (or re-run with --merge-claude-settings):"
  cat "${REPO_ROOT}/plugins/claude-code/settings.hooks.example.json"
fi

echo "Done. Verify with: ${BIN_DIR}/peer-collab doctor"
