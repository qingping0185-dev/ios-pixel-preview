#!/usr/bin/env python3
"""Python reference harness for the c-cycle protocol."""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
CWIN = ROOT / "tests/c_window"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(CWIN))
from host_diagnostic import SyntheticTarget  # noqa: E402
from loader_caller import run_cycle  # noqa: E402
from window_ref import WindowHarness, ProtocolError, FaultNotHit, PAGE  # noqa: E402

PROFILES = {
    "GOOD": SyntheticTarget(),
    "BOARD": SyntheticTarget(identity="caiman"),
    "OTHER": SyntheticTarget(identity="other"),
    "ENTRY": SyntheticTarget(has_entry=False),
    "RETURN": SyntheticTarget(return_to_mock=False),
    "WRITE": SyntheticTarget(persistent_writes=True),
    "OUTPUT": SyntheticTarget(output_available=False),
    "MAP": SyntheticTarget(memory=None),
    "OVERLAP": SyntheticTarget(memory=((8, 17), (16, 18))),
    "RESERVED": SyntheticTarget(reserved=(10, 11)),
    "PAYLOAD": SyntheticTarget(payload=(11, 14)),
    "MOVE": SyntheticTarget(payload=(13, 15)),
    "SHORT": SyntheticTarget(requested=(10, 11)),
    "NOLOW": SyntheticTarget(memory=((8, 16),)),
    "LOWRES": SyntheticTarget(reserved=(16, 18)),
    "LOWPAY": SyntheticTarget(payload=(16, 18)),
    "ZERO": SyntheticTarget(memory=((0, 4), (16, 18)), requested=(0, 2)),
    "END": SyntheticTarget(requested=(10, 1 << 52)),
    "EMPTY": SyntheticTarget(payload=(12, 12)),
}
MARKERS = ("OK", "FAIL", "ABSENT", "REENTER", "DROP", "REPLACE", "SWAP")


def parse_run(line):
    parts = line.split(" ")
    if len(parts) != 6 or parts[0] != "RUN":
        raise ProtocolError("RUN arguments")
    profile, generation, keep, marker, fault = parts[1:]
    if profile not in PROFILES:
        raise ProtocolError("bad profile")
    if len(generation) > 20 or not generation.isascii() or not generation.isdigit() or (len(generation) > 1 and generation[0] == "0"):
        raise ProtocolError("bad generation")
    gen = int(generation)
    if gen > (1 << 64) - 1:
        raise ProtocolError("generation overflow")
    if keep not in ("0", "1", "2"):
        raise ProtocolError("bad keep")
    if marker not in MARKERS:
        raise ProtocolError("bad marker")
    if fault != "NONE":
        target, kind = fault.split("_", 1) if "_" in fault else ("", "")
        if target not in ("LOW", "MAIN", "ROLLBACK") or kind not in ("DRIFT", "REPLACE", "LOST", "FROZEN"):
            raise ProtocolError("bad fault")
    return profile, gen, int(keep), marker, fault


class CycleHarness:
    def __init__(self, init_line):
        self.window = WindowHarness(init_line)
        self.lease = self.window.lease
        self.observer = self.window.observer
        self.proxy = self.window.proxy
        self.nested = "-"

    def initial_output(self):
        return self.window.initial_output() + " 0 0 - - 0 0"

    def _run(self, line):
        profile, generation, keep, marker, fault = parse_run(line)
        target = PROFILES[profile]
        self.proxy.reset_step(fault)
        self.nested = "-"

        calls = 0
        completed = False

        def marker_action(message):
            if message != "OK":
                return False
            if marker == "OK":
                return True
            if marker == "FAIL":
                return False
            if marker == "REENTER":
                nested = run_cycle(self.lease, target, lambda m: True,
                                   generation=generation, keep=False)
                self.nested = nested.get("status", "-")
                return (self.nested == "reentrant" and nested["marker_calls"] == 0
                        and not nested["returned_to_mock"] and not nested["allow_pack"]
                        and not nested["fallback_allowed"])
            if marker == "DROP":
                return self.lease.close()["status"] == "closed"
            if marker == "REPLACE":
                return (self.lease.close()["status"] == "closed" and
                        self.lease.acquire(target.payload, generation)["status"] == "acquired")
            if marker == "SWAP":
                snap = self.lease.snapshot()
                pending = snap.get("outstanding") or []
                if not pending:
                    return False
                base, pages = pending[0]
                handle = self.observer.handle_for(base, pages)
                if handle is None:
                    return False
                current = self.observer.actual_key()
                first = self.observer.release_owned(base, pages, current, handle)
                if first.get("status") != "ok":
                    return False
                second = self.observer.allocate_at(base, pages, current + 1)
                return second.get("status") == "ok"
            return False

        def marker_cb(message):
            nonlocal calls, completed
            calls += 1
            answer = marker_action(message)
            completed = message == "OK" and (answer or marker == "FAIL")
            return answer

        output = None if marker == "ABSENT" else marker_cb
        result = run_cycle(self.lease, target, output, generation=generation,
                           keep=(bool(keep) if keep in (0, 1) else keep))
        if calls != result["marker_calls"] or calls > 1 or (calls and not completed):
            raise ProtocolError("callback count or preparation failed")
        snap = self.lease.snapshot()
        if result["state"] != snap["state"] or result["outstanding"] != snap["outstanding"]:
            raise ProtocolError("reported snapshot differs from lease")
        if fault != "NONE" and not self.proxy.fault_hit:
            raise FaultNotHit("fault not hit: " + fault)
        prefix = self.window._output(result["status"])
        events = ",".join(e["op"] + "." + e["status"] for e in result.get("trace", []))
        if not events:
            events = "-"
        return (prefix + " " + str(result["marker_calls"]) + " "
                + ("1" if result.get("returned_to_mock") else "0") + " "
                + self.nested + " " + events
                + f" {int(result['allow_pack'])} {int(result['fallback_allowed'])}")

    def step(self, line):
        if line.startswith("RUN "):
            return self._run(line)
        return self.window.step(line) + " 0 0 - - 0 0"
