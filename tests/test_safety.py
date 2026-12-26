import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from test_batch import WorktreeFixture


class SafetyTests(WorktreeFixture):
    def test_nested_worktree_is_not_its_own_backup(self):
        nested = self.main / ".claude" / "worktrees" / "writer"
        self.git("worktree", "add", "--detach", str(nested), "HEAD")
        (nested / "scratch").write_bytes(b"local")
        report = self.inspect(nested)
        self.assertEqual(report["summary"]["rescue_bytes"], 5)
        self.assertEqual(report["status"], "review")

    def test_no_duplicate_or_empty_targets(self):
        for paths in ([], [self.a, self.a]):
            with self.assertRaises(ValueError):
                self.inspect(*paths)

    def test_changed_tracked_file_warns(self):
        (self.a / "reference").write_bytes(b"edit")
        report = self.inspect(self.a)
        self.assertEqual(report["status"], "review")
        self.assertTrue(report["warnings"])
        self.assertFalse(report["groups"])

    def test_missing_worktree_prevents_a_clean_report(self):
        self.b.rename(self.root / "elsewhere")
        self.assertEqual(self.inspect(self.a)["status"], "incomplete")

    def test_locked_target_warns(self):
        self.git("worktree", "lock", str(self.a))
        report = self.inspect(self.a)
        self.assertEqual(report["status"], "review")
        self.assertIn("Locked", report["warnings"][0])

    def test_unreadable_and_changing_files_are_incomplete(self):
        (self.a / "notes").write_bytes(b"private")
        with patch("wt_lastcopy._digest", side_effect=PermissionError):
            report = self.inspect(self.a)
        self.assertEqual(report["status"], "incomplete")
        self.assertTrue(report["warnings"])

    def test_symlink_never_counts_as_a_retained_copy(self):
        source = self.a / "note"
        source.write_bytes(b"data")
        def link(path, dest):
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(str(dest), str(path))
            else:
                path.symlink_to(dest, target_is_directory=True)

        link(self.main / "link", self.a)
        report = self.inspect(self.a)
        self.assertEqual(report["summary"]["matched_files"], 0)
        link(self.a / "loop", self.main)
        self.assertEqual(self.inspect(self.a)["status"], "incomplete")

    def test_keep_suggestion_covers_all_bytes(self):
        (self.a / "one").write_bytes(b"one")
        (self.b / "two").write_bytes(b"one")
        (self.b / "three").write_bytes(b"three")
        self.assertEqual(self.inspect(self.a, self.b, limit=1)["keep_worktrees"], [str(self.b)])

    def test_cli_exit_codes_and_json(self):
        script = Path(__file__).resolve().parents[1] / "wt_lastcopy.py"

        def run(target, code):
            result = subprocess.run(
                [sys.executable, "-B", str(script), "scan", "--json", str(target)],
                cwd=self.main, capture_output=True,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout)

        self.assertEqual(run(self.a, 0)["status"], "no_findings")
        (self.a / "empty").touch()
        self.assertEqual(run(self.a, 1)["summary"]["at_risk_groups"], 1)
        self.assertEqual(run(self.main, 2)["status"], "incomplete")
