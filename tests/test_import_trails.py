import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import import_trails as it


class Project(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, body=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            it.main(["--root", str(self.root), *args])
        return buf.getvalue()

    def report(self, *args):
        return json.loads(self.run_cli("--json", *args))

    def test_relative_and_reexport(self):
        self.write("src/api/db.py")
        self.write("src/api/__init__.py", "from .db import load")
        self.write("src/api/ui/app.py", "from .. import db as storage")
        self.write("tests/test_app.py", "from api import load")
        r = self.report("src/api/db.py")
        self.assertEqual([row["depth"] for row in r["files"]], [0, 1, 1, 2])
        self.assertTrue(r["files"][-1]["test"])

    def test_diamond_shortest_path_and_line_numbers(self):
        self.write("a.py")
        self.write("b.py", "import a")
        self.write("c.py", "\nimport b\nimport a as other\nimport a")
        self.write("d.py", "import c")
        self.assertEqual(self.run_cli("a.py", "--why", "d.py"), "d.py:1 -> c.py:3 -> a.py\n")

    def test_distance_limit(self):
        self.write("a.py")
        self.write("test_b.py", "import a")
        self.write("test_c.py", "import test_b")
        for hops in (0, 1, 2):
            r = self.report("a.py", "--max-hops", str(hops))
            self.assertEqual(r["max_hops"], hops)
            self.assertEqual([x["depth"] for x in r["files"]], list(range(hops + 1)))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_cli("a.py", "--max-hops", "-1")

    def test_cycles_and_multiple_inputs(self):
        self.write("a.py", "import b")
        self.write("b.py", "import c")
        self.write("c.py", "import a")
        r = self.report("c.py", "a.py", "c.py")
        self.assertEqual([x["depth"] for x in r["files"]], [0, 0, 1])

    def test_never_imports_target(self):
        marker = self.root / "ran"
        self.write("app.py", f"open({str(marker)!r}, 'w').close()")
        self.write("noise.py", "# import app\ns = 'import app'")
        self.write("delayed.py", "def go():\n    import app")
        r = self.report("app.py")
        self.assertEqual([x["path"] for x in r["files"]], ["app.py", "delayed.py"])
        self.assertFalse(marker.exists())

    def test_package_parents(self):
        self.write("pkg/__init__.py")
        self.write("pkg/worker.py")
        self.write("launch.py", "import pkg.worker as w")
        self.assertEqual(self.report("pkg/__init__.py")["files"][1]["path"], "launch.py")

    def test_invalid_sources_and_exclusions(self):
        for name in (".cache/a.py", "node_modules/b.py", "vendor/c.py", "build/d.py"):
            self.write(name)
        self.write("bad.py", "def (")
        self.write("badencoding.py", "# coding: not-an-encoding")
        self.write("ok.py")
        r = self.report("ok.py", "--exclude", "vendor")
        self.assertEqual(r["scanned"], 3)
        self.assertEqual(len(r["warnings"]), 2)

    def test_other_source_root_and_encoding(self):
        self.write("lib/a.py")
        self.write("test.py").write_bytes(b"# coding: latin1\nimport a # \xe9")
        self.assertEqual(self.report("lib/a.py", "--source", "lib")["files"][1]["line"], 2)

    def test_ambiguous_module(self):
        self.write("src/lib.py")
        self.write("lib.py")
        self.write("test_a.py", "import lib")
        r = self.report("src/lib.py")
        self.assertEqual(len(r["warnings"]), 1)
        self.assertEqual(r["links"], 2)

    def test_html_escapes_paths_and_omits_source(self):
        page = it.html_report({"files": [{"path": "</script><script>example"}]})
        self.assertNotIn("</script><script>example", page)
        self.write("x.py", "secret_value = 99")
        out = self.root / "view.html"
        self.run_cli("x.py", "--html", str(out))
        page = out.read_text(encoding="utf-8")
        self.assertNotIn("secret_value", page)
        self.assertNotIn("__REPORT__", page)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_cli("x.py", "--html", str(out))

    def test_missing_and_unreachable(self):
        self.write("a.py")
        self.write("b.py")
        for args in [(), ("bad.py",), ("a.py", "--why", "b.py")]:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_cli(*args)

    def test_test_filenames(self):
        self.assertTrue(it.is_test("x/test_math.py"))
        self.assertTrue(it.is_test("int_test.py"))
        self.assertFalse(it.is_test("tests/helpers.py"))

    def test_example_report_is_current(self):
        repo = Path(it.__file__).resolve().parent
        paths, edges, warnings = it.scan(repo / "example")
        r = it.trace(paths, edges, ["shop/money.py"], warnings)
        self.assertEqual(len(r["files"]), 6)
        self.assertEqual((repo / "docs/index.html").read_text(encoding="utf8"), it.html_report(r))

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_git_working_tree(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, capture_output=True, check=True)

        git("init")
        self.write("app.py")
        self.write("old.py")
        self.write(".gitignore", "ignored.py\n")
        git("add", ".")
        git("-c", "user.name=Example", "-c", "user.email=dev@example.org",
            "-c", "commit.gpgsign=false", "commit", "-m", "initial")
        self.write("app.py", "print(1)")
        self.write("with space.py")
        git("add", "with space.py")
        self.write("ignored.py")
        self.write("new.py")
        (self.root / "old.py").unlink()
        r = self.report("--since", "HEAD")
        self.assertEqual([f["path"] for f in r["files"]], ["app.py", "new.py", "with space.py"])
        self.assertIn("old.py", r["warnings"][0])

class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_fixture_import_recommends_suite(self):
        paths = ["app.py", "tests/conftest.py", "test_x.py"]
        edges = {("tests/conftest.py", "app.py"): 1, ("test_x.py", "app.py"): 2}
        for starts in (["app.py"], ["tests/conftest.py", "test_x.py"]):
            report = it.trace(paths, edges, starts)
            self.assertTrue(report["full_suite"])
            self.assertIn("conftest.py", report["warnings"][0])
            output = it.text_report(report)
            self.assertIn("python -m pytest\n", output)
            self.assertNotIn("pytest --", output)

    def test_parse_warning_does_not_suggest_subset(self):
        report = it.trace(["test_x.py"], {}, ["test_x.py"], ["unable to parse foo.py"])
        self.assertTrue(report["full_suite"])
        self.assertNotIn("pytest --", it.text_report(report))

    def test_terminal_paths(self):
        report = it.trace(["test_\x1b.py"], {}, ["test_\x1b.py"])
        self.assertNotIn("\x1b", it.text_report(report))
        self.assertTrue(report["full_suite"])

    def test_invalid_review_options(self):
        for other in (["a.py"], ["--why", "a.py"], ["--max-hops", "2"], ["--json"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                it.main(["--root", str(self.root), "--review", "unused.html", *other])

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_private_review_and_overlapping_paths(self):
        def run(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

        run("init")
        sub = self.root / "a project"
        sub.mkdir()
        (sub / "core.py").write_text("num = 1\n")
        (sub / "api.py").write_text("import core\n")
        (sub / "test_main.py").write_text("import api\n")
        run("add", ".")
        run("-c", "user.name=Tester", "-c", "user.email=test@example.org",
            "-c", "commit.gpgsign=false", "commit", "-m", "baseline")
        (sub / "core.py").write_text("num = 42\n")
        (sub / "api.py").write_text("import core\n# reviewed\n")
        (sub / "new.py").write_text("# </script><script>private_note\n")
        run("add", "a project/api.py")
        report = self.root / "review.html"
        with contextlib.redirect_stdout(io.StringIO()):
            it.main(["--root", str(sub), "--review", str(report)])
        data = report.read_text(encoding="utf8")
        self.assertNotIn("</script><script>private_note", data)
        self.assertIn("private_note", data)
        parsed = json.JSONDecoder().raw_decode(data.split("const report=", 1)[1])[0]
        edits = {c["path"]: c for c in parsed["review"]["changes"]}
        self.assertIn("+num = 42", edits["core.py"]["diff"])
        self.assertIn("+# reviewed", edits["api.py"]["diff"])
        self.assertEqual(edits["core.py"]["trails"], [["test_main.py:1", "api.py:1", "core.py"]])
        self.assertEqual(edits["api.py"]["trails"], [["test_main.py:1", "api.py"]])
        self.assertEqual(edits["new.py"]["count"], 0)
        self.assertTrue(parsed["full_suite"])
        public = self.root / "paths.html"
        with contextlib.redirect_stdout(io.StringIO()):
            it.main(["--root", str(sub), "--since", "HEAD", "--html", str(public)])
        self.assertNotIn("private_note", public.read_text(encoding="utf8"))

    @unittest.skipUnless(hasattr(__import__("os"), "mkfifo"), "needs POSIX")
    def test_skip_special_files(self):
        import os
        os.mkfifo(self.root / "pipe.py")
        self.assertEqual(list(it.discover(self.root, set(), [])), [])
