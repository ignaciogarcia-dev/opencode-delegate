"""Working-tree snapshots via a temporary index, so the user's index and refs stay untouched."""
from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
from pathlib import Path


def _git(repo: Path, *args: str, env: dict | None = None, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=300,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", **(env or {})})
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def is_repo(path: Path) -> bool:
    return _git(path, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"


def snapshot(repo: Path) -> str:
    fd, index = tempfile.mkstemp(prefix="ocdelegate-index-")
    os.close(fd)
    os.unlink(index)
    env = {"GIT_INDEX_FILE": index}
    try:
        if _git(repo, "rev-parse", "--verify", "-q", "HEAD", check=False).strip():
            _git(repo, "read-tree", "HEAD", env=env)
        _git(repo, "add", "-A", "--", ".", env=env)
        return _git(repo, "write-tree", env=env).strip()
    finally:
        for p in (index, index + ".lock"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(p)


def diff(repo: Path, a: str, b: str) -> tuple[str, list[str]]:
    patch = _git(repo, "diff", "--binary", "--no-color", a, b)
    stats = {}
    for line in _git(repo, "diff", "--numstat", a, b).splitlines():
        added, removed, path = line.split("\t", 2)
        stats[path] = f"+{added} -{removed}"
    files = []
    for line in _git(repo, "diff", "--name-status", a, b).splitlines():
        parts = line.split("\t")
        files.append(f"{parts[0]} {parts[-1]} {stats.get(parts[-1], '')}".strip())
    return patch, files
