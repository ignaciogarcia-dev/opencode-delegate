"""Runs one job detached from the MCP server: `python -m ocdelegate.worker STATE_DIR JOB_ID`."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import events, gitsnap
from .procs import MARKER_VAR, iso_utc, kill_group, kill_marked, marked_processes, set_child_subreaper, tail
from .store import TERMINAL, Store

KILL_GRACE_S = 10
TEST_TIMEOUT_S = 1800

PERMISSION = {
    "edit": "allow",
    "webfetch": "allow",
    "external_directory": "allow",
    "task": "deny",
    "bash": {
        "*": "allow",
        **{p: "deny" for p in ("git commit*", "git push*", "git reset --hard*", "git checkout -- *",
                               "git stash*", "git clean*", "ssh *", "scp *", "rsync *", "sudo *")},
    },
}

_stop = threading.Event()


def build_env(marker: str | None = None) -> dict:
    env = os.environ.copy()
    for k in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", MARKER_VAR):
        env.pop(k, None)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "false",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "OPENCODE_CONFIG_CONTENT": json.dumps({"permission": PERMISSION, "autoupdate": False}),
    })
    if marker:
        env[MARKER_VAR] = marker
    return env


def opencode_argv(job: dict) -> list[str]:
    argv = [job["opencode_bin"], "run", "--format", "json", "--auto", "--dir", job["checkout"],
            "-m", job["model"], "--title", f"opencode-delegate {job['job_id']}"]
    if job.get("session_in"):
        argv += ["--session", job["session_in"]]
    return argv


def run_tests(job: dict, job_dir: Path, should_stop) -> dict | None:
    cmd = job.get("test_command")
    if not cmd:
        return None
    marker = f"{job['marker']}:test"
    started = time.monotonic()
    proc = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=job["checkout"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True, env=build_env(marker))
    out, outcome = None, None
    while out is None:
        try:
            out, _ = proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            if should_stop():
                outcome = "cancelled"
            elif time.monotonic() - started > TEST_TIMEOUT_S:
                outcome = "timed out"
            else:
                continue
            kill_marked(marker, 3)
            kill_group(proc.pid, 2)
            out, _ = proc.communicate(timeout=10)
    kill_marked(marker, 3)  # servers the tests left behind
    (job_dir / "test.log").write_text(out or "", encoding="utf-8")
    passed = outcome is None and proc.returncode == 0
    result = {"command": cmd, "passed": passed, "exit": proc.returncode if outcome is None else outcome,
              "duration_s": round(time.monotonic() - started)}
    if not passed:
        result["output_tail"] = tail(out or "", 1500)
    return result


def main(state_dir: str, job_id: str) -> int:
    store = Store(state_dir)
    job_dir = store.job_dir(job_id)
    set_child_subreaper()
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    signal.signal(signal.SIGINT, lambda *_: _stop.set())

    def cancel_requested() -> bool:
        return _stop.is_set() or (job_dir / "cancel").exists()

    with store.locked():
        job = store.read_job(job_id)
        if job["status"] != "pending":
            return 0
        if cancel_requested():
            store.update_job(job_id, status="cancelled", end_reason="cancelled before start", ended_at=iso_utc())
            store.clear_active(job_id)
            return 1
        job = store.update_job(job_id, status="running", worker_pid=os.getpid(), started_at=iso_utc())

    checkout = Path(job["checkout"])
    try:
        before = gitsnap.snapshot(checkout)
    except Exception as exc:
        return finish(store, job_id, "failed", f"git snapshot failed: {exc}", None, events.Parsed())

    events_path = job_dir / "events.jsonl"
    t0 = time.monotonic()
    with open(job_dir / "stderr.log", "w", encoding="utf-8") as stderr:
        try:
            child = subprocess.Popen(opencode_argv(job), cwd=job["checkout"], env=build_env(job["marker"]),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                     text=True, bufsize=1, start_new_session=True)
        except OSError as exc:
            return finish(store, job_id, "failed", f"could not start opencode: {exc}", before, events.Parsed())
        with store.locked():
            store.update_job(job_id, child_pid=child.pid)

        def feed():
            try:
                child.stdin.write(job["prompt"])
                child.stdin.close()
            except OSError:
                pass

        def read():
            seen = False
            with open(events_path, "a", encoding="utf-8") as fh:
                for line in child.stdout:
                    fh.write(line)
                    fh.flush()
                    if not seen and (sid := events.session_in_line(line)):
                        seen = True
                        with store.locked():
                            store.update_job(job_id, session_out=sid)

        threading.Thread(target=feed, daemon=True).start()
        reader = threading.Thread(target=read, daemon=True)
        reader.start()

        status = end_reason = None
        while child.poll() is None:
            if cancel_requested():
                status, end_reason = "cancelled", "cancelled"
                kill_group(child.pid, KILL_GRACE_S)
                break
            time.sleep(0.5)
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        reader.join(timeout=10)

    leftover = kill_marked(job["marker"], KILL_GRACE_S, {os.getpid()})
    parsed = events.parse_file(events_path)
    if status is None:
        if child.returncode == 0 and not parsed.errors:
            status, end_reason = "done", "finished"
        else:
            status = "failed"
            end_reason = f"opencode exited with {child.returncode}"
            err = (job_dir / "stderr.log").read_text(encoding="utf-8", errors="replace")[-500:].strip()
            if err:
                end_reason += f": {err}"
    with store.locked():
        store.update_job(job_id, exit_code=child.returncode, duration_s=round(time.monotonic() - t0),
                         leftover_pids=leftover)
    return finish(store, job_id, status, end_reason, before, parsed, cancel_requested)


def finish(store: Store, job_id: str, status: str, end_reason: str, before: str | None,
           parsed: events.Parsed, cancel_requested=lambda: False) -> int:
    job = store.read_job(job_id)
    job_dir = store.job_dir(job_id)
    sid = parsed.session_id
    if job.get("session_in") and sid and sid != job["session_in"]:
        status, end_reason = "failed", f"{end_reason}; opencode used session {sid} instead of {job['session_in']}"
    files: list[str] = []
    if before:
        try:
            patch, files = gitsnap.diff(Path(job["checkout"]), before, gitsnap.snapshot(Path(job["checkout"])))
            (job_dir / "diff.patch").write_text(patch, encoding="utf-8")
        except Exception as exc:
            end_reason += f"; diff failed: {exc}"
    tests = None
    if status == "done":
        tests = run_tests(job, job_dir, cancel_requested)
        if cancel_requested():
            status, end_reason = "cancelled", "cancelled while running tests"

    with store.locked():
        if store.read_job(job_id)["status"] in TERMINAL:
            return 1
        store.update_job(
            job_id, status=status, end_reason=end_reason, ended_at=iso_utc(), files=files, tests=tests,
            session_out=sid or job.get("session_out"), usage=parsed.usage(), errors=parsed.errors[:3],
            worker_summary=tail(parsed.final_text, 1500),
            failed_commands=[{"command": (t["command"] or "")[:200], "exit": t["exit"]} for t in parsed.tools
                             if t["tool"] == "bash" and (t["status"] == "error" or t["exit"] not in (0, None))][-5:],
        )
        store.clear_active(job_id)
    return 0 if status == "done" else 1


def _daemonize(state_dir: str, job_id: str) -> None:
    # Record the real worker pid before the launcher exits, so "starting" and "dead" are distinguishable.
    pid = os.fork()
    if pid > 0:
        try:
            store = Store(state_dir)
            with store.locked():
                if not store.read_job(job_id).get("worker_pid"):
                    store.update_job(job_id, worker_pid=pid)
        finally:
            os._exit(0)


if __name__ == "__main__":
    state_dir, job_id = sys.argv[1], sys.argv[2]
    if os.environ.pop("OCDELEGATE_DAEMONIZE", None) == "1":
        _daemonize(state_dir, job_id)
    try:
        sys.exit(main(state_dir, job_id))
    except Exception:
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        store = Store(state_dir)
        with store.locked():
            if store.read_job(job_id)["status"] not in TERMINAL:
                store.update_job(job_id, status="failed", end_reason="internal error", ended_at=iso_utc(),
                                 internal_error=tb[-3000:])
            store.clear_active(job_id)
        sys.exit(2)
