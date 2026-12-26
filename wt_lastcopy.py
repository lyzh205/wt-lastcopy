"""Read-only batch removal preview for Git worktrees. Python 3.10+."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

__version__ = "0.2.0"


def _git(root, *args):
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(name, None)
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
             "-C", str(root), *args],
            env=env, capture_output=True, timeout=90, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot run git {args[0]} in {root}. Check Git and the path.") from exc
    if result.returncode or result.stderr.strip():
        raise ValueError(f"Git reported a problem running {args[0]} in {root}. Inspect manually.")
    return result.stdout.decode("utf-8")


def list_worktrees(repo: str, *, _with_locks=False) -> list[dict]:
    data = _git(repo, "worktree", "list", "--porcelain", "-z")
    trees = []
    for block in data.split("\0\0"):
        if not block:
            continue
        record = dict(field.partition(" ")[::2] for field in block.split("\0"))
        root = Path(record["worktree"])
        if not root.is_absolute():
            raise ValueError("Expected absolute Git worktree paths")
        trees.append(dict(path=str(root), main=not trees, locked="locked" in record,
                          bare="bare" in record, prunable="prunable" in record))
        if _with_locks:
            trees[-1]["lock_reason"] = record.get("locked")
    if not trees:
        raise ValueError("No registered worktrees found")
    return trees


def _linked(st):
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400


def _stamp(st):
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino


def _digest(path, before):
    """Read a stable regular file only. Concurrent edits invalidate the observation."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, flags), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or _stamp(st) != _stamp(before):
            raise OSError("Changed before read")
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
        if f.tell() != st.st_size or _stamp(os.fstat(f.fileno())) != _stamp(st):
            raise OSError("Changed while reading")
    if _stamp(path.lstat()) != _stamp(st):
        raise OSError("Replaced during read")
    return st.st_size, digest.digest()


def _files(root, roots, problems, *, target):
    # Walk the filesystem so inaccessible paths are explicit, even inside ignored dirs.
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            if _linked(folder.lstat()):
                raise OSError("Linked folder")
            if folder != root:
                try:
                    (folder / ".git").lstat()
                except FileNotFoundError:
                    pass
                else:
                    if target:
                        problems.append(f"Nested repository skipped: {folder}")
                    continue
            with os.scandir(folder) as entries:
                paths = sorted(Path(e.path) for e in entries if os.path.normcase(e.name) != ".git")
        except OSError:
            problems.append(f"Cannot inspect directory: {folder}")
            continue
        for path in paths:
            if path in roots:
                continue  # A linked worktree may be physically inside the main checkout.
            try:
                st = path.lstat()
            except OSError:
                problems.append(f"Cannot stat: {path}")
                continue
            if _linked(st) or getattr(st, "st_file_attributes", 0) & 0x441000:
                if target:
                    problems.append(f"Link or offline entry skipped: {path}")
            elif stat.S_ISDIR(st.st_mode):
                pending.append(path)
            elif stat.S_ISREG(st.st_mode):
                yield path, st
            elif target:
                problems.append(f"Special file skipped: {path}")


def _cover(groups):
    # Greedy set cover on worktree names. Reuse a tree when it holds several groups.
    remaining = [{copy["worktree"] for copy in group["copies"]} for group in groups]
    chosen = []
    while remaining:
        hits = Counter(root for choices in remaining for root in choices)
        best = min(hits, key=lambda root: (-hits[root], root))
        chosen.append(best)
        remaining = [choices for choices in remaining if best not in choices]
    return chosen


def _common(root):
    return Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
                .removesuffix("\n")).resolve(strict=True)


