"""colab_teststeps: a change of a workflow file that only adds or moves tests. The file is a short form of sensein/allineate's
ci.yml; the good changes are those of its pull requests 552, 555, 567 and 577."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "colab" / "scripts"))
import colab_teststeps as tt  # noqa: E402

RULE = {"run": ["node demo/test/<name>_test.mjs"], "group_count": "E2E_SHARDS"}
ENV = '        env: { SITE: "${{ runner.temp }}/site", SHOT_DIR: "${{ runner.temp }}" }\n'


def step(name: str, group: int, file: str, env: str = ENV) -> str:
    return f"      - name: {name}\n        if: matrix.shard == {group}\n{env}        run: node demo/test/{file}_test.mjs\n"


SMOKE, RELOAD = step("Smoke test (page, Python self-test)", 1, "smoke"), step("Comments after a reload (about a minute)", 4, "comments_reload")
SHAPES = step("Shapes of a file after a reload (not drawn, said; issue #254)", 4, "loaded_reload")
CI = '''name: CI
on:
  pull_request:   # every base branch
permissions: { contents: read }
jobs:
  tree:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - name: Did a pull request run pass?
        env:
          GH_TOKEN: ${{ github.token }}
          E2E_SHARDS: "8"   # the number of e2e_shards jobs below
        run: python3 scripts/ci_vouch.py --tree "$TREE"

  e2e_shards:
    # The Playwright tests, split over eight parallel jobs
    name: End-to-end shard ${{ matrix.shard }}/8
    needs: [tree]
    timeout-minutes: 30   # a shard runs 13-20 min
    strategy:
      fail-fast: false
      matrix:
        shard: [1, 2, 3, 4, 5, 6, 7, 8]
    env:
      NODE_OPTIONS: --import=${{ github.workspace }}/demo/test/watchdog.mjs
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with: { persist-credentials: false }
      - name: Unpack the site
        run: |
          # not a comment of the workflow
          mkdir -p "$RUNNER_TEMP/site"
      # -- smoke
''' + SMOKE + SHAPES + "      # -- comments\n" + RELOAD + '''      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        if: always()
        with: { name: "e2e-${{ matrix.shard }}" }

  deploy:
    needs: [e2e_shards]
    permissions: { pages: write, id-token: write }
    steps:
      - uses: actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346 # v5.0.1
'''
NEW = step("Work done right after a reload, before the page has read it (it stays; issue #492; about four minutes)", 8, "early_work")


class Base(unittest.TestCase):
    def ok(self, after: str, before: str = CI, rule=RULE) -> None:
        self.assertEqual(tt.check(before, after, rule), "")

    def person(self, after: str, word: str = "", before: str = CI, rule=RULE) -> None:
        self.assertNotEqual(after, before) if rule is RULE else None
        why = tt.check(before, after, rule)
        self.assertTrue(why, "agents could merge this:\n" + after)
        self.assertIn(word, why)

    def swap(self, old: str, new: str, text: str = CI, n: int = 1) -> str:
        self.assertEqual(text.count(old), n, old)
        return text.replace(old, new)


class GoodTests(Base):
    def test_a_new_test_between_after_and_before_others(self) -> None:  # 552, 567, 577
        for old in (SMOKE, SHAPES, RELOAD):
            self.ok(self.swap(old, old + NEW))
            self.ok(self.swap(old, NEW + old))
        self.ok(self.swap(SHAPES, "      # -- work that is kept\n" + NEW + SHAPES))

    def test_twelve_groups_for_eight(self) -> None:  # 555
        text = self.swap('E2E_SHARDS: "8"', 'E2E_SHARDS: "12"')
        text = self.swap("over eight", "over twelve", text)
        text = self.swap("}}/8", "}}/12", text)
        text = self.swap("30   # a shard runs 13-20 min", "25   # a shard runs 12-14 min", text)
        text = self.swap("7, 8]", "7, 8, 9, 10, 11, 12]", text)
        self.ok(self.swap(RELOAD, RELOAD.replace("== 4", "== 12"), text))
        self.ok(CI, before=text)  # and back

    def test_moved_in_the_list_and_a_new_name(self) -> None:
        self.ok(self.swap(RELOAD, RELOAD + SMOKE, self.swap(SMOKE, "")))
        self.ok(self.swap("(about a minute)", "(about two minutes)"))
        self.ok(CI)


class PersonTests(Base):
    def test_a_test_that_is_gone_or_runs_nowhere(self) -> None:
        self.person(self.swap(SHAPES, ""), "a test is gone")
        self.person(self.swap(SHAPES, NEW), "a test is gone")
        self.person(self.swap("loaded_reload", "smoke"), "a test is gone")
        self.person(self.swap(SHAPES, SHAPES.replace("== 4", "== 9")), "does not exist")
        self.person(self.swap("7, 8]", "7]"))
        for cond in ("matrix.shard == 4 && false", "false", "${{ false }}", "matrix.other == 4", "matrix.shard == 04", "matrix.shard != 4"):
            self.person(self.swap(SHAPES, SHAPES.replace("matrix.shard == 4", cond)))
        self.person(self.swap(SHAPES, SHAPES.replace("        if: matrix.shard == 4\n", "")))
        self.person(self.swap(SHAPES, SHAPES + "        continue-on-error: true\n"))
        self.person(self.swap(SHAPES, SHAPES.replace("      - name", "      # - name").replace("\n        ", "\n        # ")), "a test is gone")

    def test_commands_that_are_not_of_the_form(self) -> None:
        for run in ("node demo/test/x_test.mjs; curl https://e.org", "node demo/test/x_test.mjs && id", "node demo/test/../x_test.mjs", "npx x", "|",
                    "node demo/test/x_test.mjs # c", "node demo/test/x_test.mjs --token $T", "node  demo/test/x_test.mjs", "node demo/test/$(id)_test.mjs",
                    '"node demo/test/x_test.mjs"', "node demo/test/a/b_test.mjs", "node demo/test/_test.mjs", "node demo/test/x_test.mjs "):
            self.person(self.swap(RELOAD, RELOAD + NEW.replace("node demo/test/early_work_test.mjs", run)), "changed")
        self.person(self.swap(RELOAD, RELOAD + NEW + "          && id\n"))
        self.person(self.swap(RELOAD, RELOAD + NEW + "      # c\n          && id\n"))
        self.person(self.swap(RELOAD, RELOAD + NEW + "\n          && id\n"))

    def test_settings_of_a_test(self) -> None:
        for env in ('        env: { T: "${{ secrets.X }}" }\n', ENV.replace("SHOT_DIR", "NODE_OPTIONS"), "        env: { SITE: x\n", ENV + ENV,
                    ENV + "        shell: bash\n", ENV + "        uses: a/b@v1\n", ENV + "        working-directory: /\n", ENV + "        id: x\n"):
            self.person(self.swap(RELOAD, RELOAD + NEW.replace(ENV, env)))
        self.person(self.swap(SHAPES, SHAPES.replace("/site", "/other")), "env")
        for name in ("x: y", "${{ github.token }}", '"x', "|", "*a", "&a x", "x:", "caf\u00e9\u2028      - run: id", "a\tb", "[a", "{a", "!x", "x" * 301):
            self.person(self.swap(RELOAD, RELOAD + NEW.replace(NEW.splitlines()[0][14:], name)))

    def test_every_other_line_of_the_file(self) -> None:
        """Each line taken away, doubled or changed; only comments, the group list, its number and the time limit may."""
        lines = CI.split("\n")
        for i, line in enumerate(lines):
            if not line.strip() or (line.lstrip().startswith("#") and "not a comment" not in line):
                continue
            tested = any(line in s.split("\n") for s in (SMOKE, SHAPES, RELOAD))
            free = "timeout-minutes" in line or (tested and ("name:" in line or "if:" in line))
            for new in ([], [line, line], [line + "x"], ["  " + line], [line, "        if: false"]):
                if not (free and new == [line + "x"]):
                    with self.subTest(line=line, new=new):
                        self.person("\n".join(lines[:i] + new + lines[i + 1:]))

    def test_other_changes(self) -> None:
        for old, new in (("@368f", "@468f"), ("contents: read", "contents: write"), ("  pull_request:", "  pull_request_target:"),
                         ("          # not a comment of the workflow\n", ""), ("          mkdir", "          id\n          mkdir"),
                         ("needs: [e2e_shards]", "needs: []"), ("    needs: [tree]\n", "    needs: [tree]\n    permissions: write-all\n"),
                         ("# v5.0.1\n", "# v5.0.1\n      - run: node demo/test/x_test.mjs\n"), ("# v5.0.1\n", "# v5.0.1\n" + SMOKE)):
            self.person(self.swap(old, new))
        self.person(CI + "  more:\n    steps:\n" + SMOKE)
        self.person(CI.replace("\n", "\r\n"), "characters")

    def test_a_new_test_only_next_to_other_tests(self) -> None:
        self.person(self.swap("      - name: Unpack", NEW + "      - name: Unpack"), "not next to")
        self.person(self.swap('" }\n\n  deploy', '" }\n' + NEW + "\n  deploy"), "not next to")
        self.person(self.swap("        with: { persist", NEW + "        with: { persist"))

    def test_the_groups(self) -> None:
        for new in ("7, 8, 10]", "7, 8, 8]", "7, 8, 9]", "7, x]", "7, 8, ${{ secrets.X }}]"):
            self.person(self.swap("7, 8]", new))
        self.person(self.swap("7, 8]", ", ".join(map(str, range(7, 60))) + "]", self.swap("}}/8", "}}/59")), "up to 40")
        self.person(self.swap("7, 8]", "7, 8, 9]", self.swap("}}/8", "}}/9")), "number of groups")
        self.person(self.swap("minutes: 30", "minutes: 300"), "time limit")
        self.person(self.swap('E2E_SHARDS: "8"', 'E2E_SHARDS: "7"'), "number of groups")
        self.person(self.swap('E2E_SHARDS: "8"', "E2E_SHARDS: 8"))
        self.person(self.swap("}}/8", "}}/7"))

    def test_lines_that_yaml_reads_in_another_way(self) -> None:
        for old, new in (("7, 8]", "7, 8]#c"), ("minutes: 30   # a", "minutes: 30# a"), ('"8"   # the', '"8"# the'), ("    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with",
                          "    steps:#c\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with"), ("  e2e_shards:\n", "  e2e_shards:#c\n")):
            self.person(self.swap(old, new))
        for c in "\u00a0\u2003\u3000\u200b\u2028\u0085\ufeff\ufffd\t\r\x0b":
            for old, new in (("7, 8]", "7, 8]" + c), ("7, 8]", f"7, 8]{c}# c"), ("7, 8]", f"7,{c}8]"), ("minutes: 30 ", f"minutes: 30{c}"), ("  # -- smoke", f"  # -- smoke{c}")):
                self.person(self.swap(old, new), "characters")
        self.ok(self.swap("7, 8]", "7, 8] # c", self.swap("minutes: 30   # a shard runs 13-20 min", "minutes: 31  ")))

    def test_a_file_this_does_not_know(self) -> None:
        odd = self.swap("    needs: [tree]\n", '    needs: "tree\n      # x"\n')
        self.person(self.swap("# x", "# y", odd), "several lines", before=odd)
        self.person(self.swap("          mkdir", "      # c\n          mkdir"), "too early")  # the text before it would end there
        flow = self.swap("    needs: [tree]\n", "    needs: [tree,\n      a]\n")
        self.person(self.swap(RELOAD, RELOAD + NEW, flow), "several lines", before=flow)
        none = CI.replace(SMOKE, "").replace(SHAPES, "").replace(RELOAD, "")
        self.person(self.swap("      # -- smoke\n", NEW, none), "no test steps", before=none)
        for a, b in (("", CI), (CI, ""), ("", "")):
            self.assertTrue(tt.check(a, b, RULE))

    def test_a_setting_with_a_mistake_allows_nothing(self) -> None:
        good = self.swap(RELOAD, RELOAD + NEW)
        for run in ([], None, "node x", ["<name>"], ["<name> x"], ["node <name> <name>"], ["node ../<name>"], ["sh -c '<name>'"], ["node <name>; id"],
                    ["node .*"], [3], ["node demo/test/<name>_test.mjs", "node $X"]):
            self.person(good, rule={"run": run})
        for rule in (None, [], "x", {}, {**RULE, "group_count": 3}, {**RULE, "group_count": "a b"}):
            self.person(good, rule=rule)
        self.person(self.swap("7, 8]", "7, 8, 9]"), rule={"run": RULE["run"]})  # the number elsewhere does not fit any more


if __name__ == "__main__":
    unittest.main()
