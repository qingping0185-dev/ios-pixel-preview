#!/usr/bin/env python3
"""Random c-cycle trajectories, release faults, and callback modes."""
from __future__ import annotations

import random

from cycle_ref import CycleHarness, parse_run

INIT_LOW = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
INIT_NOLOW = "INIT 2 40960 65536 65536 73728 1 2 2 73728 0 0 0"
INIT_ROLLBACK = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 0 0"
PROFILES = ("GOOD", "MOVE", "ZERO", "LOWPAY")
BAD_PROFILES = ("BOARD", "OTHER", "ENTRY", "RETURN", "WRITE", "OUTPUT",
                "MAP", "OVERLAP", "RESERVED", "PAYLOAD", "SHORT", "NOLOW",
                "LOWRES", "END", "EMPTY")
VALID_PROFILES = ("GOOD", "MOVE")
MARKERS = ("OK", "FAIL", "REENTER", "ABSENT")


def random_case(rng, steps):
    init = INIT_LOW if rng.random() < 0.80 else INIT_NOLOW
    harness = CycleHarness(init)
    lines = [init]
    held_profile = None
    held_generation = None

    def run_line(profile, generation, keep, marker="OK", fault="NONE"):
        return f"RUN {profile} {generation} {keep} {marker} {fault}"

    for _ in range(steps):
        state = harness.lease.snapshot()["state"]
        if state == "held" and held_profile is not None:
            roll = rng.random()
            if roll < 0.26:
                profile, generation, keep = held_profile, held_generation, 1
                marker = rng.choice(("OK", "OK", "REENTER"))
            elif roll < 0.44:
                profile, generation, keep = held_profile, rng.randint(1, (1 << 64) - 1), 1
                marker = rng.choice(("OK", "REENTER"))
            elif roll < 0.60:
                profile = "MOVE" if held_profile == "GOOD" else "GOOD"
                generation, keep = rng.randint(1, (1 << 64) - 1), 1
                marker = rng.choice(("OK", "REENTER"))
            elif roll < 0.74:
                profile, generation, keep = rng.choice(BAD_PROFILES), held_generation, 0
                marker = rng.choice(("OK", "FAIL"))
            elif roll < 0.82:
                profile, generation, keep = "GOOD", 0, 0
                marker = "OK"
            elif roll < 0.91:
                line = "SNAP"
                harness.step(line)
                lines.append(line)
                continue
            else:
                line = "CLOSE NONE"
                harness.step(line)
                lines.append(line)
                held_profile = None
                held_generation = None
                continue
            line = run_line(profile, generation, keep, marker)
        else:
            roll = rng.random()
            if roll < 0.46:
                profile = rng.choice(VALID_PROFILES)
                generation = rng.randint(1, (1 << 64) - 1)
                keep = rng.randint(0, 1)
                marker = rng.choices(("OK", "FAIL", "REENTER", "ABSENT"),
                                     weights=(55, 18, 18, 9), k=1)[0]
                line = run_line(profile, generation, keep, marker)
            elif roll < 0.66:
                line = run_line(rng.choice(BAD_PROFILES), rng.randint(1, (1 << 64) - 1),
                                rng.randint(0, 1), rng.choice(("OK", "FAIL")))
            elif roll < 0.76:
                if rng.random() < 0.5:
                    line = run_line("GOOD", 0, rng.randint(0, 1), "OK")
                else:
                    line = run_line("GOOD", rng.randint(1, (1 << 64) - 1), 2, "OK")
            elif roll < 0.88:
                line = "SNAP"
            else:
                line = "CLOSE NONE"
        out = harness.step(line)
        lines.append(line)
        fields = out.split(" ")
        status, state_after = fields[0], fields[1]
        if line.startswith("RUN "):
            _profile, generation, keep, _marker, _fault = parse_run(line)
            if state_after == "held" and status == "mock_marker" and keep == 1:
                held_profile = _profile
                held_generation = generation
            elif state_after != "held":
                held_profile = None
                held_generation = None
        if state_after != "held":
            # A precheck failure can preserve a held window; only clear when
            # the lease actually reports idle.
            if state_after == "idle":
                held_profile = None
                held_generation = None
    return lines


def generate_random_cases(seed, groups, steps):
    rng = random.Random(seed)
    return [random_case(rng, steps) for _ in range(groups)]


def generate_fault_cases(groups_per_class=20):
    out = []
    for target in ("LOW", "MAIN", "ROLLBACK"):
        for kind in ("DRIFT", "REPLACE", "LOST", "FROZEN"):
            fault = target + "_" + kind
            groups = []
            for index in range(groups_per_class):
                generation = index + 1
                marker = "OK" if index % 2 == 0 else "FAIL"
                if target == "ROLLBACK":
                    lines = [INIT_ROLLBACK,
                             f"RUN GOOD {generation} 0 {marker} {fault}",
                             "SNAP"]
                elif index < 10:
                    lines = [INIT_LOW,
                             f"RUN GOOD {generation} 0 {marker} {fault}",
                             "SNAP"]
                else:
                    lines = [INIT_LOW,
                             f"RUN GOOD {generation} 1 OK NONE",
                             f"CLOSE {fault}", "SNAP"]
                groups.append(lines)
            out.append({"fault_class": fault, "groups": groups})
    return out


def generate_callback_cases(groups_per_class=20):
    out = []
    for mode in ("DROP", "REPLACE", "SWAP"):
        groups = []
        for index in range(groups_per_class):
            keep = index % 2
            groups.append([INIT_LOW,
                           f"RUN GOOD {index + 1} {keep} {mode} NONE",
                           "SNAP"])
        out.append({"callback": mode, "groups": groups})
    return out
