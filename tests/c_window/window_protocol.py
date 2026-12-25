#!/usr/bin/env python3
"""Protocol parsing, runner execution, and independent reference checks."""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PAGE = 4096
U64_MAX = (1 << 64) - 1
CONTRACT_SHA = "f221d245db224b8c1576f1126fad566ad87219b92456e2239aa12bbe391888f4"
HEADER_SHA = "5910c77ad1c58397af19cebf80e2380b7f5ebf2dccd04432e1485385fad27823"
EXPECTED_SHA = "6e27fe105eed5f1586a23a5ed1841060fc6bb3284952865985e7efd48371ff66"
FIXED_CASES = 48
FIXED_LINES = 234


class ProtocolError(ValueError):
    pass


def _dec(token, limit=U64_MAX):
    if not token or len(token) > 20 or not token.isascii() or not token.isdigit() or (len(token) > 1 and token[0] == "0"):
        raise ProtocolError("non-canonical decimal")
    value = int(token)
    if value > limit:
        raise ProtocolError("value out of range")
    return value


def load_contract(path):
    path = Path(path)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONTRACT_SHA:
        raise ValueError("contract SHA-256 mismatch")
    doc = json.loads(raw.decode("utf-8"))
    cases = doc.get("cases")
    if doc.get("schema") != "ios-pixel.c-window.v1" or type(cases) is not list:
        raise ValueError("contract schema")
    ids = set()
    lines = 0
    for case in cases:
        if type(case) is not dict or set(case) != {"id", "lines"}:
            raise ValueError("case shape")
        if type(case["id"]) is not str or case["id"] in ids:
            raise ValueError("case id")
        ids.add(case["id"])
        if type(case["lines"]) is not list or not case["lines"] or not all(
                type(x) is str for x in case["lines"]):
            raise ValueError("case lines")
        lines += len(case["lines"])
    if len(cases) != FIXED_CASES or lines != FIXED_LINES:
        raise ValueError("case/step count")
    return doc


def validate_free(free):
    previous = None
    for lo, hi in free:
        if lo >= hi or lo % PAGE or hi % PAGE:
            return "bad free range"
        if previous is not None and lo < previous:
            return "free ranges unsorted or overlapping"
        previous = hi
    return None


def parse_output(line):
    if "\n" in line or "\r" in line:
        raise ProtocolError("embedded newline")
    parts = line.split(" ")
    if len(parts) < 7:
        raise ProtocolError("short output")
    status, state = parts[0], parts[1]
    if not status or any(c.isspace() for c in status):
        raise ProtocolError("bad status")
    if state not in ("idle", "held", "quarantined"):
        raise ProtocolError("bad state")
    confirmed = _dec(parts[2])
    actual = _dec(parts[3])
    ops = parts[4]
    if ops != "-" and (not ops or any(c not in "AMR" for c in ops)):
        raise ProtocolError("bad ops")
    p = _dec(parts[5], 2)
    index = 6
    pending = []
    for _ in range(p):
        if index + 1 >= len(parts):
            raise ProtocolError("short pending")
        base = _dec(parts[index])
        pages = _dec(parts[index + 1])
        if base % PAGE or pages == 0 or base + pages * PAGE > U64_MAX:
            raise ProtocolError("bad pending")
        pending.append((base, pages))
        index += 2
    if index >= len(parts):
        raise ProtocolError("missing free count")
    f = _dec(parts[index], 40)
    index += 1
    if len(parts) != index + 2 * f:
        raise ProtocolError("free count")
    free = []
    for _ in range(f):
        lo = _dec(parts[index])
        hi = _dec(parts[index + 1])
        index += 2
        free.append((lo, hi))
    problem = validate_free(free)
    if problem:
        raise ProtocolError(problem)
    if state == "idle" and pending:
        raise ProtocolError("idle with pending")
    if state == "held" and not 1 <= len(pending) <= 2:
        raise ProtocolError("held pending count")
    return {"status": status, "state": state, "confirmed": confirmed,
            "actual": actual, "ops": ops, "pending": pending, "free": free}


def compare_fields(expected, actual):
    if expected["status"] != actual["status"]:
        return "status_mismatch"
    if expected["state"] != actual["state"]:
        return "state_mismatch"
    if (expected["confirmed"] != actual["confirmed"]
            or expected["actual"] != actual["actual"]):
        return "version_mismatch"
    if expected["ops"] != actual["ops"]:
        if (expected["ops"] != "-" and actual["ops"] != "-"
                and sorted(expected["ops"]) == sorted(actual["ops"])):
            return "release_order_mismatch"
        return "ops_mismatch"
    if expected["pending"] != actual["pending"]:
        return "pending_mismatch"
    if expected["free"] != actual["free"]:
        return "free_mismatch"
    return None


