#!/usr/bin/env python3
"""Deterministic random lifecycle and short fault sequences."""
from __future__ import annotations

import random

from window_ref import WindowHarness, PAGE, U64_MAX

MAX_PAGE = 1 << 52
FAULT_TARGETS = ("LOW", "MAIN", "ROLLBACK")
FAULT_KINDS = ("DRIFT", "REPLACE", "LOST", "FROZEN")


def _banks(rng):
    if rng.random() < 0.10:
        top = (U64_MAX // PAGE) * PAGE
        pages = rng.randint(1, 8)
        return [(top - pages * PAGE, top)]
    count = rng.randint(1, 8)
    start = 0 if rng.random() < 0.35 else rng.randint(0, 160)
    current = start
    out = []
    for _ in range(count):
        current += rng.randint(0, 4)
        pages = rng.randint(1, 12)
        lo = current * PAGE
        hi = lo + pages * PAGE
        if hi > U64_MAX:
            break
        out.append((lo, hi))
        current += pages
    return out or [(0, 8192)]


def _policy(rng, banks):
    align = rng.choice([1, 2, 4])
    min_units = rng.choice([1, 1, 2, 3])
    max_units = min_units + rng.randint(1, 8)
    min_pages = align * min_units
    max_pages = align * max_units
    last_end = banks[-1][1]
    ceiling = rng.choice([last_end, last_end - 1 if last_end else 0, U64_MAX])
    if ceiling == 0:
        ceiling = 1
    if rng.random() < 0.35:
        low_pages, low_limit = 0, 0
    else:
        low_pages = align * rng.choice([1, 2, 3])
        low_limit = rng.choice([last_end, last_end - 1 if last_end else 0,
                                banks[0][0] + PAGE - 1, 0])
        if low_limit > U64_MAX:
            low_limit = U64_MAX
    k = rng.randint(0, 7)
    cuts = []
    for _ in range(k):
        if rng.random() < 0.45:
            lo = rng.randrange(0, max(1, last_end - 1))
            hi = lo + rng.randint(1, 3 * PAGE)
            hi = min(hi, U64_MAX)
            if hi > lo:
                cuts.append((lo, hi))
        else:
            lo = rng.randint(0, U64_MAX - 1)
            hi = rng.randint(lo + 1, U64_MAX)
            cuts.append((lo, hi))
    line = f"INIT {len(banks)}"
    for lo, hi in banks:
        line += f" {lo} {hi}"
    line += f" {align} {min_pages} {max_pages} {ceiling} {low_pages} {low_limit} {len(cuts)}"
    for lo, hi in cuts:
        line += f" {lo} {hi}"
    return line


def random_init(rng):
    return _policy(rng, _banks(rng))


def _payload(rng, invalid=False):
    if invalid:
        kind = rng.randrange(3)
        if kind == 0:
            value = rng.randint(0, 100)
            return value, value
        if kind == 1:
            value = rng.randint(1, 100)
            return value, 1 << 52
        return 1, 0
    first = rng.randint(0, 2048)
    return first, first + rng.randint(1, 32)


def random_case(rng, steps):
    init = random_init(rng)
    harness = WindowHarness(init)
    lines = [init]
    held_payload = None
    held_generation = None
    for _ in range(steps):
        state = harness.lease.snapshot()["state"]
        if state == "held" and held_payload is not None:
            roll = rng.random()
            if roll < 0.22:
                action = "reuse"
            elif roll < 0.46:
                action = "new"
            elif roll < 0.54:
                action = "invalid"
            elif roll < 0.67:
                action = "check"
            elif roll < 0.77:
                action = "snap"
            else:
                action = "close"
        elif state == "quarantined":
            action = rng.choice(["get", "check", "close", "snap"])
        else:
            roll = rng.random()
            if roll < 0.66:
                action = "get"
            elif roll < 0.76:
                action = "invalid"
            elif roll < 0.86:
                action = "snap"
            elif roll < 0.92:
                action = "check"
            else:
                action = "close"
        if action == "check":
            line = "CHECK"
        elif action == "snap":
            line = "SNAP"
        elif action == "close":
            line = "CLOSE NONE"
        else:
            if action == "reuse":
                first, end = held_payload
                generation = held_generation
            elif action == "new":
                first, end = _payload(rng)
                generation = rng.randint(1, U64_MAX)
            elif action == "invalid":
                first, end = _payload(rng, invalid=True)
                generation = 0 if rng.random() < 0.5 else rng.randint(1, U64_MAX)
            else:
                first, end = _payload(rng)
                generation = rng.randint(1, U64_MAX)
            line = f"GET {first} {end} {generation} NONE"
        after = harness.step(line)
        lines.append(line)
        fields = after.split(" ")
        status, state_after = fields[0], fields[1]
        if state_after == "held":
            # Keep payload/generation only when a successful GET established it.
            if status in ("acquired", "reused") and action in ("get", "reuse", "new"):
                parts = line.split(" ")
                held_payload = (int(parts[1]), int(parts[2]))
                held_generation = int(parts[3])
        else:
            held_payload = None
            held_generation = None
    return lines


def generate_random_cases(seed, groups, steps):
    rng = random.Random(seed)
    return [random_case(rng, steps) for _ in range(groups)]


def generate_fault_cases(groups_per_class=20):
    out = []
    base_init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
    rollback_init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 40959 0"
    for target in FAULT_TARGETS:
        for kind in FAULT_KINDS:
            fault = target + "_" + kind
            groups = []
            for index in range(groups_per_class):
                generation = index + 1
                if target == "ROLLBACK":
                    lines = [rollback_init,
                             f"GET 12 14 {generation} {fault}",
                             "CHECK", "SNAP"]
                elif index % 2 == 0:
                    lines = [base_init,
                             f"GET 12 14 {generation} NONE",
                             f"CLOSE {fault}", "CHECK"]
                else:
                    lines = [base_init,
                             f"GET 12 14 {generation} NONE",
                             f"GET 10 12 {generation + 1} {fault}", "CHECK"]
                groups.append(lines)
            out.append({"fault_class": fault, "groups": groups})
    return out
