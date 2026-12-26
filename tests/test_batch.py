"""Batch removal checks using real Git worktrees and their on-disk indexes."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from wt_lastcopy import scan


class WorktreeFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lastcopy-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.main = self.root / "main"
        self.a = self.root / "task A"
        self.b = self.root / "任务 B"
        self.main.mkdir()

        # Keep user-specific Git settings and hooks out of these fixtures.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)

        def git(*args):
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                cwd=self.main, capture_output=True, check=True,
            )

        self.git = git
        git("init", "-q")
        git("config", "status.showUntrackedFiles", "no")
        (self.main / ".gitignore").write_bytes(b"cache/\n")
        (self.main / "reference").write_bytes(b"tracked data")
        git("add", ".gitignore", "reference")
        git("commit", "-qm", "fixture")
        for tree in (self.a, self.b):
            git("worktree", "add", "-q", "--detach", str(tree), "HEAD")
            (tree / "cache").mkdir()

    def inspect(self, *trees, limit=50):
        return scan(str(self.main), [str(t) for t in trees], limit=limit)

    def snapshot(self):
        # Includes the main and linked worktree indexes under main/.git.
        return {p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.root.rglob("*") if p.is_file()}


class BatchTests(WorktreeFixture):
    def test_batch_can_lose_what_either_removal_alone_preserves(self):
        data = b"private research notes"
        (self.a / "cache" / "初稿 1.txt").write_bytes(data)
        (self.b / "renamed.txt").write_bytes(data)
        before = self.snapshot()
        for tree in (self.a, self.b):
            single = self.inspect(tree)
            self.assertEqual(single["status"], "no_findings")
            self.assertEqual(single["summary"]["matched_files"], 1)

        report = self.inspect(self.a, self.b)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn(data.decode(), json.dumps(report))
        self.assertEqual(report["status"], "review")
        summary = report["summary"]
        self.assertEqual(summary["at_risk_groups"], 1)
        self.assertEqual(summary["batch_only_groups"], 1)
        self.assertEqual(summary["rescue_bytes"], len(data))
        self.assertEqual(summary["matched_files"], 0)
        group, = report["groups"]
        self.assertTrue(group["batch_only"])
        self.assertEqual(group["bytes"], len(data))
        self.assertIn(group["rescue"], group["copies"])
        self.assertCountEqual(
            [(Path(c["worktree"]), c["path"], c["kind"]) for c in group["copies"]],
            [(self.a, "cache/初稿 1.txt", "ignored"), (self.b, "renamed.txt", "untracked")],
        )

    def test_names_do_not_decide_whether_bytes_survive(self):
        (self.a / "same.txt").write_bytes(b"red")
        (self.main / "same.txt").write_bytes(b"tan")
        (self.a / "duplicate").write_bytes(b"red")
        (self.a / "cache" / "snapshot").write_bytes(b"tracked data")
        (self.b / "notes").write_bytes(b"keep")
        (self.main / "moved").write_bytes(b"keep")
        report = self.inspect(self.a, self.b)
        self.assertEqual(report["summary"]["matched_files"], 2)
        self.assertEqual(report["summary"]["rescue_bytes"], 3)
        group, = report["groups"]
        self.assertFalse(group["batch_only"])
        self.assertCountEqual([c["path"] for c in group["copies"]], ["same.txt", "duplicate"])

    def test_limit_does_not_change_totals(self):
        for name in ("one", "two", "six"):
            (self.a / name).write_bytes(name.encode())
        report = self.inspect(self.a, limit=1)
        self.assertTrue(report["truncated"])
        self.assertEqual(len(report["groups"]), 1)
        self.assertEqual(report["summary"]["at_risk_groups"], 3)
        self.assertEqual(report["summary"]["rescue_bytes"], 9)

    def test_rejects_non_worktree_targets(self):
        for target in (self.main, self.a / "cache", self.root, self.root / "missing"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.inspect(self.b, target)