def scan(repo: str, targets: list[str], limit: int = 50, *, _session_lock=None) -> dict:
    """Compare all proposed removals against the worktrees that would remain."""
    if not targets or not isinstance(targets, list) or type(limit) is not int or limit < 1:
        raise ValueError("Supply worktree paths and a positive report limit")
    trees = list_worktrees(repo, _with_locks=True)
    roots = {Path(t["path"]): t for t in trees if not t["bare"]}
    requested = {Path(os.path.abspath(p)) for p in targets if p}
    if len(requested) != len(targets):
        raise ValueError("Empty or duplicate worktree path")
    if any(root not in roots or roots[root]["main"] for root in requested):
        raise ValueError("Targets must be registered linked worktree roots. See 'list'.")
    if any(r in p.parents for r in requested for p in roots):
        raise ValueError("A target contains another registered worktree. Review manually.")

    common = _common(repo)
    problems, warnings = [], []
    valid = []
    for root, tree in roots.items():
        try:
            if (_linked(root.lstat()) or tree["prunable"] or not (root / ".git").exists()
                    or _common(root) != common or _git(root, "rev-parse", "--show-prefix") != "\n"):
                raise ValueError("Invalid root")
        except (OSError, ValueError):
            problems.append(f"Unavailable or invalid worktree: {root}")
            continue
        valid.append(root)
        if root in requested and tree["locked"] and (root, tree["lock_reason"]) != _session_lock:
            warnings.append(f"Locked worktree: {root}")

    buckets = defaultdict(list)
    sizes = set()
    for root in valid:
        if root not in requested:
            continue
        try:
            if _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no",
                    "--ignore-submodules=all"):
                warnings.append(f"Review tracked or staged changes separately: {root}")
            tracked = set(_git(root, "ls-files", "--cached", "-z").split("\0"))
            ignored = set(_git(root, "ls-files", "--others", "--ignored",
                               "--exclude-standard", "-z").split("\0"))
        except ValueError as exc:
            problems.append(str(exc))
            continue
        for path, st in _files(root, roots, problems, target=True):
            rel = path.relative_to(root).as_posix()
            if rel in tracked:
                continue
            try:
                key = _digest(path, st)
            except OSError:
                problems.append(f"Unreadable or changing file: {path}")
                continue
            kind = "ignored" if rel in ignored else "untracked"
            buckets[key].append(dict(worktree=str(root), path=rel, kind=kind))
            sizes.add(st.st_size)

    witnesses = {}
    for root in valid:
        if root in requested or len(witnesses) == len(buckets):
            continue
        for path, st in _files(root, roots, problems, target=False):
            if st.st_size not in sizes:
                continue
            try:
                key = _digest(path, st)
            except OSError:
                problems.append(f"Unreadable or changing file: {path}")
                continue
            if key in buckets and key not in witnesses:
                witnesses[key] = (path, st, root)
                if len(witnesses) == len(buckets):
                    break

    groups, matches = [], []
    matched_files = 0
    for key, copies in buckets.items():
        if key in witnesses:
            path, st, root = witnesses[key]
            try:
                if _stamp(path.lstat()) != _stamp(st):
                    raise OSError("Copy changed")
            except OSError:
                problems.append(f"Retained copy changed: {path}")
            else:
                matched_files += len(copies)
                if len(matches) < limit:
                    matches.append(dict(source=copies[0], count=len(copies),
                                        retained=dict(worktree=str(root), path=path.relative_to(root).as_posix())))
                continue
        batch_only = len({item["worktree"] for item in copies}) > 1
        groups.append(dict(bytes=key[0], batch_only=batch_only, copies=copies,
                           copy_count=len(copies)))
    groups.sort(key=lambda g: (not g["batch_only"], -g["bytes"]))
    keep = _cover(groups)
    rank = {name: i for i, name in enumerate(keep)}
    truncated = len(groups) > limit or len(buckets) - len(groups) > limit
    for g in groups[:limit]:
        g["copies"].sort(key=lambda c: (rank.get(c["worktree"], len(rank)), c["path"]))
        g["rescue"] = g["copies"][0]
        if len(g["copies"]) > limit:
            g["copies"] = g["copies"][:limit]
            truncated = True
    if list_worktrees(repo, _with_locks=True) != trees:
        problems.append("Worktree list changed. Repeat the scan.")
    notices = problems + warnings
    status = "incomplete" if problems else "review" if groups or warnings else "no_findings"
    return dict(
        status=status, targets=sorted(map(str, requested)), warnings=notices[:limit],
        truncated=truncated or len(notices) > limit,
        summary=dict(at_risk_groups=len(groups), batch_only_groups=sum(g["batch_only"] for g in groups),
                     rescue_bytes=sum(g["bytes"] for g in groups), matched_files=matched_files,
                     examined_files=sum(len(v) for v in buckets.values()), warnings=len(notices)),
        keep_worktrees=keep, groups=groups[:limit], matches=matches,
        scope="Only observed file bytes in registered worktrees. No result authorizes deletion.",
    )


