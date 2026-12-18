"""MCP server over stdio (JSON-RPC, one message per line)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import traceback
from pathlib import Path

from . import __version__
from .bridge import Bridge
from .store import DelegateError

PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"

INSTRUCTIONS = (
    "These tools hand implementation work to a cheap coding model in OpenCode while you plan and review. "
    "Use them for features, tickets and multi-file changes; a one-line fix is cheaper to do yourself. "
    "One job runs at a time. The worker edits files and runs commands in this project without asking, "
    "but cannot commit, push, ssh or sudo.\n\n"
    + Path(__file__).with_name("orchestration.md").read_text(encoding="utf-8")
)

JOB_ID = {"type": "string"}
TOOLS = [
    {"name": "delegate", "description": "Start a job: a new OpenCode session that implements the task. Returns job_id.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["task"], "properties": {
         "task": {"type": "string", "description": "What to build, where the spec is, and any rules or edge cases."},
         "test_command": {"type": "string", "description": "Shell command run after the worker finishes, e.g. 'npm test'."}}}},
    {"name": "await_result", "description": "Wait up to wait_s seconds (max 290) for a job. Returns progress while it runs; "
                                            "files, tests, worker summary, diff preview and usage when it ends.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["job_id"], "properties": {
         "job_id": JOB_ID, "wait_s": {"type": "number"}}}},
    {"name": "follow_up", "description": "Send a fix or next step to the same OpenCode session as job_id. Starts a new job.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["job_id", "message"], "properties": {
         "job_id": JOB_ID, "message": {"type": "string", "description": "The concrete problem and what you expect."}}}},
    {"name": "cancel", "description": "Stop a running job. Its changes stay in the working tree.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["job_id"], "properties": {
         "job_id": JOB_ID}}},
    {"name": "status", "description": "Project, model, active job and recent jobs.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
]


def call(bridge: Bridge, name: str, args: dict, stop: threading.Event | None):
    if name == "delegate":
        return bridge.delegate(args["task"], args.get("test_command"))
    if name == "await_result":
        return bridge.await_result(args["job_id"], args.get("wait_s"), stop.is_set if stop else None)
    if name == "follow_up":
        return bridge.follow_up(args["job_id"], args["message"])
    if name == "cancel":
        return bridge.cancel(args["job_id"])
    if name == "status":
        return bridge.status()
    raise DelegateError(f"Unknown tool: {name}")


class Server:
    def __init__(self, opts: argparse.Namespace):
        self.opts = opts
        self._bridge = None
        self._lock = threading.Lock()
        self.cancels: dict = {}

    @property
    def bridge(self) -> Bridge:
        with self._lock:
            if self._bridge is None:
                o = self.opts
                self._bridge = Bridge(o.dir, o.model, o.opencode, o.test_command, o.state_dir)
            return self._bridge

    def handle(self, msg: dict) -> dict | None:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            if method == "notifications/cancelled":
                ev = self.cancels.get((msg.get("params") or {}).get("requestId"))
                if ev:
                    ev.set()
            return None
        try:
            if method == "initialize":
                asked = (msg.get("params") or {}).get("protocolVersion")
                result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                          "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                          "serverInfo": {"name": "opencode-delegate", "version": __version__}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = msg.get("params") or {}
                try:
                    data = call(self.bridge, params.get("name"), params.get("arguments") or {}, self.cancels.get(mid))
                    result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}]}
                except (DelegateError, KeyError, ValueError) as exc:
                    text = str(exc) if isinstance(exc, DelegateError) else f"Invalid arguments: {exc}"
                    result = {"content": [{"type": "text", "text": text}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method: {method}"}}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(exc)}}


def parse_args(argv=None) -> argparse.Namespace:
    env = os.environ.get
    ap = argparse.ArgumentParser(prog="opencode-delegate")
    ap.add_argument("--model", default=env("OPENCODE_DELEGATE_MODEL", DEFAULT_MODEL))
    ap.add_argument("--test-command", default=env("OPENCODE_DELEGATE_TEST_COMMAND"))
    ap.add_argument("--opencode", default=env("OPENCODE_DELEGATE_BIN", "opencode"))
    ap.add_argument("--dir", default=os.getcwd(), help="project directory (default: current directory)")
    ap.add_argument("--state-dir", help="where jobs are kept (default: ~/.local/state/opencode-delegate/...)")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    server = Server(parse_args(argv))
    out_lock = threading.Lock()

    def send(obj):
        if obj is not None:
            with out_lock:
                sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    def run_call(msg):
        try:
            send(server.handle(msg))
        finally:
            server.cancels.pop(msg["id"], None)

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(msg, dict):
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}})
        elif msg.get("method") == "tools/call" and msg.get("id") is not None:
            # Own thread per call, so a long await_result doesn't block cancel or status.
            server.cancels[msg["id"]] = threading.Event()
            threading.Thread(target=run_call, args=(msg,), daemon=True).start()
        else:
            send(server.handle(msg))
    return 0
