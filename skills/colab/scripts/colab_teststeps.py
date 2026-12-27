"""Does a pull request change only the tests of a workflow file? For `[merge.*] test_steps` (see colab_lead.merge_check).

The file before and after is split into its test steps and the rest. A test step has this form and no other:

      - name: What it tests
        if: matrix.shard == 4                     # only in a job whose matrix lists groups
        env: { SITE: "..." }                      # one line, optional
        run: node demo/test/some_test.mjs         # a form that the setting names

Everything else must be the same, letter by letter, but for the comments, the list of groups, the number of groups where it
is written out, and the time limit, all in the job that holds the tests. So nothing here has to know what a permission or
an action is: a line that is no test step may not change. No YAML library is used, since the skill has none, and since two
readers of one file could disagree; what this one does not recognize waits for a person.
"""
from __future__ import annotations

import re
from collections import Counter

NAME = "<name>"
FILE = re.compile(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml\Z")
FORM = re.compile(r"[A-Za-z0-9_./-]+(?: [A-Za-z0-9_./-]+)*\Z")
MAX_GROUPS, MAX_MINUTES = 40, 60
END = r"[ ]*(?:[ ]#.*)?\Z"  # of a line: spaces, and a comment only after a space, as YAML has it
JOB = re.compile(r"  ([A-Za-z_][A-Za-z0-9_-]*):" + END)
GROUP_IF = re.compile(r"matrix\.([A-Za-z_][A-Za-z0-9_-]*) == ([1-9][0-9]?)\Z")
GROUPS = re.compile(r"        ([A-Za-z_][A-Za-z0-9_-]*): \[([0-9]+(?:, ?[0-9]+)*)\]" + END)
MINUTES = re.compile(r"    timeout-minutes: ([0-9]{1,3})" + END)
BLOCK = re.compile(r"(?:^|[:-][ ])[ ]*(?:[!&][^ ]+[ ]+)*[|>][0-9+-]{0,2}" + END)
OPEN = re.compile(r"""(?:^\s*(?:- )*|:\s+)(?:"(?:[^"\\]|\\.)*|'(?:[^']|'')*)\Z|^\s*(?:- )*(?:[\w-]+:\s+)?[\[{](?!.*[\]}][ ]*(?:[ ]\#.*)?\Z)""")


class Unclear(ValueError):
    """Something this module does not know; its text says what, for a person."""


def forms(rule) -> list[re.Pattern]:
    """The `run` forms of a setting as patterns; a form that is not plain words is a mistake, and then nothing counts."""
    out = []
    for form in (rule.get("run") if isinstance(rule, dict) else None) or []:
        if not isinstance(form, str) or form.count(NAME) > 1 or form.split(" ")[0].find(NAME) >= 0 or ".." in form \
                or not FORM.match(form.replace(NAME, "x")):
            raise Unclear("the setting names a command that is not plain words with one <name>")
        out.append(re.compile("[A-Za-z0-9][A-Za-z0-9_-]{0,80}".join(re.escape(x) for x in form.split(NAME)) + r"\Z"))
    if not out:
        raise Unclear("the setting names no command")
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_text(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


def _in_block(lines: list[str]) -> list[bool]:
    """For each line: is it inside a `|` or `>` text, where a `#` line is content?"""
    out, limit = [], None
    for line in lines:
        if limit is not None and (not line.strip() or _indent(line) > limit):
            out.append(True)
            continue
        out.append(False)
        limit = _indent(line) if _is_text(line) and BLOCK.search(line) else None
    return out


def _step(lines: list[str], i: int, runs: list[re.Pattern]) -> tuple[dict, int] | None:
    """The test step that starts at line i, and the line after it; None when that is no test step."""
    if not lines[i].startswith("      - name: "):
        return None
    step, j = {"name": lines[i][14:]}, i + 1
    while j < len(lines) and (m := re.match(r"        (if|env|run): (\S.*)\Z", lines[j])) and m[1] not in step:
        step[m[1]] = m[2]
        j += 1
    after = next((x for x in lines[j:] if _is_text(x)), "")
    if after and not (_indent(after) < 6 or after.startswith("      - ")):
        return None  # more belongs to this step
    if not any(r.match(step.get("run", "")) for r in runs) or not re.match(r"\{ .* \}\Z", step.get("env", "{ x }")):
        return None
    return step, j


def _split(text: str, runs: list[re.Pattern], count: str) -> dict:
    """{"rest": the lines that may not change, "jobs": {job: {"steps", "groups", "key", "minutes"}}, "counts": numbers}"""
    if any(not (c in "\n " or c.isprintable() and not c.isspace()) or c == "\ufffd" for c in text):
        raise Unclear("it holds tabs, no-break spaces or other characters that no line should have")
    lines = text.split("\n")
    if lines.count("jobs:") != 1:
        raise Unclear("it has no plain `jobs:` line")
    inside, start = _in_block(lines), lines.index("jobs:") + 1
    end = next((i for i in range(start, len(lines)) if _is_text(lines[i]) and _indent(lines[i]) == 0), len(lines))
    heads = [(i, m[1]) for i in range(start, end) if not inside[i] and (m := JOB.match(lines[i]))]
    if len({name for _, name in heads}) != len(heads):
        raise Unclear("two jobs have one name")
    out = {"rest": lines[:heads[0][0]] if heads else lines, "jobs": {}, "counts": []}
    rest = out["rest"] = list(out["rest"])
    for (a, name), b in zip(heads, [i for i, _ in heads[1:]] + [end]):
        _job(lines, inside, a, b, name, runs, out)
    rest += lines[end:] if heads else []
    if count:
        pat = re.compile(rf'([ ]+{re.escape(count)}: )"([0-9]{{1,2}})"([ ]*(?:[ ]#.*)?)\Z')
        for i, line in enumerate(rest):
            if m := pat.match(line):
                out["counts"].append(int(m[2]))
                rest[i] = m[1] + "<number of groups>" + m[3]
    return out


def _job(lines: list[str], inside: list[bool], a: int, b: int, name: str, runs: list[re.Pattern], out: dict) -> None:
    at = [i for i in range(a, b) if not inside[i] and re.match(r"    steps:" + END, lines[i])]
    steps, rest, i, seen = [], [], at[0] if len(at) == 1 else b, 0
    while i < b:
        got = None if inside[i] else _step(lines, i, runs)
        if got:
            steps.append({**got[0], "after": seen})  # `after`: how many other steps come before it
            i = got[1]
            continue
        seen += lines[i].startswith("      - ") and not inside[i]
        rest.append(i)
        i += 1
    if not steps:
        out["rest"] += lines[a:b]
        return
    job = {"steps": steps, "groups": [], "key": "", "minutes": None}
    kept, flags, top, second = [], [], "", ""
    for i in [*range(a, at[0]), *rest]:
        line = lines[i]
        if not inside[i]:
            if line.lstrip().startswith("#"):
                continue  # a comment
            if OPEN.search(line):
                raise Unclear(f"a value of the job {name} goes over several lines")
            if i < at[0]:
                top = line.strip() if _indent(line) == 4 else top
                second = line.strip() if _indent(line) == 6 else "" if _indent(line) == 4 else second
                if (m := GROUPS.match(line)) and (top, second) == ("strategy:", "matrix:"):
                    if job["groups"]:
                        raise Unclear(f"the job {name} has two lists of groups")
                    job["key"], job["groups"] = m[1], [int(x) for x in m[2].split(",")]
                    line = f"        {m[1]}: <groups>"
                elif m := MINUTES.match(line):
                    job["minutes"], line = int(m[1]), "    timeout-minutes: <minutes>"
        kept.append(line)
        flags.append(inside[i])
    if any(x != y for x, y, line in zip(flags, _in_block(kept), kept) if line.strip()):
        raise Unclear(f"a comment ends a text of the job {name} too early")
    n = len(job["groups"])
    if n:  # "Shard ${{ matrix.shard }}/12"
        kept = [re.sub(rf"(\}}}}/){n}\Z", r"\1<number of groups>", x) if x.startswith("    name: ") and "${{ matrix." in x else x for x in kept]
    out["jobs"][name] = job
    out["rest"] += kept


def _new_name(text: str) -> bool:
    return bool(re.match(r"[A-Za-z0-9]", text)) and len(text) <= 300 and text.isprintable() and ": " not in text \
        and not text.endswith((":", " ")) and "{{" not in text


def check(before: str, after: str, rule) -> str:
    """"" when `after` differs from `before` only in its tests, by `rule` ({"run": [forms], "group_count": name}); else
    why a person has to look."""
    try:
        runs = forms(rule)
        count = rule.get("group_count") or ""
        if not isinstance(count, str) or not re.fullmatch(r"[A-Za-z0-9_]*", count):
            raise Unclear("the setting's group_count is no name")
        if not before or not after:
            raise Unclear("it could not be read before and after")
        old, new = _split(before, runs, count), _split(after, runs, count)
        if not old["jobs"]:
            raise Unclear("it had no test steps of this form")
        if old["rest"] != new["rest"]:
            raise Unclear("something that is no test step changed")
        if old["jobs"].keys() != new["jobs"].keys():
            raise Unclear("another job has tests now")
        for name in old["jobs"]:
            _compare(name, old["jobs"][name], new["jobs"][name], new["rest"])
        if old["counts"] != new["counts"] or any(o["groups"] != n["groups"] for o, n in zip(old["jobs"].values(), new["jobs"].values())):
            sizes = [[len(j["groups"]) for j in side["jobs"].values() if j["groups"]] for side in (old, new)]
            if len(sizes[0]) != 1 or any(c != s[0] for side, s in zip((old, new), sizes) for c in side["counts"]):
                raise Unclear("the number of groups does not fit their list")
    except Unclear as e:
        return str(e)
    return ""


def _compare(job: str, old: dict, new: dict, rest: list[str]) -> None:
    key, groups = new["key"], new["groups"]
    if bool(old["groups"]) != bool(groups) or old["key"] != key:
        raise Unclear(f"the groups of the job {job} changed their form")
    if groups != old["groups"] and (groups != list(range(1, len(groups) + 1)) or len(groups) > MAX_GROUPS):
        raise Unclear(f"the groups of the job {job} are not 1, 2, 3 and so on, up to {MAX_GROUPS}")
    if new["minutes"] != old["minutes"] and not 1 <= (new["minutes"] or 0) <= MAX_MINUTES:
        raise Unclear(f"the time limit of the job {job} is more than {MAX_MINUTES} minutes")

    def group(step: dict) -> int | None:
        m = GROUP_IF.match(step.get("if", ""))
        return int(m[2]) if m and m[1] == key and int(m[2]) in groups else None
    exact = Counter((s["run"], s.get("env"), s.get("if")) for s in old["steps"])
    envs, names, places = {s.get("env") for s in old["steps"]}, {s["name"] for s in old["steps"]}, {s["after"] for s in old["steps"]}
    changed = []
    for s in new["steps"]:
        what = (s["run"], s.get("env"), s.get("if"))
        if s["name"] not in names and not _new_name(s["name"]):
            raise Unclear("the name of a test step has characters that need a look")
        if s["after"] not in places:
            raise Unclear("a test step is not next to the other tests")
        if groups and GROUP_IF.match(s.get("if", "")) and group(s) is None:
            raise Unclear("a test names a group that does not exist, so it would never run")
        if exact[what] > 0:
            exact[what] -= 1
        else:
            changed.append(s)
    left = +exact
    for s in changed:  # moved to another group, or new
        if (group(s) is None) if groups else ("if" in s):
            raise Unclear("a new or moved test has a condition that is not its group")
        moved = next((k for k in left if k[:2] == (s["run"], s.get("env")) and GROUP_IF.match(k[2] or "")), None)
        if moved:
            left[moved] -= 1
            left = +left
        elif s.get("env") not in envs:
            raise Unclear("a new or changed test has settings (env) that no test here had")
    if left:
        raise Unclear("a test is gone, or its settings changed: " + ", ".join(sorted({k[0] for k in left}))[:200])
    if groups != old["groups"] and any(int(n) not in groups for line in rest for n in re.findall(rf"matrix\.{re.escape(key)} == ([0-9]+)", line)):
        raise Unclear("another step names a group that does not exist any more")
