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
