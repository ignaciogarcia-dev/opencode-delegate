from __future__ import annotations

import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import events, gitsnap
from .procs import MARKER_VAR, iso_utc, kill_marked, marked_processes, now_ms, pid_alive, proc_cmdline
from .store import TERMINAL, DelegateError, Store, default_state_dir

PKG_ROOT = Path(__file__).resolve().parent.parent
AWAIT_MAX_S = 290
PREVIEW_CHARS = 3000
NOT_IN_PREVIEW = re.compile(r"(^|/)(tests?|__tests__|spec|fixtures|vendor|node_modules)/|"
                            r"(\.lock|-lock\.json|-lock\.yaml|\.sum)$")

FOOTER = ("Rules: work only inside this project. Do not commit, push or deploy. Run the relevant tests "
          "before finishing. End with a short summary: files changed, commands run and their results, "
          "anything left undone.")


class Bridge:
    def __init__(self, checkout: str | Path, model: str, opencode_bin: str = "opencode",
                 test_command: str | None = None, state_dir: str | Path | None = None):
        self.checkout = Path(checkout).resolve()
        self.model = model
        self.opencode_bin = opencode_bin
        self.test_command = test_command
        self.store = Store(state_dir or default_state_dir(self.checkout))

    def delegate(self, task: str, test_command: str | None = None) -> dict:
        if not (task or "").strip():
            raise DelegateError("task is empty.")
        if not gitsnap.is_repo(self.checkout):
            raise DelegateError(f"{self.checkout} is not a git repository; the result diff needs git.")
        job = self._launch("delegate", task, None, None, test_command or self.test_command)
        return {"job_id": job["job_id"], "status": job["status"]}

    def follow_up(self, job_id: str, message: str) -> dict:
        if not (message or "").strip():
            raise DelegateError("message is empty.")
        prev = self._reconcile(job_id)
        session = prev.get("session_out") or prev.get("session_in")
        if not session:
            raise DelegateError(f"{job_id} has no OpenCode session (it stopped before starting one). Use delegate.")
        job = self._launch("follow_up", message, session, job_id, prev.get("test_command"))
        return {"job_id": job["job_id"], "status": job["status"]}

    def await_result(self, job_id: str, wait_s: float | None = None, should_stop=None) -> dict:
        deadline = time.monotonic() + max(0.0, min(float(AWAIT_MAX_S if wait_s is None else wait_s), AWAIT_MAX_S))
        while True:
            job = self._reconcile(job_id)
            if job["status"] in TERMINAL or time.monotonic() >= deadline or (should_stop and should_stop()):
                return self._result(job)
            time.sleep(1)

    def cancel(self, job_id: str) -> dict:
        job = self.store.read_job(job_id)
        if job["status"] in TERMINAL:
            return self._result(job)
        (self.store.job_dir(job_id) / "cancel").write_text(iso_utc())
        if self._worker_alive(job):
            try:
                os.kill(job["worker_pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            job = self._reconcile(job_id)
            if job["status"] in TERMINAL:
                break
            time.sleep(0.5)
        result = self._result(job)
        if leftover := marked_processes(job["marker"]):
            result["leftover_pids"] = leftover
        return result

    def status(self) -> dict:
        state = self.store.read_state()
        if state.get("active_job"):
            self._reconcile(state["active_job"])
        return {
            "project": str(self.checkout), "model": self.model, "default_test_command": self.test_command,
            "active_job": self.store.read_state().get("active_job"),
            "jobs": [{k: j.get(k) for k in ("job_id", "kind", "status", "duration_s")}
                     for j in self.store.list_jobs()[-10:]],
        }

    def _launch(self, kind: str, text: str, session_in: str | None, parent: str | None,
                test_command: str | None) -> dict:
        state = self.store.read_state()
        if state.get("active_job"):
            self._reconcile(state["active_job"])
        with self.store.locked():
            state = self.store.read_state()
            if state.get("active_job"):
                raise DelegateError(f"{state['active_job']} is still running. Wait for it with await_result "
                                    "or stop it with cancel.")
            state["job_seq"] += 1
            job_id = f"job-{state['job_seq']:03d}"
            self.store.job_dir(job_id).mkdir(parents=True)
            job = {
                "job_id": job_id, "seq": state["job_seq"], "kind": kind, "parent_job": parent,
                "status": "pending", "created_at": iso_utc(), "launched_ms": now_ms(),
                "checkout": str(self.checkout), "model": self.model, "opencode_bin": self.opencode_bin,
                "test_command": test_command, "session_in": session_in, "session_out": None,
                "marker": f"{self.store.dir.name}:{job_id}:{secrets.token_hex(4)}",
                "prompt": f"{text.strip()}\n\n---\n{FOOTER}",
            }
            self.store.write_job(job)
            state["active_job"] = job_id
            self.store.write_state(state)

        env = {**os.environ, "OCDELEGATE_DAEMONIZE": "1",
               "PYTHONPATH": os.pathsep.join(filter(None, [str(PKG_ROOT), os.environ.get("PYTHONPATH")]))}
        env.pop(MARKER_VAR, None)
        with open(self.store.job_dir(job_id) / "worker.log", "w") as log:
            launcher = subprocess.Popen([sys.executable, "-m", "ocdelegate.worker", str(self.store.dir), job_id],
                                        cwd=str(PKG_ROOT), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=log, start_new_session=True)
            try:
                launcher.wait(timeout=30)
            except subprocess.TimeoutExpired:
                launcher.kill()
        return job

    def _worker_alive(self, job: dict) -> bool:
        pid = job.get("worker_pid")
        cmd = proc_cmdline(pid) if pid_alive(pid) else ""
        return "ocdelegate.worker" in cmd and job["job_id"] in cmd and str(self.store.dir) in cmd

    def _orphaned(self, job: dict) -> bool:
        if job["status"] in TERMINAL:
            return False
        if job.get("worker_pid"):
            return not self._worker_alive(job)
        return job["status"] == "pending" and now_ms() - job["launched_ms"] >= 60_000

    def _reconcile(self, job_id: str) -> dict:
        """Close a job whose worker died without closing it, keeping whatever usage it logged."""
        if not self._orphaned(self.store.read_job(job_id)):
            return self.store.read_job(job_id)
        with self.store.locked():
            job = self.store.read_job(job_id)
            if not self._orphaned(job):
                return job
            cancelled = (self.store.job_dir(job_id) / "cancel").exists()
            job = self.store.update_job(job_id, status="cancelled" if cancelled else "failed",
                                        end_reason="worker exited without closing the job", ended_at=iso_utc())
            self.store.clear_active(job_id)
        leftover = kill_marked(job["marker"], 5)
        parsed = events.parse_file(self.store.job_dir(job_id) / "events.jsonl")
        with self.store.locked():
            return self.store.update_job(job_id, leftover_pids=leftover, usage=parsed.usage(),
                                         session_out=parsed.session_id or job.get("session_out"))

    def _result(self, job: dict) -> dict:
        base = {"job_id": job["job_id"], "status": job["status"]}
        job_dir = self.store.job_dir(job["job_id"])
        if job["status"] not in TERMINAL:
            parsed = events.parse_file(job_dir / "events.jsonl")
            last = next((t for t in reversed(parsed.tools) if t["tool"]), None)
            return {**base, "elapsed_s": round((now_ms() - job["launched_ms"]) / 1000), "steps": len(parsed.steps),
                    "last_tool": last and {"tool": last["tool"], "detail": (last["command"] or last["target"] or "")[:150]},
                    "hint": "Still running. Call await_result again with the same job_id."}

        patch = (job_dir / "diff.patch").read_text(errors="replace") if (job_dir / "diff.patch").exists() else ""
        shown, hidden = [], []
        for chunk in re.split(r"(?m)^(?=diff --git )", patch):
            m = re.match(r"diff --git a/(\S+)", chunk)
            if m and NOT_IN_PREVIEW.search(m.group(1)):
                hidden.append(m.group(1))
            elif chunk.strip():
                shown.append(chunk)
        preview = "".join(shown)
        if len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS] + f"\n…[{len(preview)} chars in total; see git diff]"
        files = job.get("files") or []
        out = {
            **base,
            "end_reason": job.get("end_reason"),
            "duration_s": job.get("duration_s"),
            "files": files[:60] + ([f"… and {len(files) - 60} more"] if len(files) > 60 else []),
            "tests": job.get("tests"),
            "worker_summary": job.get("worker_summary"),
            "diff_preview": preview,
            "diff_not_shown": f"{len(hidden)} test/lock/vendor file(s); see git diff" if hidden else None,
            "failed_commands": job.get("failed_commands"),
            "errors": job.get("errors"),
            "usage": job.get("usage"),
            "leftover_pids": job.get("leftover_pids"),
            "note": "Finished is not approved: check the tests and the diff.",
        }
        return {k: v for k, v in out.items() if v not in (None, [], "")}
