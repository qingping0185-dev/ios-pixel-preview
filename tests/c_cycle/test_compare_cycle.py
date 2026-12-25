#!/usr/bin/env python3
"""Self-tests and fault injections for the c-cycle comparator."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from compare_cycle import compare  # noqa: E402
from cycle_protocol import CycleChecker, compare_fields, parse_output, ProtocolError  # noqa: E402
from cycle_ref import CycleHarness, parse_run  # noqa: E402
from window_ref import ProtocolError as WindowProtocolError  # noqa: E402

INIT = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
LINE_READY = "ready idle 0 1 - 0 2 40960 65536 65536 73728 0 0 - - 0 0"
LINE_RUN = "mock_marker held 3 3 AM 2 40960 2 65536 2 1 49152 65536 1 1 - precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,retain.held 0 0"


def _case(cid, kind, expected, actual, reason=None):
    status = "pass" if expected == actual else "fail"
    return {"id": cid, "kind": kind, "expected": expected, "actual": actual,
            "status": status, "reason": reason or ("match" if status == "pass" else "mismatch")}


def _parse_bad(line):
    try:
        parse_output(line)
    except Exception:
        return "ProtocolError"
    return "accepted"


def _seq(init, lines):
    h = CycleHarness(init)
    out = h.initial_output()
    for line in lines:
        out = h.step(line)
    return parse_output(out)


def _fields(f):
    return (f["status"], f["state"], f["ops"], f["calls"], f["returned"],
            f["nested"], f["events"], f["pack"], f["fallback"])


def self_tests():
    cases = []
    def add(cid, expected, actual):
        cases.append(_case("selftest/" + cid, "selftest", expected, actual))

    base = parse_output(LINE_READY)
    held = parse_output(LINE_RUN)

    add("parse_run", ({"calls": 1, "returned": 1, "nested": "-",
                        "events": "precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,retain.held",
                        "pack": 0, "fallback": 0}, base["status"]),
        ({"calls": held["calls"], "returned": held["returned"],
          "nested": held["nested"], "events": held["events"],
          "pack": held["pack"], "fallback": held["fallback"]}, base["status"]))
    add("parse_nonrun", (0, 0, "-", "-", 0, 0),
        (base["calls"], base["returned"], base["nested"], base["events"],
         base["pack"], base["fallback"]))
    parts = LINE_RUN.split(" ")
    parts[-6] = "2"
    add("bad_calls", "ProtocolError", _parse_bad(" ".join(parts)))
    parts = LINE_RUN.split(" ")
    parts[-5] = "2"
    add("bad_returned", "ProtocolError", _parse_bad(" ".join(parts)))
    parts = LINE_RUN.split(" ")
    parts[-4] = "nested"
    add("bad_nested", "ProtocolError", _parse_bad(" ".join(parts)))
    parts = LINE_RUN.split(" ")
    parts[-2] = "2"
    add("bad_pack", "ProtocolError", _parse_bad(" ".join(parts)))
    parts = LINE_RUN.split(" ")
    parts[-3] = "bad"
    add("bad_events", "ProtocolError", _parse_bad(" ".join(parts)))
    add("bad_prefix", "ProtocolError", _parse_bad("mock_marker"))

    def mutate(field, value):
        x = copy.deepcopy(held)
        x[field] = value
        return compare_fields(held, x)

    add("cmp_status", "status_mismatch", mutate("status", "closed"))
    add("cmp_state", "state_mismatch", mutate("state", "idle"))
    add("cmp_confirmed", "version_mismatch", mutate("confirmed", 4))
    add("cmp_actual", "version_mismatch", mutate("actual", 4))
    add("cmp_ops", "ops_mismatch", mutate("ops", "AMR"))
    add("cmp_pending", "pending_mismatch", mutate("pending", [(40960, 2)]))
    add("cmp_free", "free_mismatch", mutate("free", [(45056, 65536)]))
    add("cmp_calls", "calls_mismatch", mutate("calls", 0))
    add("cmp_returned", "returned_mismatch", mutate("returned", 0))
    add("cmp_nested", "nested_mismatch", mutate("nested", "reentrant"))
    add("cmp_pack", "pack_mismatch", mutate("pack", 1))
    add("cmp_fallback", "fallback_mismatch", mutate("fallback", 1))
    events = copy.deepcopy(held["event_list"])
    events[0], events[1] = events[1], events[0]
    add("cmp_event_order", "event_order_mismatch",
        (lambda x: (x.__setitem__("event_list", events), compare_fields(held, x))[1])(copy.deepcopy(held)))
    ev2 = copy.deepcopy(held["event_list"])
    ev2[-1] = "check.idle"
    add("cmp_events", "events_mismatch",
        (lambda x: (x.__setitem__("event_list", ev2), compare_fields(held, x))[1])(copy.deepcopy(held)))

    add("init", ("ready", "idle", "-", 0, 0, "-", "-", 0, 0), _fields(base))
    add("keep", ("mock_marker", "held", "AM", 1, 1, "-",
                 "precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,retain.held", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 1 OK NONE"])))
    add("reuse", ("mock_marker", "held", "-", 1, 1, "-",
                  "precheck.ok,acquire.reused,regions.ok,simulate.mock_marker,check.valid,retain.held", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 1 OK NONE", "RUN GOOD 1 1 OK NONE"])))
    add("renew", ("mock_marker", "held", "RRAM", 1, 1, "-",
                  "precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,retain.held", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 1 OK NONE", "RUN GOOD 2 1 OK NONE"])))
    add("move", ("mock_marker", "idle", "RRAMRR", 1, 1, "-",
                 "precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,cleanup.closed", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 1 OK NONE", "RUN MOVE 2 0 OK NONE"])))
    add("fail", ("marker_failed", "idle", "AMRR", 1, 1, "-",
                 "precheck.ok,acquire.acquired,regions.ok,simulate.marker_failed,check.valid,cleanup.closed", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 0 FAIL NONE"])))
    add("reenter", ("mock_marker", "idle", "AMRR", 1, 1, "reentrant",
                    "precheck.ok,acquire.acquired,regions.ok,simulate.mock_marker,check.valid,cleanup.closed", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 0 REENTER NONE"])))
    add("board", ("unknown_target", "idle", "-", 0, 0, "-", "precheck.unknown_target", 0, 0),
        _fields(_seq(INIT, ["RUN BOARD 1 0 OK NONE"])))
    add("absent", ("no_output", "idle", "-", 0, 0, "-", "precheck.no_output", 0, 0),
        _fields(_seq(INIT, ["RUN GOOD 1 0 ABSENT NONE"])))
    add("close", ("closed", "idle", "-", 0, 0, "-", "-", 0, 0),
        _fields(_seq(INIT, ["CLOSE NONE"])))
    add("snap", ("snapshot", "idle", "-", 0, 0, "-", "-", 0, 0),
        _fields(_seq(INIT, ["SNAP"])))

    # Independent checker tests.
    h = CycleHarness(INIT)
    chk = CycleChecker(h)
    initial = parse_output(h.initial_output())
    add("bank_cover", None, chk.check({"op": "INIT"}, initial))
    h = CycleHarness(INIT)
    chk = CycleChecker(h)
    initial = parse_output(h.initial_output())
    chk.check({"op": "INIT"}, initial)
    f = parse_output(h.step("RUN GOOD 1 1 OK NONE"))
    chk.check({"op": "RUN"}, f, parse_run("RUN GOOD 1 1 OK NONE"))
    f = parse_output(h.step("RUN BOARD 1 0 OK NONE"))
    add("precheck_preserve", None, chk.check({"op": "RUN"}, f,
                                            parse_run("RUN BOARD 1 0 OK NONE")))
    h = CycleHarness(INIT)
    chk = CycleChecker(h)
    initial = parse_output(h.initial_output())
    chk.check({"op": "INIT"}, initial)
    bad = parse_output(h.step("RUN BOARD 1 0 OK NONE"))
    bad["calls"] = 1
    bad["returned"] = 1
    bad["event_list"] = ["simulate.mock_marker"]
    bad["events"] = "simulate.mock_marker"
    add("unauthorized_target", "unauthorized target called marker",
        chk.check({"op": "RUN"}, bad, parse_run("RUN BOARD 1 0 OK NONE")))
    h = CycleHarness(INIT)
    chk = CycleChecker(h)
    initial = parse_output(h.initial_output())
    initial["pack"] = 1
    add("pack_flag", "pack/fallback flag set", chk.check({"op": "INIT"}, initial))
    return cases


def _mutant_script(mode, fixture):
    return f'''import subprocess, sys, time
BASE = {str(fixture)!r}
MODE = {mode!r}
if MODE == "hang":
    time.sleep(5)
    raise SystemExit(0)
data = sys.stdin.buffer.read()
p = subprocess.run([sys.executable, "-B", BASE], input=data,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
if MODE == "garbage":
    sys.stdout.buffer.write(p.stdout + b"\\xff\\n")
    raise SystemExit(p.returncode)
lines = p.stdout.decode("utf-8", "replace").splitlines()
if MODE == "missing":
    lines = lines[:-1]
elif MODE == "extra":
    lines.append("ready idle 0 1 - 0 2 40960 65536 65536 73728 0 0 - - 0 0")
elif lines:
    if MODE == "pending":
        run_index = next((i for i, x in enumerate(lines)
                          if x.startswith("mock_marker ") and x.split(" ")[5] != "0"), 0)
    else:
        run_index = next((i for i, x in enumerate(lines) if x.startswith("mock_marker ")), 0)
    if MODE in ("status", "state", "version", "ops", "pending", "calls",
                "returned", "event_order", "pack", "fallback"):
        parts = lines[run_index].split(" ")
        if MODE == "status":
            parts[0] = "closed"
        elif MODE == "state":
            parts[1] = "quarantined"
        elif MODE == "version":
            parts[2] = str(int(parts[2]) + 1)
        elif MODE == "ops":
            parts[4] = "AMR"
        elif MODE == "pending":
            pending_count = int(parts[5])
            if pending_count > 0:
                del parts[6 + 2 * (pending_count - 1):8 + 2 * (pending_count - 1)]
                parts[5] = str(pending_count - 1)
        elif MODE == "calls":
            parts[-6] = "0"
        elif MODE == "returned":
            parts[-5] = "0"
        elif MODE == "pack":
            parts[-2] = "1"
        elif MODE == "fallback":
            parts[-1] = "1"
        elif MODE == "event_order":
            events = parts[-3].split(",")
            if len(events) >= 2:
                events[0], events[1] = events[1], events[0]
                parts[-3] = ",".join(events)
        lines[run_index] = " ".join(parts)
    elif MODE == "free":
        parts = lines[0].split(" ")
        parts[7] = "45056"
        lines[0] = " ".join(parts)
    elif MODE == "nested":
        for i, line in enumerate(lines):
            if " reentrant " in line:
                lines[i] = line.replace(" reentrant ", " - ", 1)
                break
for line in lines:
    sys.stdout.write(line)
    sys.stdout.write(chr(10))
if MODE == "exit":
    raise SystemExit(3)
raise SystemExit(p.returncode)
'''


def mutation_cases(contract, fixture, seed):
    specs = [
        ("status", "status_mismatch"),
        ("state", "state_mismatch"),
        ("version", "version_mismatch"),
        ("ops", "ops_mismatch"),
        ("pending", "pending_mismatch"),
        ("free", "free_mismatch"),
        ("calls", "calls_mismatch"),
        ("returned", "returned_mismatch"),
        ("nested", "nested_mismatch"),
        ("event_order", "event_order_mismatch"),
        ("pack", "pack_mismatch"),
        ("fallback", "fallback_mismatch"),
        ("missing", "missing_line"),
        ("extra", "extra_line"),
        ("exit", "nonzero_exit"),
        ("garbage", "bad_encoding"),
        ("hang", "timeout"),
    ]
    out = []
    for mode, expected_reason in specs:
        with tempfile.TemporaryDirectory(prefix="c-cycle mutant ") as td:
            runner = Path(td) / ("mutant_" + mode + ".py")
            runner.write_text(_mutant_script(mode, fixture), encoding="utf-8")
            result = compare(runner, contract, seed=seed, groups=1, steps=2,
                             fault_groups=1, callback_groups=1, timeout=1.0)
        first = next((c for c in result["cases"] if c.get("status") == "fail"), None)
        reason = None
        first_failure = None
        if first is not None:
            reason = first.get("reason")
            first_failure = first.get("first_diff")
            actual = first.get("actual")
            if first_failure is None and isinstance(actual, dict):
                first_failure = actual.get("first_failure")
            if reason in ("first fault mismatch", "first callback mismatch",
                          "first random mismatch"):
                ff = actual.get("first_failure") if isinstance(actual, dict) else None
                if ff:
                    reason = ff.get("reason", reason)
        detected = reason == expected_reason
        if mode not in ("extra", "exit", "garbage", "hang"):
            detected = bool(detected and first_failure and first_failure["prefix"]
                            and first_failure["prefix"][0].startswith("INIT ")
                            and len(first_failure["prefix"]) == first_failure["step"] + 1)
        out.append({"id": "mutation/" + mode, "expected_reason": expected_reason,
                    "actual_reason": reason, "first_failure": first_failure,
                    "detected": detected, "status": "pass" if detected else "fail",
                    "reason": "fault detected" if detected else "fault not detected"})
    return out


def _expected_model(contract_path):
    from compare_cycle import load_contract
    contract = load_contract(contract_path)
    expected = (Path(contract_path).parent / "expected.txt").read_text(
        encoding="utf-8").splitlines()
    model = []
    for case in contract["cases"]:
        h = CycleHarness(case["lines"][0])
        model.append(h.initial_output())
        for line in case["lines"][1:]:
            model.append(h.step(line))
    return expected == model, len(expected)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", default="fixtures/c-cycle-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--json", type=Path,
                        default=Path("c-cycle-diff-results.json"))
    args = parser.parse_args(argv)
    try:
        expected_ok, expected_lines = _expected_model(args.contract)
        fixture = SCRIPTS / "fixture_runner.py"
        result = compare(fixture, args.contract, seed=args.seed, groups=args.groups,
                         steps=args.steps, fault_groups=20, callback_groups=20,
                         timeout=30.0)
        mutations = mutation_cases(args.contract, fixture, args.seed)
    except (OSError, ValueError, subprocess.SubprocessError, ProtocolError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2
    cases = list(result["cases"])
    cases.append(_case("reference/expected", "reference",
                       {"lines": expected_lines, "match": True},
                       {"lines": expected_lines, "match": expected_ok},
                       "Python reference vs expected.txt"))
    cases += self_tests()
    failed = sum(1 for c in cases if c["status"] != "pass")
    mut_failed = sum(1 for m in mutations if m["status"] != "pass")
    counts = Counter(c["status"] for c in cases)
    summary = {
        "fixed_cases": result["summary"].get("fixed_cases", 0),
        "fixed_steps": result["summary"].get("fixed_steps", 0),
        "fixed_failed": result["summary"].get("fixed_failed", 0),
        "random_groups": result["summary"].get("random_groups", 0),
        "random_steps": result["summary"].get("random_steps", 0),
        "random_failed": result["summary"].get("random_failed", 0),
        "fault_classes": result["summary"].get("fault_classes", 0),
        "fault_groups": result["summary"].get("fault_groups", 0),
        "fault_steps": result["summary"].get("fault_steps", 0),
        "fault_failed": result["summary"].get("fault_failed", 0),
        "callback_classes": result["summary"].get("callback_classes", 0),
        "callback_groups": result["summary"].get("callback_groups", 0),
        "callback_steps": result["summary"].get("callback_steps", 0),
        "callback_failed": result["summary"].get("callback_failed", 0),
        "self_tests": sum(1 for c in cases if c["kind"] == "selftest"),
        "self_failed": sum(1 for c in cases if c["kind"] == "selftest" and c["status"] == "fail"),
        "mutations": len(mutations),
        "mutations_detected": len(mutations) - mut_failed,
        "runner_kind": result.get("runner_kind"), "real_c": result.get("real_c"),
        "pass_cases": counts.get("pass", 0), "fail_cases": counts.get("fail", 0),
        "blocked_cases": counts.get("blocked", 0), "not_run_cases": counts.get("not_run", 0),
        "status": "pass" if failed == 0 and mut_failed == 0 else "fail",
    }
    digests = list(result["input_digests"])
    for p in (SCRIPTS / "compare_cycle.py", SCRIPTS / "cycle_ref.py",
              SCRIPTS / "cycle_protocol.py", SCRIPTS / "cycle_cases.py",
              SCRIPTS / "fixture_runner.py", Path(__file__)):
        digests.append({"path": p.resolve().relative_to(ROOT).as_posix(),
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    out = {
        "command": "python -B " + " ".join(shlex.quote(x) for x in sys.argv),
        "input_digests": digests,
        "environment": {"python": sys.version.split()[0],
                        "implementation": sys.implementation.name},
        "seed": args.seed, "runner_kind": result.get("runner_kind"),
        "real_c": result.get("real_c"), "cases": cases, "summary": summary,
        "mutations": mutations,
        "notes": [
            "The fixture and reference both use the integrated Python run_cycle and OwnedLease.",
            "Real C pc_trace was not compiled or executed by this test entry.",
            "C internal call counts are covered by native C assertions.",
        ],
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{summary['self_tests']} self-tests; fixed_failed={summary['fixed_failed']} "
          f"random_failed={summary['random_failed']} "
          f"fault_failed={summary['fault_failed']} callback_failed={summary['callback_failed']} "
          f"mutations={summary['mutations_detected']}/{summary['mutations']}; "
          f"status={summary['status']}")
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
