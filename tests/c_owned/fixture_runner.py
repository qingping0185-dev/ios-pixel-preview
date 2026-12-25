#!/usr/bin/env python3
"""Pure-Python protocol fixture runner for the C-owned differential checker.

This is a test double, not a fallback for a supplied C runner.  It uses the
integrated Python OwnedSession and its own alias bookkeeping.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from owned_session import OwnedSession  # noqa: E402

PAGE = 4096


def _mapping(banks, blocked):
    if blocked:
        return {"status": "blocked", "reason": "dynamic_unknown", "free": []}
    return {"status": "ok", "reason": "ok", "free": [[lo, hi] for lo, hi in banks]}


def _view(session):
    r = session.read_map(4096)
    status = r.get("status", "blocked")
    if status == "blocked":
        return "blocked", 0, []
    return status, r.get("key", 0) or 0, r.get("free", [])


def _emit(status, key, base, free):
    text = f"{status} {key} {'-' if base is None else base} {len(free)}"
    for lo, hi in free:
        text += f" {lo} {hi}"
    print(text)


def main() -> int:
    lines = sys.stdin.read().splitlines()
    session = None
    aliases = {}
    for line in lines:
        parts = line.split(" ")
        op = parts[0]
        if op == "INIT":
            n = int(parts[1])
            banks = [(int(parts[2 + 2 * i]), int(parts[3 + 2 * i])) for i in range(n)]
            session = OwnedSession(_mapping(banks, n == 0))
            aliases = {}
            status, key, free = _view(session)
            _emit(status, key, None, free)
            continue
        if session is None:
            print("INIT required", file=sys.stderr)
            return 2
        if op == "READ":
            status, key, free = _view(session)
            _emit(status, key, None, free)
            continue
        if op in ("AT", "MAX"):
            alias = int(parts[1])
            if op == "AT":
                base = int(parts[2])
                pages = int(parts[3])
                key = int(parts[4])
                r = session.allocate_at(base, pages, key)
            else:
                limit = int(parts[2])
                pages = int(parts[3])
                key = int(parts[4])
                n = int(parts[5])
                cuts = [[int(parts[6 + 2 * i]), int(parts[7 + 2 * i])] for i in range(n)]
                r = session.allocate_max(limit, pages, key, cuts)
            if r.get("status") == "ok":
                aliases[alias] = r["handle"]
            status, k, free = _view(session)
            _emit(r.get("status"), k, r.get("base") if r.get("status") == "ok" else None, free)
            continue
        alias = int(parts[1])
        base = int(parts[2])
        pages = int(parts[3])
        key = int(parts[4])
        handle = aliases.get(alias)
        if handle is None and alias == 0:
            handle = None
        elif handle is None and alias in (65, 66):
            handle = object()
        r = session.release_owned(base, pages, key, handle)
        status, k, free = _view(session)
        _emit(r.get("status"), k, r.get("base") if r.get("status") == "ok" else None, free)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
