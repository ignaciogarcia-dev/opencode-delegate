#!/usr/bin/env python3
"""Stand-in for `opencode run --format json`. Directives in the prompt:
[[edit PATH text]] [[sleep N]] [[spawn-child]] [[spawn-setsid]] [[fail]] [[error]] [[new-session]]
"""
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

DB = Path(os.environ["FAKE_OC_DB"])


def emit(ev):
    print(json.dumps({"timestamp": int(time.time() * 1000), **ev}), flush=True)


def step_finish(sid, n_prev, reason, tok):
    emit({"type": "step_finish", "sessionID": sid, "part": {
        "id": f"prt_{secrets.token_hex(6)}", "type": "step-finish", "reason": reason, "cost": 0.001,
        "tokens": {**tok, "cache": {"read": 500 * n_prev, "write": 0}}}})


def main():
    args = sys.argv[2:]
    opts = {a: args[i + 1] for i, a in enumerate(args) if a in ("--dir", "-m", "--session", "--title")}
    prompt = sys.stdin.read()
    if log := os.environ.get("FAKE_OC_LOG"):
        with open(log, "a") as fh:
            fh.write(json.dumps({"argv": args, "prompt": prompt, "env_config": os.environ.get("OPENCODE_CONFIG_CONTENT"),
                                 "ssh_sock": os.environ.get("SSH_AUTH_SOCK"),
                                 "marker": os.environ.get("OPENCODE_DELEGATE_MARK")}) + "\n")
    db = json.loads(DB.read_text()) if DB.exists() else {}
    sid = None if "[[new-session]]" in prompt else opts.get("--session")
    if sid and sid not in db:
        emit({"type": "error", "sessionID": sid, "error": {"name": "NotFoundError"}})
        return 1
    if not sid:
        sid = "ses_fake" + secrets.token_hex(6)
        db[sid] = 0
        DB.write_text(json.dumps(db))
    n_prev = db[sid]
    emit({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}})
    for m in re.finditer(r"\[\[edit (\S+) ([^\]]*)\]\]", prompt):
        target = Path(opts["--dir"]) / m.group(1)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(m.group(2) + "\n")
    emit({"type": "tool_use", "sessionID": sid, "part": {"type": "tool", "tool": "bash", "callID": "c1",
          "state": {"status": "completed", "input": {"command": "make test"}, "metadata": {"exit": 0}}}})
    step_finish(sid, n_prev, "tool-calls", {"input": 1000, "output": 120, "reasoning": 30})
    if "[[spawn-child]]" in prompt:
        subprocess.Popen(["sleep", "600"])
    if "[[spawn-setsid]]" in prompt:
        subprocess.Popen(["sleep", "601"], start_new_session=True)
    if m := re.search(r"\[\[sleep (\d+)\]\]", prompt):
        time.sleep(int(m.group(1)))
    if "[[error]]" in prompt:
        emit({"type": "error", "sessionID": sid, "error": {"name": "APIError", "data": {"message": "quota exceeded"}}})
        return 1
    if "[[fail]]" in prompt:
        return 3
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "text": f"Done (fake). Previous messages: {n_prev}."}})
    step_finish(sid, n_prev, "stop", {"input": 200, "output": 40, "reasoning": 0})
    db[sid] = n_prev + 1
    DB.write_text(json.dumps(db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
