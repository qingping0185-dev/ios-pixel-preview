#!/usr/bin/env python3
"""Pure-Python c-cycle protocol test double, not a fallback for C."""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from cycle_ref import CycleHarness, ProtocolError  # noqa: E402


def main() -> int:
    harness = None
    for line in sys.stdin.read().splitlines():
        if not line:
            print("empty input line", file=sys.stderr)
            return 2
        if line.startswith("INIT "):
            harness = CycleHarness(line)
            print(harness.initial_output())
            continue
        if harness is None:
            print("INIT required", file=sys.stderr)
            return 2
        print(harness.step(line))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
