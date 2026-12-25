#!/usr/bin/env python3
"""Self-tests and ten fault injections for the c-window comparator."""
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
from compare_window import compare  # noqa: E402
from window_protocol import (ReferenceChecker, ProtocolError, compare_fields, load_contract,
                             parse_output)  # noqa: E402
from window_ref import WindowHarness, FaultNotHit  # noqa: E402

LINE1 = "ready idle 0 1 - 0 2 40960 65536 65536 73728"
LINE2 = "acquired held 3 3 AM 2 40960 2 65536 2 1 49152 65536"


def _case(cid, kind, expected, actual, reason=None):
    status = "pass" if expected == actual else "fail"
    out = {"id": cid, "kind": kind, "expected": expected, "actual": actual,
           "status": status, "reason": reason or ("match" if status == "pass" else "mismatch")}
    return out


def _parse_bad(line):
    try:
        parse_output(line)
    except ProtocolError:
        return "ProtocolError"
    return "accepted"


def _seq(init, lines):
    h = WindowHarness(init)
    out = h.initial_output()
    for line in lines:
        out = h.step(line)
    return parse_output(out)


def _select(f):
    return (f["status"], f["state"], f["confirmed"], f["actual"],
            f["ops"], len(f["pending"]), len(f["free"]))


def self_tests():
    cases = []
    def add(cid, expected, actual):
        cases.append(_case("selftest/" + cid, "selftest", expected, actual))

    base = parse_output(LINE1)
    held = parse_output(LINE2)

    add("ascii_only", "ProtocolError", _parse_bad(LINE1.replace(" 1 ", " \u0661 ")))
    init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
    checker = ReferenceChecker(WindowHarness(init))
    merged = dict(base, free=[(40960, 73728)])
    add("adjacent_bank_merge", "bank partition", checker.check({"op": "INIT"}, merged))
    try:
        _seq(init, ["TAKE 57344 1", "GET 12 14 1 NONE", "CLOSE LOW_DRIFT"])
    except FaultNotHit:
        add("failed_drift", "rejected", "rejected")
    else:
        add("failed_drift", "rejected", "accepted")
    add("parse_ready", {"status": "ready", "state": "idle", "confirmed": 0,
                        "actual": 1, "ops": "-", "pending": [], "free":
                        [(40960, 65536), (65536, 73728)]}, base)
    add("parse_held", {"status": "acquired", "state": "held", "confirmed": 3,
                       "actual": 3, "ops": "AM", "pending": [(40960, 2), (65536, 2)],
                       "free": [(49152, 65536)]}, held)
    add("bad_state", "ProtocolError", _parse_bad(LINE1.replace(" idle ", " run ")))
    add("bad_ops", "ProtocolError", _parse_bad(LINE2.replace(" AM ", " AX ")))
    add("bad_pending_count", "ProtocolError", _parse_bad(LINE1.replace(" - 0 ", " - 3 ")))
    add("unaligned_free", "ProtocolError", _parse_bad(LINE1.replace(" 40960 ", " 40961 ")))
    add("overlap_free", "ProtocolError", _parse_bad(
        "ok idle 0 1 - 0 2 40960 65536 45056 65536"))
    add("idle_pending", "ProtocolError", _parse_bad(
        "ready idle 0 1 - 1 40960 2 1 65536 73728"))

    def mutate(field, value):
        x = copy.deepcopy(held)
        x[field] = value
        return compare_fields(held, x)

    add("cmp_status", "status_mismatch", mutate("status", "closed"))
    add("cmp_state", "state_mismatch", mutate("state", "idle"))
    add("cmp_confirmed", "version_mismatch", mutate("confirmed", 4))
    add("cmp_actual", "version_mismatch", mutate("actual", 4))
    add("cmp_release_order", "release_order_mismatch", mutate("ops", "MA"))
    add("cmp_ops", "ops_mismatch", mutate("ops", "RR"))
    add("cmp_pending", "pending_mismatch", mutate("pending", [(40960, 2)]))
    add("cmp_pending_order", "pending_mismatch",
        mutate("pending", [(65536, 2), (40960, 2)]))
    add("cmp_free_lo", "free_mismatch", mutate("free", [(45056, 65536)]))
    add("cmp_free_hi", "free_mismatch", mutate("free", [(49152, 73728)]))
    add("cmp_free_count", "free_mismatch", mutate("free", []))
    add("cmp_match", None, compare_fields(held, held))

    init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
    add("init_fields", ("ready", "idle", 0, 1, "-", 0, 2),
        _select(parse_output(WindowHarness(init).initial_output())))
    add("get_acquired", ("acquired", "held", 3, 3, "AM", 2, 1),
        _select(_seq(init, ["GET 12 14 1 NONE"])))
    add("get_reuse", ("reused", "held", 3, 3, "-", 2, 1),
        _select(_seq(init, ["GET 12 14 1 NONE", "GET 12 14 1 NONE"])))
    add("invalid_payload", ("invalid_request", "held", 3, 3, "-", 2, 1),
        _select(_seq(init, ["GET 12 14 1 NONE", "GET 12 12 2 NONE"])))
    add("low_unavailable", ("low_unavailable", "idle", 3, 3, "AMR", 0, 2),
        _select(_seq("INIT 2 40960 65536 65536 73728 1 2 2 73728 2 40959 0",
                     ["GET 12 14 1 NONE"])))
    add("blocked_init", ("ready", "idle", 0, 0, "-", 0, 0),
        _select(parse_output(WindowHarness(
            "INIT 0 1 2 2 73728 2 73727 0").initial_output())))
    add("close_idle", ("closed", "idle", 0, 1, "-", 0, 2),
        _select(_seq(init, ["CLOSE NONE"])))
    add("snapshot_held", ("snapshot", "held", 3, 3, "-", 2, 1),
        _select(_seq(init, ["GET 12 14 1 NONE", "SNAP"])))

    low_init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0"
    rollback_init = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 40959 0"
    faults = [
        ("low_drift", low_init, ["GET 12 14 1 NONE", "CLOSE LOW_DRIFT"],
         ("cleanup_failed", "quarantined", 3, 4, "R", 2, 2)),
        ("low_replace", low_init, ["GET 12 14 1 NONE", "CLOSE LOW_REPLACE"],
         ("cleanup_failed", "quarantined", 3, 5, "R", 2, 1)),
        ("low_lost", low_init, ["GET 12 14 1 NONE", "CLOSE LOW_LOST"],
         ("cleanup_failed", "quarantined", 3, 4, "R", 2, 2)),
        ("low_frozen", low_init, ["GET 12 14 1 NONE", "CLOSE LOW_FROZEN"],
         ("ownership_unknown", "quarantined", 3, 4, "R", 2, 2)),
        ("main_lost", low_init, ["GET 12 14 1 NONE", "CLOSE MAIN_LOST"],
         ("cleanup_failed", "quarantined", 4, 5, "RR", 1, 2)),
        ("main_frozen", low_init, ["GET 12 14 1 NONE", "CLOSE MAIN_FROZEN"],
         ("ownership_unknown", "quarantined", 4, 5, "RR", 1, 2)),
        ("rollback_drift", rollback_init, ["GET 12 14 1 ROLLBACK_DRIFT"],
         ("rollback_failed", "quarantined", 2, 3, "AMR", 1, 3)),
        ("rollback_frozen", rollback_init, ["GET 12 14 1 ROLLBACK_FROZEN"],
         ("rollback_failed", "quarantined", 2, 3, "AMR", 1, 2)),
    ]
    for name, init_line, lines, expected in faults:
        add("fault_" + name, expected, _select(_seq(init_line, lines)))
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
    lines.append("ok 0 - 0")
