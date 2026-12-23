#!/usr/bin/env bash
# Install the Claude Sessions service without Decky Loader, so Remote Control
# starts at every boot. Run as your own user (no sudo).
set -euo pipefail

[[ $EUID -ne 0 ]] || { echo "Run as your own user, without sudo." >&2; exit 1; }
files=(daemon.py service.py claude_sessions.py remote_control.py)
url=https://raw.githubusercontent.com/brunoccst/claude-decky-loader-plugin/main/py_modules

# Run from a checkout: use its files. Piped from curl: download them.
src=""
if [[ -n ${BASH_SOURCE[0]:-} ]]; then
    src=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/py_modules
fi
if [[ -z $src || ! -f $src/daemon.py ]]; then
    src=$(mktemp -d)
    trap 'rm -rf "$src"' EXIT
    for f in "${files[@]}"; do
        curl -fsSL "$url/$f" -o "$src/$f"
    done
fi

PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$src" <<'PY'
import os
import sys

sys.path.insert(0, sys.argv[1])
import claude_sessions
import daemon

home = os.path.expanduser("~")
error = daemon.install(sys.argv[1], home, bus_wait=5, standalone=True)
if error:
    sys.exit(error)
print("Installed. Remote Control now starts at every boot.")
if not claude_sessions.find_claude(home):
    print("Claude Code isn't installed yet: curl -fsSL https://claude.ai/install.sh | bash, then run claude and sign in.")
PY

sleep 5
journalctl --user -u claude-sessions -n 20 --no-pager || true
