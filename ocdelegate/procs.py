from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# opencode's bash tool uses setsid, so job processes are tracked by an env marker, not by group.
MARKER_VAR = "OPENCODE_DELEGATE_MARK"


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else "…\n" + text[-limit:]


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _stat(pid: int | str) -> list[str] | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError):
        return None


def pid_alive(pid: int | None) -> bool:
    st = _stat(pid) if pid else None
    return bool(st) and st[0] != "Z"


def proc_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return ""


def _live_pids():
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            st = _stat(entry)
            if st and st[0] != "Z":
                yield int(entry), st


def group_members(pgid: int) -> list[int]:
    return [pid for pid, st in _live_pids() if int(st[2]) == pgid]


def _has_marker(pid: int, marker: str) -> bool:
    needle = f"{MARKER_VAR}={marker}".encode()
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            return any(v == needle or v.startswith(needle + b":") for v in fh.read().split(b"\0"))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def marked_processes(marker: str, exclude: set[int] | None = None) -> list[int]:
    exclude = exclude or set()
    return [pid for pid, _ in _live_pids() if pid not in exclude and _has_marker(pid, marker)]


def _terminate(list_pids, send, grace_s: float) -> list[int]:
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 5)):
        pids = list_pids()
        if not pids:
            return []
        send(pids, sig)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not list_pids():
                return []
            time.sleep(0.2)
    return list_pids()


def _kill_each(pids, sig):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, sig)


def kill_marked(marker: str, grace_s: float, exclude: set[int] | None = None) -> list[int]:
    return _terminate(lambda: marked_processes(marker, exclude), _kill_each, grace_s)


def kill_group(pgid: int, grace_s: float) -> list[int]:
    def send(_pids, sig):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, sig)
    return _terminate(lambda: group_members(pgid), send, grace_s)


def set_child_subreaper() -> None:
    with contextlib.suppress(Exception):
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
