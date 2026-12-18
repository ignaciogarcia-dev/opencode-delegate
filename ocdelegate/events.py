"""Parser for `opencode run --format json` (opencode 1.19)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Parsed:
    session_ids: list[str] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    errors: list = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    step_starts: int = 0
    bad_lines: int = 0

    @property
    def session_id(self) -> str | None:
        return self.session_ids[0] if self.session_ids else None

    @property
    def final_text(self) -> str:
        return self.texts[-1] if self.texts else ""

    def usage(self) -> dict:
        u = {k: sum(s[k] for s in self.steps) for k in ("input", "output", "reasoning", "cache_read", "cache_write")}
        u["steps"] = len(self.steps)
        u["cost_usd"] = round(sum(s["cost"] or 0 for s in self.steps), 6)
        unfinished = self.step_starts - len(self.steps)
        if unfinished > 0:
            u["unfinished_steps"] = unfinished
        return u


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def parse_lines(lines) -> Parsed:
    out = Parsed()
    tool_index: dict[str, int] = {}
    for raw in lines:
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            out.bad_lines += bool(raw.strip())
            continue
        if not isinstance(ev, dict):
            out.bad_lines += 1
            continue
        sid = ev.get("sessionID")
        if sid and sid not in out.session_ids:
            out.session_ids.append(sid)
        part = ev.get("part") or {}
        ptype = part.get("type")

        if ev.get("type") == "error" or ptype == "error":
            out.errors.append(ev.get("error") or part.get("error") or ev)
        elif ptype == "step-start":
            out.step_starts += 1
        elif ptype == "step-finish":
            step_id = part.get("id") or f"anon-{len(out.steps)}"
            out.steps = [s for s in out.steps if s["id"] != step_id]
            tok = part.get("tokens") or {}
            cache = tok.get("cache") or {}
            out.steps.append({
                "id": step_id, "input": _int(tok.get("input")), "output": _int(tok.get("output")),
                "reasoning": _int(tok.get("reasoning")), "cache_read": _int(cache.get("read")),
                "cache_write": _int(cache.get("write")), "total": _int(tok.get("total")), "cost": part.get("cost"),
            })
        elif ptype == "tool":
            state = part.get("state") or {}
            inp = state.get("input") or {}
            entry = {
                "tool": part.get("tool"), "status": state.get("status"),
                "command": inp.get("command") if part.get("tool") == "bash" else None,
                "target": inp.get("filePath") or inp.get("path") or inp.get("pattern"),
                "exit": (state.get("metadata") or {}).get("exit"),
            }
            key = part.get("callID") or part.get("id") or f"anon-{len(out.tools)}"
            if key in tool_index:
                out.tools[tool_index[key]] = entry
            else:
                tool_index[key] = len(out.tools)
                out.tools.append(entry)
        elif ptype == "text" and part.get("text"):
            out.texts.append(part["text"])
    return out


def parse_file(path: Path) -> Parsed:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return parse_lines(fh)
    except FileNotFoundError:
        return Parsed()


def session_in_line(raw: str) -> str | None:
    try:
        ev = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return ev.get("sessionID") if isinstance(ev, dict) else None
