"""Repository-bound PreToolUse hook for Codex and Claude Code. Never runs the proposed command."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def config(client, repo):
    """Return a mergeable JSON fragment. Installation and trust belong to the user."""
    from wt_lastcopy import list_worktrees

    root = Path(repo).resolve(strict=True)
    main = list_worktrees(str(root))[0]
    if main["bare"] or root != Path(main["path"]).resolve(strict=True):
        raise ValueError("Specify the trusted main checkout root with --repo.")
    argv = [Path(sys.executable).as_posix(), "-I", "-B", "-S",
            Path(__file__).resolve().as_posix(), client, root.as_posix()]
    handler = dict(type="command", command=shlex.join(argv), timeout=90)
    matcher = "^Bash$"
    if client == "codex":
        handler["onFailure"] = "block"
        if os.name == "nt":
            handler["commandWindows"] = "& " + " ".join(
                "'" + arg.replace("'", "''") + "'" for arg in argv)
    else:
        matcher = "^(Bash|PowerShell|ExitWorktree)$"
    return {"hooks": {"PreToolUse": [dict(matcher=matcher, hooks=[handler])]}}


# A deliberately small literal grammar shared by Bash and PowerShell.
# A complex line containing a visible removal is refused, never interpreted.
_WORD = r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s;&|<>()'"]+)"""
_REMOVE = re.compile(
    rf"git(?:\.exe)?(?:[ \t]+-C[ \t]+(?P<dir>{_WORD}))?"
    rf"[ \t]+worktree[ \t]+remove(?:[ \t]+(?:--force|-ff?))*"
    rf"(?:[ \t]+--)?[ \t]+(?P<path>{_WORD})",
    re.ASCII | re.IGNORECASE,
)
_UNSUPPORTED = ("Cannot resolve this removal safely. Use a separate literal "
                "git worktree remove command with a full path for each target.")


def _literal(token, powershell):
    if token.startswith(("'", '"')):
        token = token[1:-1]
    if (any(ch in token for ch in "$\x60*?[]{}!%#~\0") or token.startswith("-")
            or ("\\" in token and not powershell)
            or (os.name == "nt" and token.startswith(("/", "\\")))):
        raise ValueError(_UNSUPPORTED)
    return token


def _commands(command, powershell):
    if not isinstance(command, str):
        raise ValueError("Missing command.")
    plain = re.sub(r"""['"]|[\\\x60]\r?\n""", "", command)
    if not re.search(r"\bgit(?:\.exe)?\s", plain, re.I) or not re.search(
            r"\bworktree\s+remove\b", plain, re.I):
        return []
    if re.fullmatch(r"(?:echo|printf|Write-Output)\s+[^$;&|\r\n\x60()]+", command, re.I):
        return []
    calls = []
    for line in re.split(r"&&|;|\r?\n", command.strip()):
        if not line.strip():
            continue
        match = _REMOVE.fullmatch(line.strip())
        if not match:
            raise ValueError(_UNSUPPORTED)
        directory, target = match.groups()
        calls.append((_literal(directory, powershell) if directory else ".",
                      _literal(target, powershell)))
    return calls


def _request(event, client):
    if event["hook_event_name"] != "PreToolUse":
        raise ValueError("Unexpected hook event.")
    name = event["tool_name"]
    args = event["tool_input"]
    if name == "ExitWorktree":
        if args["action"] == "keep":
            return None
        if args["action"] != "remove":
            raise ValueError("Unknown ExitWorktree action.")
        return {"cwd": event["cwd"], "exit": True}
    if name not in ("Bash", "PowerShell"):
        return None
    calls = _commands(args["command"], name == "PowerShell" or
                      (client == "codex" and os.name == "nt"))
    if calls:
        return {"cwd": event["cwd"], "calls": calls}


def _inspect(repo, request):
    # Isolated Python (-I -S) ignores PYTHONPATH, the working directory and user site files.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from wt_lastcopy import list_worktrees, scan

    trees = list_worktrees(repo, _with_locks=True)
    main = Path(trees[0]["path"])
    if trees[0]["bare"] or main != Path(repo):
        raise ValueError("The configured main checkout has changed.")
    cwd = Path(request["cwd"])
    if not cwd.is_absolute():
        raise ValueError("Missing absolute working directory.")
    roots = {Path(t["path"]) for t in trees if not t["bare"]}

    def checkout(directory):
        here = directory.resolve(strict=True)
        for parent in (here, *here.parents):
            if parent in roots:
                return parent
            if (parent / ".git").exists():
                break
        raise ValueError("The command is outside the configured repository.")

    session_lock = None
    if request.get("exit"):
        active = checkout(cwd)
        if active == main:
            raise ValueError("Cannot identify an active linked checkout.")
        # ExitWorktree supplies no path. Only recognize the exact active Claude lock.
        # Without it, include every linked tree since a prior cd can change cwd.
        targets = roots - {main}
        pid = os.environ.get("CLAUDE_PID", "")
        expected = f"claude session {active.name} (pid {pid})"
        if pid.isdecimal() and any(Path(t["path"]) == active and t["lock_reason"] == expected
                                   for t in trees):
            session_lock = (active, expected)
            targets = {active}
    else:
        targets = set()
        for directory, target in request["calls"]:
            here = (cwd / directory).resolve(strict=True)
            checkout(here)
            raw = here / target
            path = Path(os.path.abspath(raw))
            if path not in roots or path == main or raw.resolve(strict=True) != path:
                raise ValueError(_UNSUPPORTED)
            targets.add(path)
    report = scan(repo, sorted(map(str, targets)), limit=200, _session_lock=session_lock)
    if list_worktrees(repo, _with_locks=True) != trees:
        return "The worktree list or a lock changed during the check. Retry the scan."
    if report["truncated"]:
        return "The report was truncated. Review the full batch with wt-lastcopy scan --all."
    if report["status"] != "no_findings" or report["warnings"]:
        s = report["summary"]
        return (f"{s['at_risk_groups']} at-risk groups, {s['batch_only_groups']} batch-only, "
                f"{s['rescue_bytes']} bytes, {s['warnings']} warnings. "
                "Preserve the data and review the full batch with wt-lastcopy scan --all.")
    # Two concurrent hook calls could each see the other target as a surviving copy.
    if any(Path(m["retained"]["worktree"]) != main for m in report["matches"]):
        return "A copy depends on another linked worktree. Preserve it outside the cleanup first."


def _check(event, client, repo):
    request = _request(event, client)
    if not request:
        return None
    # Finish before the host timeout so scan failures produce an explicit denial.
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()), "_scan", repo],
        input=json.dumps(request).encode(), capture_output=True, check=True, timeout=60,
    )
    return json.loads(child.stdout)["reason"]


def main():
    try:
        client, repo = sys.argv[1:]
        event = json.load(sys.stdin.buffer)
        if client == "_scan":
            try:
                reason = _inspect(repo, event)
            except (OSError, ValueError, subprocess.SubprocessError):
                reason = "Cannot verify this repository or target. Check the full worktree paths."
            print(json.dumps({"reason": reason}))
            return
        reason = _check(event, client, repo)
    except ValueError as exc:
        reason = _UNSUPPORTED if str(exc) == _UNSUPPORTED else "Cannot verify the hook request."
    except Exception:
        reason = "The check failed or timed out. Inspect the repository before retrying."
    if reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "wt-lastcopy blocked removal. " + reason,
        }}))
    else:
        print("{}")  # No decision. Never grant permissions or rewrite the proposed command.


if __name__ == "__main__":
    main()
