import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import sql_migration_validator as validator

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "sql_migration_validator.py"
DEMO = ROOT / "examples" / "make_demo.py"


class ProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="données de teste ")
        cls.addClassCleanup(temp.cleanup)
        cls.cwd = Path(temp.name)
        cls.demo = cls.cwd / "versão inicial"
        cls.run_command(DEMO, cls.demo, code=0)
        cls.old = cls.demo / "previous.jar"

    @classmethod
    def run_command(cls, *args, code):
        result = subprocess.run(
            [sys.executable, "-I", "-B", *args],
            cwd=cls.cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        if result.returncode != code:
            raise AssertionError((result.returncode, result.stdout, result.stderr))
        return result

    def make_candidate(self, files):
        path = self.cwd / "candidate.jar"
        with zipfile.ZipFile(path, "w") as jar:
            for name, data in files.items():
                jar.writestr(name, data)
        return path

    def test_identical_with_unicode_paths_and_stable_json(self):
        args = (SCRIPT, self.old, self.old, "--json")
        result = self.run_command(*args, code=0)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, self.run_command(*args, code=0).stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["decision"], "SAME_ARTIFACT")
        self.assertEqual(report["previous_sha256"], report["candidate_sha256"])
        self.assertEqual(report["changed"], [])
        self.assertEqual(report["schema_version"], 1)

    def test_changed_is_blocked_in_terminal(self):
        result = self.run_command(SCRIPT, self.old, self.demo / "changed.jar", code=1)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            "BLOCKED | migrations: 1 -> 1\n"
            "  changed: V1__books.sql\n"
            "No SQL was executed. Database compatibility is unknown.\n",
        )

    def test_append_requires_review_and_preserves_inputs(self):
        new = self.demo / "added.jar"
        before = {p: p.read_bytes() for p in self.demo.iterdir()}
        result = self.run_command(SCRIPT, self.old, new, "--json", code=3)
        body = json.loads(result.stdout)
        self.assertEqual(body["decision"], "REVIEW")
        self.assertEqual(body["unchanged"], ["V1__books.sql"])
        self.assertEqual(body["added"], ["V2__title.sql"])
        self.assertEqual(body["out_of_order"], [])
        self.assertEqual((body["previous_count"], body["candidate_count"]), (1, 2))
        self.assertEqual(before, {p: p.read_bytes() for p in self.demo.iterdir()})

    def test_loss_of_last_migration_is_blocked(self):
        new = self.make_candidate({"other.txt": "unrelated"})
        result = self.run_command(SCRIPT, self.old, new, "--json", code=1)
        self.assertEqual(json.loads(result.stdout)["removed"], ["V1__books.sql"])
        self.assertEqual(json.loads(result.stdout)["candidate_count"], 0)

    def test_new_destructive_sql_still_needs_review(self):
        with zipfile.ZipFile(self.old) as jar:
            name = jar.namelist()[0]
            data = jar.read(name)
        new = self.make_candidate(
            {name: data, "BOOT-INF/classes/db/migration/V2__drop.sql": "DROP TABLE books;"}
        )
        result = self.run_command(SCRIPT, self.old, new, code=3)
        self.assertIn("REVIEW", result.stdout)
        self.assertNotIn("DROP", result.stdout)

    def test_repackaged_jar_needs_review_even_when_sql_matches(self):
        with zipfile.ZipFile(self.old) as jar:
            name = jar.namelist()[0]
            data = jar.read(name)
        new = self.make_candidate({name: data, "other.txt": "unrelated"})
        report = json.loads(self.run_command(SCRIPT, self.old, new, "--json", code=3).stdout)
        self.assertEqual(report["decision"], "REVIEW")
        self.assertFalse(report["changed"] or report["added"] or report["removed"])

    def test_out_of_order_alone_blocks(self):
        with zipfile.ZipFile(self.old) as jar:
            name = jar.namelist()[0]
            data = jar.read(name)
        new = self.make_candidate(
            {name: data, "BOOT-INF/classes/db/migration/V0_8__gap.sql": "SELECT 0;"}
        )
        report = json.loads(self.run_command(SCRIPT, self.old, new, "--json", code=1).stdout)
        self.assertEqual(report["out_of_order"], ["V0_8__gap.sql"])
        self.assertEqual(report["removed"], [])

    def test_invalid_input_and_usage_return_json_on_stderr_only(self):
        bad = self.cwd / "corrupt.jar"
        bad.write_bytes(b"PRIVATE-SENTINEL")
        for args, stage in [
            ((), "arguments"),
            (("--unknown", self.old, self.old), "arguments"),
            ((self.cwd / "missing.jar", self.old), "previous"),
            ((self.old, bad), "candidate"),
        ]:
            with self.subTest(stage=stage):
                result = self.run_command(SCRIPT, *args, "--json", code=2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn(str(self.cwd), result.stderr)
                self.assertNotIn("PRIVATE-SENTINEL", result.stderr)
                error = json.loads(result.stderr)
                self.assertEqual((error["stage"], error["decision"]), (stage, "INVALID"))

    def test_demo_deterministic_and_cannot_overwrite(self):
        second = self.cwd / "second"
        self.run_command(DEMO, second, code=0)
        before = {p.name: p.read_bytes() for p in self.demo.iterdir()}
        self.assertEqual(before.keys(), {"previous.jar", "added.jar", "changed.jar"})
        self.assertEqual(before, {p.name: p.read_bytes() for p in second.iterdir()})
        self.run_command(DEMO, second, code=2)
        self.assertEqual(before, {p.name: p.read_bytes() for p in second.iterdir()})

    def test_help_and_plain_error(self):
        self.assertIn("--json", self.run_command(SCRIPT, "--help", code=0).stdout)
        result = self.run_command(SCRIPT, code=2)
        self.assertIn("--help", result.stderr)
        self.assertEqual(result.stdout, "")


class BoundaryTests(unittest.TestCase):
    def test_interrupt_and_unavailable_input(self):
        for failure, status in [(KeyboardInterrupt(), 130), (OSError("hidden"), 4)]:
            stderr = io.StringIO()
            with (
                patch.object(validator, "inspect_jar", side_effect=failure),
                contextlib.redirect_stderr(stderr),
            ):
                self.assertEqual(validator.main(["a.jar", "b.jar", "--json"]), status)
            self.assertNotIn("hidden", stderr.getvalue())
            if status == 4:
                self.assertEqual(json.loads(stderr.getvalue())["decision"], "ERROR")
