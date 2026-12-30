#!/bin/sh
# The Python of the colab heartbeat hooks, written by `colab.py setup --install-hooks`. Do not edit: setup rewrites it.
#
# A hook that named one Python broke silently where that one is missing: after an update, or on another node of a
# cluster that shares the home folder. So this uses the Python that uv keeps in the home folder, which system updates do
# not touch. Without it, it looks for the newest Python 3.11 or later on PATH and in the usual folders, then for another
# that uv manages, then takes the one that ran setup. It needs no packages, and downloads nothing.
FIRST=''  # setup writes uv's Python here
FALLBACK=''  # setup writes the Python that ran it here
PATH="${PATH:-/usr/bin:/bin}:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

works() {
    [ -n "$1" ] && "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' </dev/null >/dev/null 2>&1
}

works "$FIRST" && exec "$FIRST" "$@"
for name in python3.19 python3.18 python3.17 python3.16 python3.15 python3.14 python3.13 python3.12 python3.11 python3; do
    found=$(command -v "$name") && [ "$found" != "$0" ] && works "$found" && exec "$found" "$@"
done
found=$(uv python find --system --no-project --no-python-downloads '>=3.11' 2>/dev/null </dev/null) && works "$found" && exec "$found" "$@"
works "$FALLBACK" && exec "$FALLBACK" "$@"
# The doctor is Python too, so on such a computer only this script can say it: once per session, to those who ran setup.
if [ "$2 $3" = "setup --doctor" ]; then
    grep -q 'colab\.py' "$HOME/.claude/settings.json" 2>/dev/null &&
        echo "lab-colab: this computer has no Python 3.11 or later, so the heartbeat hooks do not work and others cannot see this work. Tell the person in one sentence, and install one (for example \`uv python install 3.13\`) only when they say yes."
    exit 0
fi
echo "colab: no Python 3.11 or later found" >&2
exit 127
