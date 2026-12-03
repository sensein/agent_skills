"""sensein colab launcher, written by `colab.py setup --install-hooks`. Do not edit: setup rewrites it.

The heartbeat hooks in ~/.claude/settings.json store one fixed path, but a plugin install lives in a folder that an
update replaces (sensein~g3, then ~g4, ...), so a hook that named the plugin's colab.py directly broke silently after
an update. Setup copies this file outside every plugin folder, to ${XDG_DATA_HOME:-~/.local/share}/sensein/colab/bin/
colab.py, sets FALLBACK in the copy to the skill that ran setup, and points the hooks at the copy.

On each beat it finds the newest installed copy of the sensein plugin's colab skill (folders named exactly `sensein`
or `sensein~gN`; a claude.ai-synced copy before a marketplace cache one, then the highest generation, then the
newest file), else FALLBACK, and runs it with the same arguments.
With no copy found it exits 0 quietly, so a hook never fails a session (setup's check shows the hook as not working).
It reads folder listings only: no network, no credentials, no writes. Standard library only.
"""
import glob
import os
import re
import sys

FALLBACK = None  # setup writes the copy that ran it here
REL = "skills/colab/scripts/colab.py"
PATTERNS = [  # (rank, glob under the home folder): the `sensein` plugin, named exactly (no forks or lookalikes);
    # the claude.ai-synced copy the lab installs first, then a marketplace cache install
    (1, ".claude/plugins/synced/*/sensein/" + REL), (1, ".claude/plugins/synced/*/sensein~g*/" + REL),
    (0, ".claude/plugins/cache/*/sensein/*/" + REL), (0, ".claude/plugins/cache/*/sensein~g*/*/" + REL),
]


def generation(path):
    """The plugin folder's update generation (the N of sensein~gN), 0 when it has none."""
    found = re.findall(r"~g(\d+)(?=/)", path)
    return int(found[-1]) if found else 0


def newest(home=None):
    """The colab.py the hooks should run now, or None."""
    home = home or os.path.expanduser("~")
    best, best_key = None, None
    for rank, pattern in PATTERNS:
        for script in glob.glob(os.path.join(home, pattern)):
            try:
                key = (rank, generation(script), os.path.getmtime(script))
            except OSError:
                continue
            if best_key is None or key > best_key:
                best, best_key = script, key
    if best is None and FALLBACK and os.path.isfile(FALLBACK):
        best = FALLBACK
    return best


if __name__ == "__main__":
    script = newest()
    if not script:
        sys.exit(0)
    os.execv(sys.executable, [sys.executable, script] + sys.argv[1:])