def _render(report):
    summary = report["summary"]
    print(f"{report['status'].upper()}  |  {summary['at_risk_groups']} at-risk groups"
          f"  |  {summary['batch_only_groups']} batch-only"
          f"  |  {summary['rescue_bytes']:,} bytes to preserve once")
    for message in report["warnings"]:
        print("! " + repr(message))
    for group in report["groups"]:
        label = "BATCH" if group["batch_only"] else "LOCAL"
        print(f"\n[{label}] {group['bytes']:,} bytes, {group['copy_count']} copies in the plan")
        for copy in group["copies"]:
            mark = "*" if copy == group["rescue"] else " "
            print(f"  {mark} {copy['kind']:9} {str(Path(copy['worktree']) / copy['path'])!r}")
    if report["groups"]:
        print("\n* One example to preserve per distinct content group.")
    if report["keep_worktrees"]:
        print("Keep together to cover these bytes:", ", ".join(map(repr, report["keep_worktrees"])))
    print(f"Files with a retained byte match: {summary['matched_files']}")
    for match in report["matches"]:
        kept = match["retained"]
        print(f"  {match['source']['path']!r} -> {str(Path(kept['worktree']) / kept['path'])!r}")
    if report["truncated"]:
        print("Details truncated. Rerun with --all and review locally.")
    print(report["scope"])


def _demo():
    """Exercise the actual scanner in an isolated, disposable Git repository."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    with tempfile.TemporaryDirectory(prefix="wt-lastcopy-demo-") as tmp:
        base = Path(tmp).resolve()
        repo, a, b = (base / name for name in ("main", "writer", "reviewer"))
        repo.mkdir()

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Demo", "-c", "user.email=demo@example.org",
                            *args], cwd=repo, env=env, check=True, capture_output=True)

        (repo / ".gitignore").write_bytes(b"drafts/\n")
        git("init", "-q")
        git("add", ".gitignore")
        git("commit", "-qm", "demo")
        for tree in (a, b):
            git("worktree", "add", "-q", "--detach", str(tree), "HEAD")
        (a / "drafts").mkdir()
        (a / "drafts" / "notes.txt").write_bytes(b"only in these two trees")
        (b / "renamed.txt").write_bytes(b"only in these two trees")
        print("Preview each worktree separately")
        for tree in (a, b):
            one = scan(str(repo), [str(tree)])
            print(f"  {tree.name}: {one['summary']['at_risk_groups']} at-risk groups")
        print("\nPreview both in the same plan")
        together = scan(str(repo), [str(a), str(b)])
        _render(together)
        return 0 if together["summary"]["batch_only_groups"] == 1 else 2


def main():
    parser = argparse.ArgumentParser(prog="wt-lastcopy", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("demo", help="try two temporary worktrees without touching your repo")
    hook = commands.add_parser("hook-config", help="print a project PreToolUse configuration")
    hook.add_argument("client", choices=("codex", "claude"))
    hook.add_argument("--repo", required=True, help="absolute path to the trusted main checkout")
    for cmd, help_text in [("list", "list registered worktree roots"),
                           ("scan", "preview an entire proposed removal batch"),
                           ("mcp", "serve the two read-only MCP tools over stdio")]:
        sub = commands.add_parser(cmd, help=help_text)
        sub.add_argument("--repo", default=".", required=cmd == "mcp", help="trusted Git repository")
        if cmd != "mcp":
            sub.add_argument("--json", action="store_true")
        if cmd == "scan":
            sub.add_argument("targets", nargs="+", help="linked worktree root paths")
            flags = sub.add_mutually_exclusive_group()
            flags.add_argument("--limit", default=50, type=int, help="max details per section")
            flags.add_argument("--all", action="store_true", help="include all details")
    args = parser.parse_args()
    try:
        if args.cmd == "demo":
            return _demo()
        if args.cmd == "hook-config":
            try:
                from lastcopy_hook import config
            except ImportError:
                parser.error("Hook support needs the package or full repository checkout.")
            print(json.dumps(config(args.client, args.repo), indent=2))
            return 0
        if args.cmd == "mcp":
            try:
                from lastcopy_mcp import serve
            except ImportError:
                parser.error("Install the MCP extra using python -m pip install '.[mcp]'")
            list_worktrees(args.repo)
            serve(args.repo)
            return 0
        if args.cmd == "list":
            trees = list_worktrees(args.repo)
            if args.json:
                print(json.dumps(trees))
            else:
                for tree in trees:
                    flags = ", ".join(k for k, v in tree.items() if v is True)
                    print(f"{tree['path']!r}  {flags}")
            return 0
        report = scan(args.repo, args.targets, sys.maxsize if args.all else args.limit)
        if args.json:
            print(json.dumps(report))
        else:
            _render(report)
        return {"no_findings": 0, "review": 1, "incomplete": 2}[report["status"]]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "incomplete", "error": str(exc)}))
        else:
            print(f"wt-lastcopy: {str(exc)!r}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
