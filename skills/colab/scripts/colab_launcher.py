"""sensein colab launcher, written by `colab.py setup --install-hooks`. Do not edit: setup rewrites it.

The heartbeat hooks in ~/.claude/settings.json store one fixed path, but a plugin install lives in a folder that an
update replaces (sensein~g3, then ~g4, ...), so a hook that named the plugin's colab.py directly broke silently after
an update. Setup copies this file outside every plugin folder, to ${XDG_DATA_HOME:-~/.local/share}/sensein/colab/bin/
colab.py, sets FALLBACK in the copy to the skill that ran setup, and points the hooks at the copy.

On each beat it finds the newest installed copy of the sensein plugin's colab skill, else FALLBACK, and runs it with the
same arguments. Only folders named exactly `sensein` or `sensein~gN` that hold the colab skill count (no forks or
lookalikes such as `sensein-dev`). They are ranked: a claude.ai-synced copy before a marketplace cache one; then a
folder the sync has not marked stale (its `manifest.json` `staleDirs`); then the highest `version` in the folder's
`.claude-plugin/plugin.json` (e.g. 2026.12.20+829c34b); then the highest generation N (a plain `sensein` is 0, so it
never outranks `sensein~gN` on the suffix alone); then the newest folder. The sync reuses folder names (a new
version can land in plain `sensein` while `sensein~g2` is still in use), so the suffix alone is not an order. The
`<folder>.meta.json` the sync writes beside each folder names the plugin and marketplace but no version, so it is not
read. With no copy found it exits 0 quietly, so a hook never fails a session (setup's check shows the hook as not
working). It reads folder listings and those two small JSON files only: no network, no credentials, no writes.
Standard library only.
"""
import glob
import json
import os
import re
import sys

FALLBACK = None  # setup writes the copy that ran it here
REL = "skills/colab/scripts/colab.py"
PATTERNS = [  # (rank, glob under the home folder, levels from the plugin root up to the `sensein` folder): the
    # claude.ai-synced copy the lab installs first, then a marketplace cache install (cache/<marketplace>/sensein/<version>/)
    (1, ".claude/plugins/synced/*/sensein*/" + REL, 0), (0, ".claude/plugins/cache/*/sensein*/*/" + REL, 1),
]
PLUGIN = "sensein"  # the plugin folder is named exactly `sensein` or `sensein~gN`
VERSION = re.compile(r"\d+(?:\.\d+)*")


def _json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def version_key(root):
    """The plugin's own version (`.claude-plugin/plugin.json`) as numbers, () when it has none or no numbers."""
    m = VERSION.match(str(_json(os.path.join(root, ".claude-plugin", "plugin.json")).get("version") or ""))
    return tuple(int(x) for x in m.group(0).split(".")) if m else ()


def stale(folder):
    """The sync lists a folder it has replaced (kept while a session still uses it) in its bucket's manifest.json."""
    names = _json(os.path.join(os.path.dirname(folder), "manifest.json")).get("staleDirs")
    return isinstance(names, list) and os.path.basename(folder) in names


def copy_key(folder, root=None, name=PLUGIN):
    """How new the plugin folder `folder` (`sensein` or `sensein~gN`; its plugin root is `root`, default the same) is,
    for comparing copies; None when the folder is not named exactly like the plugin."""
    m = re.fullmatch(re.escape(name) + r"(?:~g(\d+))?", os.path.basename(folder))
    if not m:
        return None
    root = root or folder
    return (not stale(folder), version_key(root), int(m.group(1) or 0), os.path.getmtime(root))


def newest(home=None):
    """The colab.py the hooks should run now, or None."""
    home = home or os.path.expanduser("~")
    best, best_key = None, None
    for rank, pattern, up in PATTERNS:
        for script in glob.glob(os.path.join(home, pattern)):
            root = script[:-len(REL)].rstrip(os.sep)
            folder = os.path.dirname(root) if up else root
            try:
                key = copy_key(folder, root) if os.path.isfile(script) else None
            except OSError:
                continue
            if key is None:
                continue
            key = (rank,) + key
            if best_key is None or key > best_key:
                best, best_key = script, key
    if best is None and FALLBACK and os.path.isfile(FALLBACK):
        best = FALLBACK
    return best


if __name__ == "__main__":
    try:  # a hook may have no `|| true`: never a traceback, never a nonzero exit from the launcher itself
        script = newest()
        if not script:
            sys.exit(0)
        os.execv(sys.executable, [sys.executable, script] + sys.argv[1:])
    except Exception:
        sys.exit(0)
