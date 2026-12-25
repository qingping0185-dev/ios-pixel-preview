#!/usr/bin/env python3
"""Cycle output parsing, field comparison, and independent checks."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CWIN = ROOT / "tests/c_window"
sys.path.insert(0, str(CWIN))
from window_protocol import parse_output as parse_window_output, compare_fields as compare_window_fields, validate_free  # noqa: E402

PAGE = 4096
MARKER_PROFILES = {"GOOD", "MOVE", "ZERO", "LOWPAY"}
PRECHECK_STATUSES = {"invalid_request", "unknown_target", "no_entry", "return_unknown",
                     "storage_not_cleared", "no_map", "no_output"}
PHASES = {"precheck", "acquire", "regions", "simulate", "check", "ownership",
          "retain", "cleanup", "quarantine", "reenter"}


class ProtocolError(ValueError):
    pass


def parse_events(text):
    if text == "-":
        return []
    values = text.split(",")
    if not values or len(values) > 8:
        raise ProtocolError("empty events")
    for value in values:
        if value.count(".") != 1:
            raise ProtocolError("bad event")
        phase, status = value.split(".")
        if phase not in PHASES or not status or not status.isascii() or not status.isidentifier():
            raise ProtocolError("bad event phase")
    return values


def parse_output(line):
    if "\n" in line or "\r" in line:
        raise ProtocolError("embedded newline")
    parts = line.split(" ")
    if len(parts) < 13:
        raise ProtocolError("short cycle output")
    prefix = " ".join(parts[:-6])
    fields = parse_window_output(prefix)
    calls, returned, nested, events, pack, fallback = parts[-6:]
    if calls not in ("0", "1") or returned not in ("0", "1"):
        raise ProtocolError("bad calls/returned")
    if nested not in ("-", "reentrant"):
        raise ProtocolError("bad nested")
    if pack not in ("0", "1") or fallback not in ("0", "1"):
        raise ProtocolError("bad flags")
    fields.update({"calls": int(calls), "returned": int(returned),
                   "nested": nested, "events": events,
                   "pack": int(pack), "fallback": int(fallback)})
    fields["event_list"] = parse_events(events)
    return fields


def compare_fields(expected, actual):
    reason = compare_window_fields(expected, actual)
    if reason:
        return reason
    for key in ("calls", "returned", "nested"):
        if expected[key] != actual[key]:
            return key + "_mismatch"
    if expected["pack"] != actual["pack"]:
        return "pack_mismatch"
    if expected["fallback"] != actual["fallback"]:
        return "fallback_mismatch"
    if expected["event_list"] != actual["event_list"]:
        if (sorted(expected["event_list"]) == sorted(actual["event_list"])):
            return "event_order_mismatch"
        return "events_mismatch"
    return None


class CycleChecker:
    """Independent checks on the Python-owned ledger and cycle output."""

    def __init__(self, harness):
        self.harness = harness
        self.initial_banks = list(harness.window.initial_banks)
        self.initial_pages = harness.window.initial_pages
        self.previous_state = "idle"
        self.previous_fields = None

    def _live(self):
        return self.harness.observer.ledger_ranges()

    def _bank_cover(self, free, live):
        items = [(a, b, "free") for a, b in free] + [
            (base, base + pages * PAGE, "live") for base, pages in live]
        for bank_lo, bank_hi in self.initial_banks:
            inside = sorted((a, b, tag) for a, b, tag in items
                            if bank_lo <= a and b <= bank_hi)
            position = bank_lo
            for a, b, _tag in inside:
                if a != position:
                    return "bank not completely covered"
                position = b
            if position != bank_hi:
                return "bank not completely covered"
        for a, b, _tag in items:
            if not any(bank_lo <= a and b <= bank_hi
                       for bank_lo, bank_hi in self.initial_banks):
                return "range outside initial bank"
        return None

    def check(self, command, fields, run_info=None):
        problem = validate_free(fields["free"])
        if problem:
            return problem
        live = self._live()
        if fields["pack"] != 0 or fields["fallback"] != 0:
            return "pack/fallback flag set"
        if fields["calls"] not in (0, 1) or fields["returned"] not in (0, 1):
            return "call/return count"
        if fields["returned"] > fields["calls"]:
            return "returned without call"
        if self._bank_cover(fields["free"], live):
            return "bank not completely covered"
        if fields["ops"] != ("".join(self.harness.proxy.ops)
                             if self.harness.proxy.ops else "-"):
            return "ops ledger mismatch"
        if command["op"] != "RUN":
            if fields["calls"] or fields["returned"] or fields["nested"] != "-" or fields["events"] != "-":
                return "non-RUN cycle fields not zero"
        if command["op"] == "SWAP":
            pending = fields["pending"]
            if not pending or (pending[0][0], pending[0][1]) not in live:
                return "same-address allocation missing"
        if self.previous_state == "quarantined" and command["op"] in ("RUN", "CLOSE", "SNAP"):
            if self.harness.proxy.calls:
                return "service access after quarantine"
        if run_info is not None:
            profile, _generation, _keep, marker, _fault = run_info
            if fields["calls"] == 1:
                if not any(x in ("simulate.mock_marker", "simulate.marker_failed")
                           for x in fields["event_list"]):
                    return "output without simulate event"
                if fields["returned"] != 1:
                    return "output without return"
            if profile in ("BOARD", "OTHER") and (fields["calls"] or fields["returned"]):
                return "unauthorized target called marker"
            if fields["status"] in PRECHECK_STATUSES and (fields["calls"] or fields["returned"]):
                return "precheck rejected target called marker"
            if marker == "REENTER":
                if "simulate.mock_marker" in fields["event_list"] and fields["nested"] != "reentrant":
                    return "reentrant marker without nested result"
            elif fields["nested"] != "-":
                return "nested result without reentrant marker"
            if marker == "SWAP" and fields["calls"] == 1:
                pending = fields["pending"]
                if (fields["state"] != "quarantined" or not pending
                        or tuple(pending[0]) not in live or fields["actual"] != fields["confirmed"] + 2):
                    return "same-address swap did not preserve replacement"
            if marker == "REPLACE" and fields["calls"] == 1:
                pending = fields["pending"]
                if fields["state"] != "held" or not pending or (
                        pending[0][0], pending[0][1]) not in live:
                    return "same-address replace not retained"
            if fields["status"] in PRECHECK_STATUSES:
                if fields["ops"] != "-":
                    return "precheck modified window"
                if self.previous_fields is not None:
                    for key in ("state", "confirmed", "actual", "pending", "free"):
                        if fields[key] != self.previous_fields[key]:
                            return "precheck changed prior window"
        self.previous_state = fields["state"]
        self.previous_fields = fields
        return None
