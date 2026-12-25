#!/usr/bin/env python3
"""Protocol parsing, Python OwnedSession reference, and independent invariants."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
from owned_session import OwnedSession  # noqa: E402

PAGE = 4096
U64_MAX = (1 << 64) - 1
STATUSES = {"ok", "blocked", "invalid_request", "stale_key",
            "unavailable", "not_owner", "full", "exhausted"}
_CMD = re.compile(r"^[A-Z]+(?: -?\d+)*$")


class ProtocolError(ValueError):
    pass


class ModelMismatch(AssertionError):
    pass


def _dec(token: str, limit: int = U64_MAX) -> int:
    if not token or len(token) > 20 or not token.isascii() or not token.isdigit() or (len(token) > 1 and token[0] == "0"):
        raise ProtocolError("non-canonical decimal")
    value = int(token)
    if value > limit:
        raise ProtocolError("value out of range")
    return value


def parse_command(line: str) -> dict:
    if not isinstance(line, str) or "\n" in line or "\r" in line:
        raise ProtocolError("invalid line")
    parts = line.split(" ")
    if not parts or not parts[0]:
        raise ProtocolError("empty line")
    op = parts[0]
    if op == "INIT":
        if len(parts) < 2:
            raise ProtocolError("INIT missing count")
        n = _dec(parts[1], 8)
        if len(parts) != 2 + 2 * n:
            raise ProtocolError("INIT pair count")
        banks = []
        for i in range(n):
            banks.append((_dec(parts[2 + 2 * i]), _dec(parts[3 + 2 * i])))
        return {"op": "INIT", "n": n, "banks": banks}
    if op == "READ":
        if len(parts) != 1:
            raise ProtocolError("READ arguments")
        return {"op": "READ"}
    if op == "AT":
        if len(parts) != 5:
            raise ProtocolError("AT arguments")
        alias = _dec(parts[1], 64)
        if alias < 1:
            raise ProtocolError("AT alias")
        return {"op": "AT", "alias": alias, "base": _dec(parts[2]),
                "pages": _dec(parts[3]), "key": _dec(parts[4])}
    if op == "MAX":
        if len(parts) < 6:
            raise ProtocolError("MAX arguments")
        alias = _dec(parts[1], 64)
        if alias < 1:
            raise ProtocolError("MAX alias")
        n = _dec(parts[5], 8)
        if len(parts) != 6 + 2 * n:
            raise ProtocolError("MAX exclude count")
        exclude = []
        for i in range(n):
            exclude.append((_dec(parts[6 + 2 * i]), _dec(parts[7 + 2 * i])))
        return {"op": "MAX", "alias": alias, "limit": _dec(parts[2]),
                "pages": _dec(parts[3]), "key": _dec(parts[4]),
                "count": n, "exclude": exclude}
    if op == "REL":
        if len(parts) != 5:
            raise ProtocolError("REL arguments")
        return {"op": "REL", "alias": _dec(parts[1], 66),
                "base": _dec(parts[2]), "pages": _dec(parts[3]),
                "key": _dec(parts[4])}
    raise ProtocolError("unknown command")


def parse_output(line: str) -> dict:
    parts = line.split(" ")
    if len(parts) < 4:
        raise ProtocolError("short output")
    status = parts[0]
    if status not in STATUSES:
        raise ProtocolError("unknown status")
    key = _dec(parts[1])
    base = None if parts[2] == "-" else _dec(parts[2])
    count = _dec(parts[3], 40)
    if len(parts) != 4 + 2 * count:
        raise ProtocolError("output count")
    free = []
    for i in range(count):
        lo = _dec(parts[4 + 2 * i])
        hi = _dec(parts[5 + 2 * i])
        if lo >= hi or lo % PAGE or hi % PAGE:
            raise ProtocolError("bad free range")
        free.append((lo, hi))
    return {"status": status, "key": key, "base": base, "free": free}


def format_fields(fields: dict) -> str:
    base = "-" if fields.get("base") is None else str(fields["base"])
    parts = [fields["status"], str(fields["key"]), base, str(len(fields["free"]))]
    for lo, hi in fields["free"]:
        parts.extend((str(lo), str(hi)))
    return " ".join(parts)


def validate_free(free):
    previous = None
    for lo, hi in free:
        if lo >= hi:
            return "empty/inverted free range"
        if lo % PAGE or hi % PAGE:
            return "unaligned free range"
        if previous is not None and lo < previous:
            return "free ranges unsorted or overlapping"
        previous = hi
    return None


def _mapping(banks, blocked):
    if blocked:
        return {"status": "blocked", "reason": "dynamic_unknown", "free": []}
    return {"status": "ok", "reason": "ok", "free": [[lo, hi] for lo, hi in banks]}


class Reference:
    """Python reference that calls the four OwnedSession methods."""

    def __init__(self, init_line):
        self.session = None
        self.aliases = {}
        self.used = set()
        self.foreign = None
        self.banks = []
        self.blocked = False
        self.feed(init_line)

    def _view(self):
        r = self.session.read_map(4096)
        status = r.get("status", "blocked")
        key = r.get("key")
        free = [tuple(x) for x in r.get("free", [])]
        if status == "blocked":
            return "blocked", 0, []
        return status, int(key) if type(key) is int else 0, free

    def _foreign_handle(self, base, pages):
        if self.foreign is None:
            self.foreign = OwnedSession(_mapping(self.banks, self.blocked))
        reply = self.foreign.allocate_at(base, pages, 1)
        return reply["handle"] if reply.get("status") == "ok" else object()

    def _handle_for(self, alias, base, pages):
        if alias in self.aliases:
            return self.aliases[alias]
        if alias == 0:
            return None
        if alias == 65:
            return object()
        if alias == 66:
            return self._foreign_handle(base, pages)
        raise ProtocolError("undefined alias")

    def feed(self, line):
        cmd = parse_command(line)
        op = cmd["op"]
        if op == "INIT":
            self.banks = list(cmd["banks"])
            self.blocked = cmd["n"] == 0
            self.session = OwnedSession(_mapping(self.banks, self.blocked))
            self.aliases = {}
            self.used = set()
            self.foreign = None
            status, key, free = self._view()
            return format_fields({"status": status, "key": key, "base": None, "free": free})
        if self.session is None:
            raise ProtocolError("command before INIT")
        if op == "READ":
            status, key, free = self._view()
            return format_fields({"status": status, "key": key, "base": None, "free": free})
        if op in ("AT", "MAX"):
            if cmd["alias"] in self.used:
                raise ProtocolError("duplicate successful alias")
            if op == "AT":
                reply = self.session.allocate_at(cmd["base"], cmd["pages"], cmd["key"])
            else:
                reply = self.session.allocate_max(cmd["limit"], cmd["pages"],
                                                  cmd["key"], [list(x) for x in cmd["exclude"]])
            if reply.get("status") == "ok":
                self.aliases[cmd["alias"]] = reply["handle"]
                self.used.add(cmd["alias"])
            status, key, free = self._view()
            if reply.get("key") != key:
                raise ModelMismatch("reply key differs from read key")
            return format_fields({"status": reply["status"], "key": key,
                                  "base": reply.get("base") if reply["status"] == "ok" else None,
                                  "free": free})
        handle = self._handle_for(cmd["alias"], cmd["base"], cmd["pages"])
        reply = self.session.release_owned(cmd["base"], cmd["pages"], cmd["key"], handle)
        status, key, free = self._view()
        if reply.get("key") != key:
            raise ModelMismatch("release key differs from read key")
        return format_fields({"status": reply["status"], "key": key,
                              "base": reply.get("base") if reply["status"] == "ok" else None,
                              "free": free})


class InvariantChecker:
    """Check actual runner lines independently of the reference."""

    def __init__(self):
        self.initialized = False
        self.initial_pages = 0
        self.live = {}
        self.previous_free = []
        self.previous_key = 0
        self.banks = []

    def feed(self, command, fields):
        op = command["op"]
        free = fields["free"]
        problem = validate_free(free)
        if problem:
            return problem
        status = fields["status"]
        key = fields["key"]
        base = fields["base"]
        if op == "INIT":
            if status not in ("ok", "blocked") or base is not None:
                return "bad INIT status/base"
            expected_free = sorted(command["banks"])
            if status == "blocked":
                if command["n"] != 0 or key != 0 or free:
                    return "bad blocked INIT"
                self.initial_pages = 0
            else:
                if command["n"] == 0 or key != 1 or free != expected_free:
                    return "bad ok INIT"
                self.initial_pages = sum((hi - lo) // PAGE for lo, hi in command["banks"])
            self.initialized = True
            self.live = {}
            self.previous_free = list(free)
            self.previous_key = key
            self.banks = list(command["banks"])
            return None
        if not self.initialized:
            return "command before INIT"
        if op == "READ":
            if status not in ("ok", "blocked"):
                return "bad READ status"
            if status == "blocked" and (key != 0 or free):
                return "bad blocked READ"
            if key != self.previous_key or free != self.previous_free:
                return "READ changed key or map"
            return None
        if status == "ok":
            if base is None:
                return "ok response without base"
            if key != self.previous_key + 1:
                return "ok key did not increase by one"
            if op in ("AT", "MAX"):
                alias = command["alias"]
                if alias in self.live:
                    return "successful alias already live"
                if op == "AT" and base != command["base"]:
                    return "unexpected assigned base"
                self.live[alias] = (base, base + command["pages"] * PAGE)
            elif op == "REL":
                alias = command["alias"]
                if alias not in self.live:
                    return "successful release without live alias"
                if base != command["base"] or self.live[alias] != (base, base + command["pages"] * PAGE):
                    return "release span mismatch"
                self.live.pop(alias)
            else:
                return "unexpected ok operation"
        else:
            if base is not None:
                return "failure with base"
            if key != self.previous_key:
                return "failure changed key"
            if free != self.previous_free:
                return "failure changed free map"
        total = sum((hi - lo) // PAGE for lo, hi in free) + sum(
            (hi - lo) // PAGE for lo, hi in self.live.values())
        if total != self.initial_pages:
            return "page conservation mismatch"
        if len(self.live) > 32:
            return "live slot count exceeds 32"
        # Independently partition each initial bank, preserving adjacent boundaries.
        intervals = sorted(free + list(self.live.values()))
        i = 0
        for start, end in self.banks:
            cursor = start
            while i < len(intervals) and cursor < end:
                lo, hi = intervals[i]
                if lo != cursor or hi > end or lo >= hi or lo % PAGE or hi % PAGE:
                    return "invalid bank partition"
                cursor = hi
                i += 1
            if cursor != end:
                return "incomplete bank"
        if i != len(intervals):
            return "unexpected interval"
        self.previous_free = list(free)
        self.previous_key = key
        return None