elif MODE == "version" and lines:
    parts = lines[0].split(" ")
    parts[2] = str(int(parts[2]) + 1)
    lines[0] = " ".join(parts)
elif MODE == "state" and len(lines) > 1:
    parts = lines[1].split(" ")
    parts[1] = "quarantined"
    lines[1] = " ".join(parts)
elif MODE == "ops":
    for i, line in enumerate(lines):
        if " RRAM " in line:
            lines[i] = line.replace(" RRAM ", " RAMR ", 1)
            break
elif MODE == "free" and lines:
    parts = lines[0].split(" ")
    parts[7] = "45056"
    lines[0] = " ".join(parts)
elif MODE == "pending" and lines:
    for i, line in enumerate(lines):
        parts = line.split(" ")
        if len(parts) > 8 and parts[5] == "2":
            del parts[8:10]
            parts[5] = "1"
            lines[i] = " ".join(parts)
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
        ("version", "version_mismatch"),
        ("pending", "pending_mismatch"),
        ("ops", "release_order_mismatch"),
        ("state", "state_mismatch"),
        ("free", "free_mismatch"),
        ("missing", "missing_line"),
        ("extra", "extra_line"),
        ("exit", "nonzero_exit"),
        ("garbage", "bad_encoding"),
        ("hang", "timeout"),
    ]
    out = []
    for mode, expected_reason in specs:
        with tempfile.TemporaryDirectory(prefix="c-window mutant ") as td:
            runner = Path(td) / ("mutant_" + mode + ".py")
            runner.write_text(_mutant_script(mode, fixture), encoding="utf-8")
            result = compare(runner, contract, seed=seed, groups=1, steps=2,
                             fault_groups=1, timeout=1.0)
        first = next((c for c in result["cases"] if c.get("status") == "fail"), None)
        reason = None
        if first is not None:
            reason = first.get("reason")
            if reason == "first fault mismatch" or reason == "first random mismatch":
                ff = first.get("actual", {}).get("first_failure") or {}
                reason = ff.get("reason", reason)
        detected = reason == expected_reason
        first_failure = None
        if first is not None:
            first_failure = first.get("first_diff")
            actual = first.get("actual")
            if first_failure is None and isinstance(actual, dict):
                first_failure = actual.get("first_failure")
        if mode in ("version", "pending", "ops", "state", "free", "missing"):
            detected = bool(detected and first_failure and first_failure["prefix"]
                            and first_failure["prefix"][0].startswith("INIT ")
                            and len(first_failure["prefix"]) == first_failure["step"] + 1)
        out.append({"id": "mutation/" + mode, "expected_reason": expected_reason,
                    "actual_reason": reason, "detected": detected,
                    "first_failure": first_failure,
                    "status": "pass" if detected else "fail",
                    "reason": "fault detected" if detected else "fault not detected"})
    return out