def run_runner(runner, text, timeout=30.0, max_output=16 * 1024 * 1024):
    if not math.isfinite(timeout) or timeout <= 0 or max_output < 1:
        raise ValueError("invalid runner limits")
    path = Path(runner)
    if not path.is_file():
        return {"returncode": None, "stdout": b"", "stderr": b"", "timeout": False,
                "output_limit": False, "error": "runner missing"}
    resolved = path.resolve()
    cmd = [sys.executable, "-B", str(resolved)] if path.suffix == ".py" else [str(resolved)]
    try:
        fin = tempfile.TemporaryFile()
        fout = tempfile.TemporaryFile()
        ferr = tempfile.TemporaryFile()
        fin.write(text.encode("utf-8"))
        fin.seek(0)
        proc = subprocess.Popen(cmd, stdin=fin, stdout=fout, stderr=ferr)
    except OSError as exc:
        return {"returncode": None, "stdout": b"", "stderr": b"", "timeout": False,
                "output_limit": False, "error": "spawn: " + type(exc).__name__}
    deadline = time.monotonic() + timeout
    timed_out = False
    limit_hit = False
    while proc.poll() is None:
        if time.monotonic() > deadline:
            proc.kill()
            timed_out = True
            break
        if (os.fstat(fout.fileno()).st_size > max_output
                or os.fstat(ferr.fileno()).st_size > max_output):
            proc.kill()
            limit_hit = True
            break
        time.sleep(0.01)
    proc.wait()
    fout.seek(0)
    ferr.seek(0)
    out = fout.read(max_output + 1)
    err = ferr.read(max_output + 1)
    limit_hit = limit_hit or max(len(out), len(err)) > max_output
    fin.close()
    fout.close()
    ferr.close()
    return {"returncode": proc.returncode, "stdout": out, "stderr": err,
            "timeout": timed_out, "output_limit": limit_hit,
            "error": "timeout" if timed_out else ("output limit" if limit_hit else None)}


class ReferenceChecker:
    """Check the Python reference ledger independently of the C output."""

    def __init__(self, harness):
        self.harness = harness
        self.previous_state = "idle"
        self.previous_fields = None
        self.initial_pages = harness.initial_pages

    def _ranges_valid(self, ranges):
        last = None
        total = 0
        for base, pages in ranges:
            if base % PAGE or pages == 0 or base + pages * PAGE > U64_MAX:
                return False, 0
            end = base + pages * PAGE
            if last is not None and base < last:
                return False, 0
            last = end
            total += pages
        return True, total

    def check(self, command, fields):
        problem = validate_free(fields["free"])
        if problem:
            return problem
        live = self.harness.observer.ledger_ranges()
        valid, live_pages = self._ranges_valid(live)
        if not valid:
            return "ledger ranges invalid"
        free_pages = sum((hi - lo) // PAGE for lo, hi in fields["free"])
        if free_pages + live_pages != self.initial_pages:
            return "page conservation"
        for base, pages in live:
            for lo, hi in fields["free"]:
                if base < hi and lo < base + pages * PAGE:
                    return "live/free overlap"
        # Adjacent banks are separate. A matching page total alone can hide
        # a hole compensated by an out-of-bank allocation or a merged range.
        spans = sorted(fields["free"] + [(b, b + n * PAGE) for b, n in live])
        index = 0
        for cursor, end in self.harness.initial_banks:
            while cursor < end:
                if index == len(spans) or spans[index][0] != cursor or spans[index][1] > end:
                    return "bank partition"
                cursor = spans[index][1]
                index += 1
        if index != len(spans):
            return "bank partition"
        if command["op"] == "SNAP" and self.harness.proxy.calls:
            return "service access on snapshot"
        if fields["ops"] != ("".join(self.harness.proxy.ops) if self.harness.proxy.ops else "-"):
            return "ops ledger mismatch"
        if self.previous_state == "quarantined" and command["op"] in (
                "GET", "CHECK", "CLOSE", "SNAP"):
            if self.harness.proxy.calls:
                return "service access after quarantine"
        if fields["status"] == "reused":
            if self.harness.proxy.ops or self.previous_fields is None:
                return "reuse modified service"
            if (fields["actual"] != self.previous_fields["actual"]
                    or fields["free"] != self.previous_fields["free"]
                    or fields["pending"] != self.previous_fields["pending"]):
                return "reuse changed state"
        if command["op"] == "SWAP":
            pending = fields["pending"]
            if not pending or (pending[0][0], pending[0][1]) not in live:
                return "same-address allocation missing"
        self.previous_state = fields["state"]
        self.previous_fields = fields
        return None
