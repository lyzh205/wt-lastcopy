"""Real Git fixtures and stdio requests for both PreToolUse integrations."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import lastcopy_hook as hook
from test_batch import WorktreeFixture


def event(command, cwd, name="Bash"):
    args = {"action": command} if name == "ExitWorktree" else {"command": command}
    return dict(hook_event_name="PreToolUse", tool_name=name, tool_input=args, cwd=str(cwd))


def invoke(payload, repo, client="codex"):
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", hook.__file__, client, str(repo)],
        input=json.dumps(payload).encode(), capture_output=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


def denial(response):
    detail = response["hookSpecificOutput"]
    assert detail["hookEventName"] == "PreToolUse" and detail["permissionDecision"] == "deny"
    assert "updatedInput" not in detail
    return detail["permissionDecisionReason"]


class HookTests(WorktreeFixture):
    def command(self, root):
        return f'git worktree remove --force -- "{root.as_posix()}"'

    def test_both_clients_deny_ignored_copy_and_preserve_every_file(self):
        (self.a / "cache" / "sensitive.txt").write_bytes(b"only here")
        before = self.snapshot()
        for client in ("codex", "claude"):
            result = invoke(event(self.command(self.a), self.main), self.main, client)
            reason = denial(result)
            self.assertIn("1 at-risk", reason)
            self.assertNotIn("sensitive", reason)
            self.assertNotIn("only here", reason)
        self.assertEqual(before, self.snapshot())

    def test_batch_and_concurrent_removals(self):
        for tree in (self.a, self.b):
            (tree / "cache" / (tree.name + ".txt")).write_bytes(b"renamed")
        cmd = self.command(self.a) + " && " + self.command(self.b)
        self.assertIn("1 batch-only", denial(invoke(event(cmd, self.main), self.main)))
        single = event(self.command(self.a), self.main)
        self.assertIn("another linked worktree", denial(invoke(single, self.main)))
        (self.main / "preserved").write_bytes(b"renamed")
        self.assertEqual(invoke(single, self.main), {})

    def test_git_C_relative_paths_and_host_approval_are_preserved(self):
        cmd = f'git -C "{self.main.as_posix()}" worktree remove -f "../任务 B"'
        self.assertEqual(invoke(event(cmd, self.root, "PowerShell"), self.main, "claude"), {})
        self.assertTrue(self.b.is_dir())
        (self.b / "reference").write_bytes(b"unsaved")
        self.assertIn("1 warnings", denial(invoke(event(cmd, self.root), self.main)))

    def test_user_lock_and_wrong_session_are_never_ignored(self):
        self.git("worktree", "lock", "--reason", "manual", str(self.a))
        remove = event("remove", self.a, "ExitWorktree")
        self.assertIn("1 warnings", denial(invoke(remove, self.main, "claude")))
        self.git("worktree", "unlock", str(self.a))
        self.git("worktree", "lock", "--reason", "claude session task A (pid 4242)", str(self.a))
        with patch.dict(os.environ, CLAUDE_PID="3333"):
            self.assertIn("1 warnings", denial(invoke(remove, self.main, "claude")))
        with patch.dict(os.environ, CLAUDE_PID="4242"):
            self.assertEqual(invoke(remove, self.main, "claude"), {})
            self.assertIn("1 warnings", denial(invoke(event(self.command(self.a), self.main), self.main)))
            (self.a / "cache" / "last").write_bytes(b"only copy")
            self.assertIn("1 at-risk", denial(invoke(remove, self.main, "claude")))
        self.assertEqual(self.inspect(self.a)["summary"]["warnings"], 1)

    def test_unknown_repository_and_malformed_request_are_denied(self):
        denial(invoke(event(self.command(self.a), self.root), self.main))
        denial(invoke(event(self.command(self.main), self.main), self.main))
        denial(invoke({"hook_event_name": "PreToolUse"}, self.main))

    def test_truncated_matches_require_review_even_if_all_have_main_copies(self):
        for index in range(201):
            for root in (self.a / "cache", self.main):
                (root / f"file-{index}").write_bytes(str(index).encode())
        reason = denial(invoke(event(self.command(self.a), self.main), self.main))
        self.assertIn("truncated", reason)

    def test_config_is_pinned_and_read_only(self):
        before = self.snapshot()
        for client in ("codex", "claude"):
            rule, = hook.config(client, self.main)["hooks"]["PreToolUse"]
            handler, = rule["hooks"]
            self.assertIn(self.main.as_posix(), handler["command"])
            self.assertIn("-I", handler["command"])
            if client == "codex":
                self.assertEqual(handler["onFailure"], "block")
                if os.name == "nt":
                    self.assertTrue(handler["commandWindows"].startswith("& "))
            else:
                self.assertIn("ExitWorktree", rule["matcher"])
        self.assertEqual(before, self.snapshot())


class ProtocolTests(unittest.TestCase):
    def test_unrelated_operations_do_not_start_a_scan(self):
        with patch.object(subprocess, "run") as worker:
            for cmd in ("git status", "git worktree list", "git worktree prune",
                        "echo 'git worktree remove ../a'", "git worktree add ../b"):
                self.assertIsNone(hook._check(event(cmd, "."), "codex", "."))
            self.assertIsNone(hook._check(event("keep", ".", "ExitWorktree"), "claude", "."))
            worker.assert_not_called()

    def test_ambiguous_removals_are_never_evaluated(self):
        with patch.object(subprocess, "run") as worker:
            for cmd in ("git worktree remove $target", "git worktree remove $(pwd)",
                        "cd ../a && git worktree remove ../b",
                        "git worktree remove ../b | cat", "bash -c 'git worktree remove ../b'"):
                with self.assertRaises(ValueError):
                    hook._check(event(cmd, "."), "codex", ".")
            worker.assert_not_called()

    def test_scan_timeout_denies_instead_of_granting_access(self):
        payload = event("git worktree remove ../a", ".")
        with patch.object(hook.sys, "argv", ["hook", "codex", "."]), \
                patch.object(hook.json, "load", return_value=payload), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("scan", 60)), \
                patch("builtins.print") as output:
            hook.main()
        self.assertIn("timed out", denial(json.loads(output.call_args.args[0])))
