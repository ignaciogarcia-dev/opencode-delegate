from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .procs import atomic_write_json, file_lock, read_json

TERMINAL = {"done", "failed", "cancelled"}


class DelegateError(Exception):
    pass


def default_state_dir(checkout: Path) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    digest = hashlib.sha1(str(checkout).encode()).hexdigest()[:10]
    return base / "opencode-delegate" / f"{checkout.name}-{digest}"


class Store:
    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir).resolve()

    def locked(self):
        return file_lock(self.dir / ".lock")

    def read_state(self) -> dict:
        return read_json(self.dir / "state.json") or {"active_job": None, "job_seq": 0}

    def write_state(self, state: dict) -> None:
        atomic_write_json(self.dir / "state.json", state)

    def clear_active(self, job_id: str) -> None:
        state = self.read_state()
        if state.get("active_job") == job_id:
            state["active_job"] = None
            self.write_state(state)

    def job_dir(self, job_id: str) -> Path:
        if not job_id or Path(job_id).name != job_id:
            raise DelegateError(f"Invalid job_id: {job_id!r}")
        return self.dir / "jobs" / job_id

    def read_job(self, job_id: str) -> dict:
        job = read_json(self.job_dir(job_id) / "job.json")
        if job is None:
            raise DelegateError(f"No such job: {job_id}")
        return job

    def write_job(self, job: dict) -> None:
        atomic_write_json(self.job_dir(job["job_id"]) / "job.json", job)

    def update_job(self, job_id: str, **changes) -> dict:
        job = self.read_job(job_id)
        job.update(changes)
        self.write_job(job)
        return job

    def list_jobs(self) -> list[dict]:
        root = self.dir / "jobs"
        jobs = [read_json(p / "job.json") for p in root.iterdir()] if root.exists() else []
        return sorted((j for j in jobs if j), key=lambda j: j["seq"])
