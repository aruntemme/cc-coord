#!/usr/bin/env bash
# Install cc-coord into a target repo: drops a `ccoord` launcher on PATH (via the
# repo's .claude/bin) and merges the coordination hooks into .claude/settings.json.
#
# Usage:  ./install.sh /path/to/your/repo
#         ./install.sh            # installs into the current directory
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${1:-$PWD}"
REPO="$(cd "$REPO" && pwd)"

mkdir -p "$REPO/.claude/bin"

# Launcher so hooks and humans can just call `ccoord ...`
cat > "$REPO/.claude/bin/ccoord" <<EOF
#!/usr/bin/env bash
exec python3 "$SRC/ccoord.py" "\$@"
EOF
chmod +x "$REPO/.claude/bin/ccoord"

SETTINGS="$REPO/.claude/settings.json"
CCOORD="$REPO/.claude/bin/ccoord"

# Merge hooks into existing settings.json (or create it). Uses python for a safe merge.
python3 - "$SETTINGS" "$CCOORD" <<'PY'
import json, sys, os
settings_path, ccoord = sys.argv[1], sys.argv[2]
s = {}
if os.path.exists(settings_path):
    try:
        s = json.load(open(settings_path))
    except Exception:
        s = {}
hooks = s.setdefault("hooks", {})

def ensure(event, matcher, cmd):
    arr = hooks.setdefault(event, [])
    for entry in arr:
        for h in entry.get("hooks", []):
            if h.get("command") == cmd:
                return                      # already installed
    arr.append({"matcher": matcher, "hooks": [{"type": "command", "command": cmd}]})

ensure("SessionStart", "",              f'"{ccoord}" hook-session-start')
ensure("SessionEnd",   "",              f'"{ccoord}" hook-session-end')
ensure("PreToolUse",  "Edit|Write|MultiEdit|NotebookEdit", f'"{ccoord}" hook-pre-tool')
ensure("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit", f'"{ccoord}" hook-post-tool')

os.makedirs(os.path.dirname(settings_path), exist_ok=True)
json.dump(s, open(settings_path, "w"), indent=2)
print("updated", settings_path)
PY

echo
echo "cc-coord installed into: $REPO"
echo "  • launcher: $REPO/.claude/bin/ccoord"
echo "  • hooks merged into: $SETTINGS"
echo
echo "Add the launcher to your PATH for manual use (optional):"
echo "  export PATH=\"$REPO/.claude/bin:\$PATH\""
echo
echo "Now open Claude Code in this repo. Each session will register itself,"
echo "see other active agents on startup, and warn before editing claimed files."