def _expected_model(contract_path):
    contract = load_contract(contract_path)
    expected = (Path(contract_path).parent / "expected.txt").read_text(
        encoding="utf-8").splitlines()
    model = []
    for case in contract["cases"]:
        h = WindowHarness(case["lines"][0])
        model.append(h.initial_output())
        for line in case["lines"][1:]:
            model.append(h.step(line))
    return expected == model, len(expected)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", default="fixtures/c-window-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--json", type=Path,
                        default=Path("c-window-diff-results.json"))
    args = parser.parse_args(argv)
    try:
        expected_ok, expected_lines = _expected_model(args.contract)
        fixture = SCRIPTS / "fixture_runner.py"
        result = compare(fixture, args.contract, seed=args.seed,
                         groups=args.groups, steps=args.steps,
                         fault_groups=20, timeout=30.0)
        mutations = mutation_cases(args.contract, fixture, args.seed)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2
    cases = list(result["cases"])
    cases.append(_case("reference/expected", "reference",
                       {"lines": expected_lines, "match": True},
                       {"lines": expected_lines, "match": expected_ok},
                       "Python reference vs expected.txt"))
    checks = self_tests()
    cases += checks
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
        "self_tests": len(checks),
        "self_failed": sum(1 for c in cases if c["kind"] == "selftest" and c["status"] == "fail"),
        "mutations": len(mutations),
        "mutations_detected": len(mutations) - mut_failed,
        "runner_kind": result.get("runner_kind"), "real_c": result.get("real_c"),
        "pass_cases": counts.get("pass", 0), "fail_cases": counts.get("fail", 0),
        "blocked_cases": counts.get("blocked", 0), "not_run_cases": counts.get("not_run", 0),
        "status": "pass" if failed == 0 and mut_failed == 0 else "fail",
    }
    digests = list(result["input_digests"])
    for p in (SCRIPTS / "compare_window.py", SCRIPTS / "window_ref.py",
              SCRIPTS / "window_protocol.py", SCRIPTS / "window_cases.py",
              Path(__file__)):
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
            "The fixture and reference both use the integrated Python OwnedLease.",
            "Real C pw_trace was not compiled or executed by this test entry.",
            "C adapter internal call counts are covered by native C assertions.",
        ],
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{summary['self_tests']} self-tests; fixed_failed={summary['fixed_failed']} "
          f"random_failed={summary['random_failed']} fault_failed={summary['fault_failed']} "
          f"mutations={summary['mutations_detected']}/{summary['mutations']}; "
          f"status={summary['status']}")
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
