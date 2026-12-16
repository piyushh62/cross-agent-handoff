"""Read-only inspection of the project workspace via git.

Nothing here modifies the repository: no commits, stashes, resets or index
changes. Every git call is a plumbing/porcelain *read*.
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .models import ChangeType, FileChange, WorkspaceSnapshot
from .security import SENSITIVE_FILE_GLOBS, is_sensitive_path

MAX_DIFF_BYTES = 2_000_000
_GIT_TIMEOUT = 60


class GitError(RuntimeError):
    pass


@dataclass
class RawDiff:
    text: str
    truncated: bool
    excluded_files: list[str]


def _run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-c", "core.quotepath=off", "-c", "color.ui=never", *args]
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=_GIT_TIMEOUT)
    except FileNotFoundError as e:  # git not installed
        raise GitError("git executable not found") from e
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return None


class WorkspaceInspector:
    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()
        self.root, self.is_git_repo = self._find_root()

    def _find_root(self) -> tuple[Path, bool]:
        try:
            proc = _run_git(self.path, "rev-parse", "--show-toplevel", check=False)
        except GitError:
            return self.path, False
        if proc.returncode != 0:
            return self.path, False
        return Path(proc.stdout.decode("utf-8").strip()).resolve(), True

    # ------------------------------------------------------------------ #
    def branch(self) -> str | None:
        if not self.is_git_repo:
            return None
        proc = _run_git(self.root, "symbolic-ref", "--short", "-q", "HEAD", check=False)
        if proc.returncode == 0:
            return proc.stdout.decode().strip() or None
        return None  # detached HEAD

    def head(self) -> str | None:
        if not self.is_git_repo:
            return None
        proc = _run_git(self.root, "rev-parse", "--verify", "-q", "HEAD", check=False)
        return proc.stdout.decode().strip() if proc.returncode == 0 else None

    def changes(self) -> list[FileChange]:
        """Parse ``git status --porcelain=v1 -z`` into FileChange records."""
        if not self.is_git_repo:
            return []
        out = _run_git(self.root, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        entries = out.decode("utf-8", "replace").split("\0")
        result: list[FileChange] = []
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if len(entry) < 4:
                continue
            xy, path = entry[:2], entry[3:]
            original: str | None = None
            if "R" in xy or "C" in xy:
                original = entries[i] if i < len(entries) else None
                i += 1
            ctype = _classify(xy)
            sha = None if ctype == "deleted" else _sha256_file(self.root / path)
            result.append(
                FileChange(
                    path=path,
                    change_type=ctype,
                    original_path=original,
                    sha256=sha,
                    sensitive=is_sensitive_path(path),
                )
            )
        result.sort(key=lambda c: c.path)
        return result

    def diff(self) -> RawDiff:
        """Diff of tracked changes (staged + unstaged) against HEAD, excluding
        sensitive files. Untracked files are listed in ``changes`` but their
        contents are not embedded; the receiving agent reads them from disk."""
        if not self.is_git_repo:
            return RawDiff("", False, [])
        excludes = [f":(exclude,glob,icase)**/{g}" for g in SENSITIVE_FILE_GLOBS]
        base = ["diff", "--no-ext-diff", "--no-textconv", "--find-renames"]
        if self.head():
            proc = _run_git(self.root, *base, "HEAD", "--", ".", *excludes)
        else:  # repository without commits: show staged content
            proc = _run_git(self.root, *base, "--cached", "--", ".", *excludes)
        raw = proc.stdout
        truncated = len(raw) > MAX_DIFF_BYTES
        if truncated:
            raw = raw[:MAX_DIFF_BYTES]
        excluded = [c.path for c in self.changes() if c.sensitive]
        return RawDiff(raw.decode("utf-8", "replace"), truncated, excluded)

    def snapshot(self) -> WorkspaceSnapshot:
        return WorkspaceSnapshot(
            working_directory=str(self.root),
            is_git_repo=self.is_git_repo,
            git_branch=self.branch(),
            head_commit=self.head(),
            changes=self.changes(),
            captured_at=datetime.now(UTC),
        )


def _classify(xy: str) -> ChangeType:
    if xy == "??":
        return "untracked"
    if "U" in xy or xy in ("AA", "DD"):
        return "conflicted"
    if "R" in xy or "C" in xy:
        return "renamed"
    if "D" in xy:
        return "deleted"
    if xy[0] == "A":
        return "added"
    return "modified"
