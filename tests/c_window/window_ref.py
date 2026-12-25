#!/usr/bin/env python3
"""Python reference and independent ledger for the c-window protocol."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
from owned_session import OwnedSession  # noqa: E402
from owned_lease import OwnedLease  # noqa: E402

PAGE = 4096
U64_MAX = (1 << 64) - 1
PW_CUTS = 7
FAULT_KINDS = ("DRIFT", "REPLACE", "LOST", "FROZEN")
FAULT_TARGETS = ("LOW", "MAIN", "ROLLBACK")


class ProtocolError(ValueError):
    pass


class FaultNotHit(RuntimeError):
    pass


class ReceiptLost(Exception):
    pass


def _dec(token, limit=U64_MAX):
    if not token or len(token) > 20 or not token.isascii() or not token.isdigit() or (len(token) > 1 and token[0] == "0"):
        raise ProtocolError("non-canonical decimal")
    value = int(token)
    if value > limit:
        raise ProtocolError("value out of range")
    return value


def parse_command(line):
    if not isinstance(line, str) or "\n" in line or "\r" in line:
        raise ProtocolError("invalid line")
    parts = line.split(" ")
    if not parts or not parts[0]:
        raise ProtocolError("empty line")
    op = parts[0]
    if op == "INIT":
        if len(parts) < 9:
            raise ProtocolError("INIT arguments")
        n = _dec(parts[1], 8)
        base = 2 + 2 * n
        align = _dec(parts[base], 1 << 63)
        mn = _dec(parts[base + 1], 1 << 63)
        mx = _dec(parts[base + 2], 1 << 63)
        ceiling = _dec(parts[base + 3])
        low_pages = _dec(parts[base + 4], 1 << 63)
        low_limit = _dec(parts[base + 5])
        k = _dec(parts[base + 6], 7)
        if len(parts) != base + 7 + 2 * k:
            raise ProtocolError("INIT cut count")
        banks = [(_dec(parts[2 + 2 * i]), _dec(parts[3 + 2 * i])) for i in range(n)]
        cuts = [(_dec(parts[base + 7 + 2 * i]), _dec(parts[base + 8 + 2 * i])) for i in range(k)]
        return {"op": "INIT", "n": n, "banks": banks, "align_pages": align,
                "min_pages": mn, "max_pages": mx, "ceiling": ceiling,
                "low_pages": low_pages, "low_limit": low_limit, "count": k,
                "cuts": cuts}
    if op == "GET":
        if len(parts) != 5:
            raise ProtocolError("GET arguments")
        return {"op": "GET", "first": _dec(parts[1]), "end": _dec(parts[2]),
                "generation": _dec(parts[3]), "fault": parts[4]}
    if op == "CHECK":
        if len(parts) != 1:
            raise ProtocolError("CHECK arguments")
        return {"op": "CHECK"}
    if op == "CLOSE":
        if len(parts) != 2:
            raise ProtocolError("CLOSE arguments")
        return {"op": "CLOSE", "fault": parts[1]}
    if op == "SNAP":
        if len(parts) != 1:
            raise ProtocolError("SNAP arguments")
        return {"op": "SNAP"}
    if op == "TAKE":
        if len(parts) != 3:
            raise ProtocolError("TAKE arguments")
        return {"op": "TAKE", "base": _dec(parts[1]), "pages": _dec(parts[2])}
    if op == "SWAP":
        if len(parts) != 1:
            raise ProtocolError("SWAP arguments")
        return {"op": "SWAP"}
    raise ProtocolError("unknown command")


def _mapping(banks, blocked):
    if blocked:
        return {"status": "blocked", "reason": "dynamic_unknown", "free": []}
    return {"status": "ok", "reason": "ok", "free": [[lo, hi] for lo, hi in banks]}


class ObservedOwnedService:
    """Lowest-level observer; handles stay private but live ranges are auditable."""

    def __init__(self, mapping):
        self.session = OwnedSession(mapping)
        self.live = []

    def read_map(self, capacity):
        return self.session.read_map(capacity)

    def allocate_at(self, base, pages, key):
        reply = self.session.allocate_at(base, pages, key)
        if reply.get("status") == "ok":
            self.live.append((reply["handle"], base, pages))
        return reply

    def allocate_max(self, limit, pages, key, exclude):
        reply = self.session.allocate_max(limit, pages, key, exclude)
        if reply.get("status") == "ok":
            self.live.append((reply["handle"], reply["base"], pages))
        return reply

    def release_owned(self, base, pages, key, handle):
        reply = self.session.release_owned(base, pages, key, handle)
        if reply.get("status") == "ok":
            for index, (held, held_base, held_pages) in enumerate(self.live):
                if held is handle and held_base == base and held_pages == pages:
                    del self.live[index]
                    break
        return reply

    def view(self):
        r = self.session.read_map(1 << 20)
        if r.get("status") == "blocked":
            return "blocked", 0, []
        return r.get("status", "service_error"), r.get("key", 0) or 0, [tuple(x) for x in r.get("free", [])]

    def actual_key(self):
        return self.view()[1]

    def ledger_ranges(self):
        return sorted((base, pages) for _, base, pages in self.live)

    def handle_for(self, base, pages):
        for held, held_base, held_pages in self.live:
            if held_base == base and held_pages == pages:
                return held
        return None


class FaultProxy:
    """Test-only fault injection between OwnedLease and the observed service."""

    def __init__(self, service, fault="NONE"):
        self.service = service
        self.fault = fault
        self.fault_hit = False
        self.ops = []
        self.calls = []
        self.main = None
        self.low = None
        self.rollback_expected = False

    def reset_step(self, fault="NONE"):
        self.fault = fault
        self.fault_hit = False
        self.ops = []
        self.calls = []
        self.rollback_expected = False

    def set_fault(self, fault):
        if fault != "NONE":
            parts = fault.split("_")
            if len(parts) != 2 or parts[0] not in FAULT_TARGETS or parts[1] not in FAULT_KINDS:
                raise ProtocolError("bad fault")
        self.fault = fault

    def read_map(self, capacity):
        self.calls.append("read_map")
        return self.service.read_map(capacity)

    def allocate_at(self, base, pages, key):
        self.calls.append("at")
        self.ops.append("A")
        reply = self.service.allocate_at(base, pages, key)
        if reply.get("status") == "ok":
            self.main = (base, pages)
            self.low = None
            self.rollback_expected = False
        return reply

    def allocate_max(self, limit, pages, key, exclude):
        self.calls.append("max")
        self.ops.append("M")
        reply = self.service.allocate_max(limit, pages, key, exclude)
        if reply.get("status") == "ok":
            self.low = (reply.get("base"), pages)
            self.rollback_expected = False
        elif self.main is not None:
            self.rollback_expected = True
        return reply

    def _matches(self, target, base, pages):
        if target == "LOW":
            return self.low == (base, pages) and not self.rollback_expected
        if target == "MAIN":
            return self.main == (base, pages) and not self.rollback_expected
        if target == "ROLLBACK":
            return self.rollback_expected and self.main == (base, pages)
        return False

    def release_owned(self, base, pages, key, handle):
        self.calls.append("release")
        self.ops.append("R")
        fault = self.fault
        if fault != "NONE" and not self.fault_hit:
            target, kind = fault.split("_")
            if self._matches(target, base, pages):
                return self._inject(kind, base, pages, key, handle)
        reply = self.service.release_owned(base, pages, key, handle)
        self._after_release(base, pages, reply)
        return reply

    def _after_release(self, base, pages, reply):
        if reply.get("status") == "ok":
            if self.low == (base, pages):
                self.low = None
            if self.main == (base, pages):
                self.main = None
            self.rollback_expected = False

    def _inject(self, kind, base, pages, key, handle):
        current = self.service.actual_key()
        if kind == "DRIFT":
            if self.service.allocate_at(57344, 1, current).get("status") != "ok":
                raise FaultNotHit("DRIFT allocation failed")
            self.fault_hit = True
            reply = self.service.release_owned(base, pages, key, handle)
            self._after_release(base, pages, reply)
            return reply
        if kind == "REPLACE":
            first = self.service.release_owned(base, pages, current, handle)
            if first.get("status") != "ok":
                return first
            allocated = self.service.allocate_at(base, pages, current + 1)
            if allocated.get("status") != "ok":
                return allocated
            self.fault_hit = True
            return self.service.release_owned(base, pages, key, handle)
        if kind == "LOST":
            reply = self.service.release_owned(base, pages, key, handle)
            self._after_release(base, pages, reply)
            if reply.get("status") != "ok":
                return reply
            self.fault_hit = True
            raise ReceiptLost()
        if kind == "FROZEN":
            reply = self.service.release_owned(base, pages, key, handle)
            self._after_release(base, pages, reply)
            if reply.get("status") != "ok":
                return reply
            self.fault_hit = True
            return {"status": "ok", "base": base, "key": key}
        raise ProtocolError("bad fault kind")


class WindowHarness:
    """One protocol case: Python OwnedLease plus a host-only fault proxy."""

    def __init__(self, init_line):
        cmd = parse_command(init_line)
        if cmd["op"] != "INIT":
            raise ProtocolError("INIT required")
        self.initial_banks = list(cmd["banks"])
        self.initial_pages = sum((hi - lo) // PAGE for lo, hi in self.initial_banks)
        blocked = cmd["n"] == 0
        self.observer = ObservedOwnedService(_mapping(self.initial_banks, blocked))
        self.proxy = FaultProxy(self.observer)
        low = None if (cmd["low_pages"] == 0 and cmd["low_limit"] == 0) else {
            "limit": cmd["low_limit"], "pages": cmd["low_pages"]}
        self.policy = {
            "align_pages": cmd["align_pages"], "min_pages": cmd["min_pages"],
            "max_pages": cmd["max_pages"], "ceiling": cmd["ceiling"],
            "exclude": [[lo, hi] for lo, hi in cmd["cuts"]], "low": low,
        }
        self.lease = OwnedLease(self.proxy, self.policy)
        self._last_step = None

    def _output(self, status):
        snap = self.lease.snapshot()
        confirmed = snap["key"] if type(snap["key"]) is int else 0
        state = snap["state"]
        pending = snap["outstanding"]
        _view_status, actual, free = self.observer.view()
        ops = "".join(self.proxy.ops) if self.proxy.ops else "-"
        parts = [status, state, str(confirmed), str(actual), ops, str(len(pending))]
        for base, pages in pending:
            parts.extend((str(base), str(pages)))
        parts.append(str(len(free)))
        for lo, hi in free:
            parts.extend((str(lo), str(hi)))
        self._last_step = {"status": status, "state": state, "confirmed": confirmed,
                           "actual": actual, "ops": ops,
                           "pending": [list(x) for x in pending],
                           "free": [list(x) for x in free],
                           "calls": list(self.proxy.calls)}
        return " ".join(parts)

    def step(self, line):
        cmd = parse_command(line)
        fault = cmd.get("fault", "NONE")
        self.proxy.reset_step(fault)
        op = cmd["op"]
        if op == "INIT":
            raise ProtocolError("unexpected second INIT")
        if op == "SNAP":
            self.proxy.reset_step("NONE")
            return self._output("snapshot")
        if op == "GET":
            result = self.lease.acquire((cmd["first"], cmd["end"]), cmd["generation"])
            status = result["status"]
        elif op == "CHECK":
            result = self.lease.check()
            status = result["status"]
        elif op == "CLOSE":
            result = self.lease.close()
            status = result["status"]
        elif op == "TAKE":
            current = self.observer.actual_key()
            reply = self.observer.allocate_at(cmd["base"], cmd["pages"], current)
            if reply.get("status") != "ok":
                raise ProtocolError("TAKE did not succeed")
            status = "taken"
        elif op == "SWAP":
            snap = self.lease.snapshot()
            pending = snap.get("outstanding") or []
            if not pending:
                raise ProtocolError("SWAP without main")
            base, pages = pending[0]
            handle = self.observer.handle_for(base, pages)
            if handle is None:
                raise ProtocolError("SWAP main handle missing")
            current = self.observer.actual_key()
            first = self.observer.release_owned(base, pages, current, handle)
            if first.get("status") != "ok":
                raise ProtocolError("SWAP release failed")
            second = self.observer.allocate_at(base, pages, current + 1)
            if second.get("status") != "ok":
                raise ProtocolError("SWAP allocate failed")
            status = "swapped"
        else:
            raise ProtocolError("unknown op")
        if fault != "NONE" and not self.proxy.fault_hit:
            raise FaultNotHit("fault not hit: " + fault)
        return self._output(status)

    def initial_output(self):
        self.proxy.reset_step("NONE")
        return self._output("ready")
