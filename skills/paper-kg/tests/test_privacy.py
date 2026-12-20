"""Per-document privacy: the declaration, how it switches confidential mode on, and the leak check."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HERE))

import paperkg  # noqa: E402
import pkglib  # noqa: E402

CLEAN = {"PAPERKG_CONFIDENTIAL": "", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": ""}


def work(root: Path, name: str = "P1") -> Path:
    w = root / name
    (w / "source").mkdir(parents=True)
    (w / "state.json").write_text(json.dumps({"stages": {}}))
    return w


def run_ns(w: Path, *extra: str):
    return paperkg.build_parser().parse_args(["run", str(w), "--models", "m", *extra])


class DeclarationTest(unittest.TestCase):
    def test_write_keeps_history_and_rejects_other_values(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d)
            self.assertIsNone(pkglib.read_privacy(w))
            pkglib.write_privacy(w, "private", "first")
            pkglib.write_privacy(w, "public", "second")
            rec = json.loads((w / pkglib.PRIVACY_FILE).read_text())
            self.assertEqual(rec["privacy"], "public")
            self.assertEqual([h["privacy"] for h in rec["history"]], ["private"])
            self.assertEqual(rec["history"][0]["source"], "first")
            with self.assertRaises(ValueError):
                pkglib.write_privacy(w, "secret", "x")
            (w / pkglib.PRIVACY_FILE).write_text('{"privacy": "maybe"}')
            self.assertIsNone(pkglib.read_privacy(w))  # an unknown value is no declaration

    def test_argv_with_a_private_work_dir_or_a_path_inside_it(self):
        with tempfile.TemporaryDirectory() as d:
            priv, pub = work(Path(d), "A"), work(Path(d), "B")
            pkglib.write_privacy(priv, "private", "t")
            pkglib.write_privacy(pub, "public", "t")
            (priv / "parsed").mkdir()
            cases = [([str(priv)], True), ([str(priv / "parsed" / "x.json")], True), (["--flag", str(pub)], False),
                     ([str(pub / "parsed")], False), (["PMID123"], False)]
            for args, want in cases:
                with mock.patch.object(sys, "argv", ["prog", *args]):
                    self.assertEqual(pkglib._private_work_in_argv(), want, args)
            inner = priv / "parsed" / "sub"
            inner.mkdir()
            pkglib.write_privacy(inner, "public", "t")  # the nearest declaration decides
            with mock.patch.object(sys, "argv", ["prog", str(inner / "f")]):
                self.assertFalse(pkglib._private_work_in_argv())

    def test_a_child_script_on_a_private_work_dir_is_quiet(self):
        with tempfile.TemporaryDirectory() as d:
            w = work(Path(d))
            pkglib.write_privacy(w, "private", "t")
            env = {k: v for k, v in os.environ.items() if k != "PAPERKG_CONFIDENTIAL"}
            code = "import sys; sys.path.insert(0, sys.argv[2]); import pkglib; print(pkglib.confidential())"
            r = subprocess.run([sys.executable, "-c", code, str(w), str(SCRIPTS)], capture_output=True, text=True,
                               env=env)
            self.assertEqual(r.stdout.strip(), "True", r.stderr)


class RunnerPrivacyTest(unittest.TestCase):
    def test_undeclared_document_is_refused(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CLEAN):
            w = work(Path(d))
            with self.assertRaises(SystemExit) as e:
                paperkg.apply_privacy(run_ns(w), w)
            self.assertIn("--privacy", str(e.exception))

    def test_flag_records_the_declaration_and_private_sets_the_switch(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CLEAN):
            w = work(Path(d))
            self.assertEqual(paperkg.apply_privacy(run_ns(w, "--privacy", "private"), w), "private")
            self.assertEqual(pkglib.read_privacy(w), "private")
            self.assertEqual(os.environ["PAPERKG_CONFIDENTIAL"], "1")
            os.environ["PAPERKG_CONFIDENTIAL"] = ""
            self.assertEqual(paperkg.apply_privacy(run_ns(w), w), "private")  # the record is enough later
            self.assertEqual(os.environ["PAPERKG_CONFIDENTIAL"], "1")

    def test_conflicting_declaration_is_refused(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CLEAN):
            w = work(Path(d))
            pkglib.write_privacy(w, "private", "t")
            for extra in (["--privacy", "public"],):
                with self.assertRaises(SystemExit) as e:
                    paperkg.apply_privacy(run_ns(w, *extra), w)
                self.assertIn("paperkg.py privacy", str(e.exception))
            with self.assertRaises(SystemExit):
                paperkg.requested_privacy(run_ns(w, "--confidential", "--privacy", "public"))
            self.assertEqual(paperkg.requested_privacy(run_ns(w, "--confidential")), "private")

    def test_private_document_refuses_the_remote_backend(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CLEAN):
            w = work(Path(d))
            pkglib.write_privacy(w, "private", "t")
            with self.assertRaises(SystemExit) as e:
                paperkg.apply_privacy(run_ns(w, "--backend", "remote"), w)
            self.assertIn("refused", str(e.exception))
            paperkg.apply_privacy(run_ns(w, "--backend", "remote", "--allow-remote-confidential"), w)
            self.assertEqual(os.environ["PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"], "1")

    def test_public_document_may_use_the_remote_backend(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CLEAN):
            w = work(Path(d))
            self.assertEqual(paperkg.apply_privacy(run_ns(w, "--backend", "remote", "--privacy", "public"), w),
                             "public")
            self.assertEqual(os.environ["PAPERKG_CONFIDENTIAL"], "")

    def test_privacy_subcommand_sets_repeats_too(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            w, r2 = work(root), work(root, "P1.r2")
            out = []
            with mock.patch("builtins.print", side_effect=lambda *x, **k: out.append(" ".join(map(str, x)))):
                self.assertEqual(paperkg.main(["privacy", str(w)]), 0)
                self.assertEqual(paperkg.main(["privacy", str(w), "private"]), 0)
            self.assertIn("undeclared", out[0])
            self.assertIn("private", out[1])
            self.assertEqual(pkglib.read_privacy(r2), "private")
            with self.assertRaises(SystemExit):
                paperkg.main(["privacy", str(root / "nope"), "public"])

    def test_repeat_clone_keeps_the_declaration(self):
        self.assertIn(pkglib.PRIVACY_FILE, paperkg.KEEP_FOR_REPEAT)
        with tempfile.TemporaryDirectory() as d:
            w = work(Path(d))
            pkglib.write_privacy(w, "private", "t")
            self.assertEqual(pkglib.read_privacy(paperkg.clone_for_repeat(w, 1)), "private")


class LeakCheckTest(unittest.TestCase):
    TEXT = ("Participants completed twelve sessions of the novel auditory training protocol over six weeks "
            "while resting state scans were acquired before and after.")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = Path(self.tmp.name) / "P1"
        (self.w / "parsed" / "tables").mkdir(parents=True)
        (self.w / "parsed" / "document.json").write_text(json.dumps(
            {"blocks": [{"block_id": "b1", "text": self.TEXT}]}))
        (self.w / "parsed" / "tables" / "T1.csv").write_text(
            "group,score\nalpha cohort trained listeners,4.2\n")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, *files: Path, extra: tuple = ()) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPTS / "leak_check.py"), str(self.w), *map(str, files), *extra],
                              capture_output=True, text=True)

    def test_counts_matches_and_never_prints_text(self):
        root = Path(self.tmp.name)
        pos, neg = root / "pos.log", root / "neg.log"
        pos.write_text("step ok\n[flow] " + self.TEXT.upper() + "\n")
        neg.write_text("flow: 12 records, 3 findings, participants=40\n")
        out = root / "o.json"
        r = self.check(pos, neg, extra=("--json", str(out)))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("auditory", (r.stdout + r.stderr).lower())
        res = json.loads(out.read_text())
        self.assertNotIn("auditory", json.dumps(res).lower())
        self.assertEqual(self.check(neg).returncode, 0)

    def test_table_cells_count_too(self):
        f = Path(self.tmp.name) / "t.log"
        f.write_text("x " * 3 + "group score alpha cohort trained listeners 4 2\n")
        self.assertEqual(self.check(f, extra=("--words", "6")).returncode, 1)


if __name__ == "__main__":
    unittest.main()
