#!/usr/bin/env python3
"""Self-tests, eight fault injections and comparison entry for compare_owned."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from compare_owned import compare, load_contract  # noqa: E402
from protocol_ref import (InvariantChecker, ProtocolError, Reference,
                          format_fields, parse_command, parse_output)  # noqa: E402

CONTRACT_SHA = "7aad4155171cfa4810df26a48178f156da83adc74ad67205b3f3225c73fd0519"
HEADER_SHA = "0ec5c34fa8bcda997ebbf164a83ceee489e305ec9d95a999147ddffef1a66029"
EXPECTED_SHA = "442cefa1183ea20b7a2229728f421555cbf774e5fd8a60cd617f57e84d131903"


def _case(cid, kind, expected, actual, reason=None, first=None):
    status = "pass" if expected == actual else "fail"
    out = {"id": cid, "kind": kind, "expected": expected, "actual": actual,
           "status": status, "reason": reason or ("match" if status == "pass" else "mismatch")}
    if first is not None:
        out["first_diff"] = first
    return out


def _parse_or_error(kind, line):
    try:
        if kind == "cmd":
            return parse_command(line)
        return parse_output(line)
    except ProtocolError:
        return "ProtocolError"


def self_tests():
    cases = []
    def add(cid, expected, actual, reason=None):
        cases.append(_case("selftest/" + cid, "selftest", expected, actual, reason))

    add("parse_ok", {"status": "ok", "key": 1, "base": None, "free": [(0, 8192)]},
        _parse_or_error("out", "ok 1 - 1 0 8192"))
    add("parse_blocked", {"status": "blocked", "key": 0, "base": None, "free": []},
        _parse_or_error("out", "blocked 0 - 0"))
    add("bad_status", "ProtocolError", _parse_or_error("out", "nope 1 - 0"))
    add("bad_count", "ProtocolError", _parse_or_error("out", "ok 1 - 2 0 8192"))
    add("unali_free", "ProtocolError", _parse_or_error("out", "ok 1 - 1 1 4096"))
    add("invert_free", "ProtocolError", _parse_or_error("out", "ok 1 - 1 8192 8192"))
    add("roundtrip", "ok 2 4096 1 0 4096",
        format_fields(parse_output("ok 2 4096 1 0 4096")))
    add("bad_base", "ProtocolError", _parse_or_error("out", "ok 1 x 0"))

    add("cmd_init", {"op": "INIT", "n": 1, "banks": [(0, 8192)]},
        _parse_or_error("cmd", "INIT 1 0 8192"))
    add("cmd_read", {"op": "READ"}, _parse_or_error("cmd", "READ"))
    add("cmd_at", {"op": "AT", "alias": 1, "base": 0, "pages": 1, "key": 1},
        _parse_or_error("cmd", "AT 1 0 1 1"))
    add("cmd_max", {"op": "MAX", "alias": 1, "limit": 8191, "pages": 1, "key": 1,
                    "count": 1, "exclude": [(0, 4096)]},
        _parse_or_error("cmd", "MAX 1 8191 1 1 1 0 4096"))
    add("cmd_rel", {"op": "REL", "alias": 65, "base": 0, "pages": 1, "key": 2},
        _parse_or_error("cmd", "REL 65 0 1 2"))
    add("cmd_leading_zero", "ProtocolError", _parse_or_error("cmd", "AT 1 00 1 1"))
    add("cmd_alias_range", "ProtocolError", _parse_or_error("cmd", "AT 65 0 1 1"))
    add("cmd_max_count", "ProtocolError", _parse_or_error("cmd", "MAX 1 1 1 1 2 0 1"))

    def run_ref(lines):
        r = Reference(lines[0])
        return [r.feed(lines[0])] + [r.feed(x) for x in lines[1:]]

    add("ref_whole", ["ok 1 - 1 0 8192", "ok 2 0 1 4096 8192",
                      "ok 3 0 1 0 8192"],
        run_ref(["INIT 1 0 8192", "AT 1 0 1 1", "REL 1 0 1 2"]))
    add("ref_stale", ["ok 1 - 1 0 8192", "ok 2 0 1 4096 8192",
                      "stale_key 2 - 1 4096 8192"],
        run_ref(["INIT 1 0 8192", "AT 1 0 1 1", "REL 1 0 1 1"]))
    add("ref_blocked", ["blocked 0 - 0", "blocked 0 - 0"],
        run_ref(["INIT 0", "AT 1 0 1 1"]))
    add("ref_zero", ["ok 1 - 1 0 8192", "ok 2 0 1 4096 8192",
                     "ok 2 - 1 4096 8192", "ok 3 0 1 0 8192"],
        run_ref(["INIT 1 0 8192", "AT 1 0 1 1", "READ", "REL 1 0 1 2"]))
    add("ref_max", ["ok 1 - 1 0 8192", "ok 2 4096 1 0 4096"],
        run_ref(["INIT 1 0 8192", "MAX 1 8191 1 1 0"]))
    add("ref_alias65", ["ok 1 - 1 0 8192", "ok 2 0 1 4096 8192",
                        "not_owner 2 - 1 4096 8192"],
        run_ref(["INIT 1 0 8192", "AT 1 0 1 1", "REL 65 0 1 2"]))
    add("ref_alias66", ["ok 1 - 1 0 8192", "ok 2 0 1 4096 8192",
                        "not_owner 2 - 1 4096 8192"],
        run_ref(["INIT 1 0 8192", "AT 1 0 1 1", "REL 66 0 1 2"]))

    def duplicate_alias():
        r = Reference("INIT 1 0 8192")
        r.feed("AT 1 0 1 1")
        try:
            r.feed("AT 1 4096 1 2")
        except ProtocolError:
            return "ProtocolError"
        return "accepted"

    add("ref_duplicate_alias", "ProtocolError", duplicate_alias())

    # Independent invariant checks.
    def inv(cmd, out, checker=None):
        c = checker if checker is not None else InvariantChecker()
        return c.feed(parse_command(cmd), out)

    chk = InvariantChecker()
    add("inv_valid", None, inv("INIT 1 0 8192", {"status": "ok", "key": 1,
        "base": None, "free": [(0, 8192)]}, chk))
    add("inv_overlap", "free ranges unsorted or overlapping",
        inv("INIT 1 0 8192", {"status": "ok", "key": 1, "base": None,
            "free": [(0, 8192), (4096, 8192)]}))
    add("inv_unaligned", "unaligned free range",
        inv("INIT 1 0 8192", {"status": "ok", "key": 1, "base": None,
            "free": [(1, 4097)]}))
    add("inv_failure_changed", "failure changed free map",
        (lambda: (lambda c: (c.feed(parse_command("INIT 1 0 8192"),
            {"status": "ok", "key": 1, "base": None, "free": [(0, 8192)]}),
            c.feed(parse_command("AT 1 0 1 1"),
                   {"status": "invalid_request", "key": 1, "base": None,
                    "free": [(4096, 8192)]}))[1])(InvariantChecker()))())
    add("inv_key_skip", "ok key did not increase by one",
        (lambda: (lambda c: (c.feed(parse_command("INIT 1 0 8192"),
            {"status": "ok", "key": 1, "base": None, "free": [(0, 8192)]}),
            c.feed(parse_command("AT 1 0 1 1"),
                   {"status": "ok", "key": 3, "base": 0,
                    "free": [(4096, 8192)]}))[1])(InvariantChecker()))())
    add("inv_read_changed", "READ changed key or map",
        (lambda: (lambda c: (c.feed(parse_command("INIT 1 0 8192"),
            {"status": "ok", "key": 1, "base": None, "free": [(0, 8192)]}),
            c.feed(parse_command("READ"),
                   {"status": "ok", "key": 1, "base": None,
                    "free": [(4096, 8192)]}))[1])(InvariantChecker()))())
    add("inv_conservation", "page conservation mismatch",
        (lambda: (lambda c: (c.feed(parse_command("INIT 1 0 8192"),
            {"status": "ok", "key": 1, "base": None, "free": [(0, 8192)]}),
            c.feed(parse_command("AT 1 0 1 1"),
                   {"status": "ok", "key": 2, "base": 0,
                    "free": [(0, 8192)]}))[1])(InvariantChecker()))())

    def slot_cap():
        c = InvariantChecker()
        c.feed(parse_command("INIT 1 0 262144"), {"status": "ok", "key": 1,
              "base": None, "free": [(0, 64 * 4096)]})
        for i in range(1, 34):
            cmd = parse_command(f"AT {i} {(i - 1)*4096} 1 {i}")
            fields = {"status": "ok", "key": i + 1, "base": (i - 1) * 4096,
                      "free": [(i * 4096, 64 * 4096)]}
            problem = c.feed(cmd, fields)
            if problem:
                return problem
        return None

    add("inv_partition", "invalid bank partition",
        inv("AT 1 0 1 1", {"status": "ok", "key": 2, "base": 0, "free": [(0, 4096)]}, chk))
    add("inv_slot_cap", "live slot count exceeds 32", slot_cap())
    return cases


def _expected_file_matches(contract_path):
    contract_path = Path(contract_path)
    expected = (contract_path.parent / "expected.txt").read_text(encoding="utf-8").splitlines()
    contract = load_contract(contract_path)
    actual = []
    for case in contract["cases"]:
        ref = Reference(case["lines"][0])
        actual.append(ref.feed(case["lines"][0]))
        for line in case["lines"][1:]:
            actual.append(ref.feed(line))
    return expected, actual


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
lines = p.stdout.decode("utf-8", "replace").splitlines()
if MODE == "missing":
    lines = lines[:-1]
elif MODE == "extra":
    lines.append("ok 0 - 0")
elif MODE == "status" and lines:
    parts = lines[0].split(" ")
    parts[0] = "blocked"
    lines[0] = " ".join(parts)
elif MODE == "version" and lines:
    parts = lines[0].split(" ")
    parts[1] = str(int(parts[1]) + 1)
    lines[0] = " ".join(parts)
elif MODE == "base":
    for i, line in enumerate(lines):
        parts = line.split(" ")
        if len(parts) >= 4 and parts[2] != "-":
            parts[2] = "0"
            lines[i] = " ".join(parts)
            break
elif MODE == "graph" and lines:
    parts = lines[0].split(" ")
    count = int(parts[3])
    if count > 0:
        parts = parts[:-2]
        parts[3] = str(count - 1)
        lines[0] = " ".join(parts)
for line in lines:
    sys.stdout.write(line)
    sys.stdout.write(chr(10))
if MODE == "exit":
    raise SystemExit(3)
raise SystemExit(p.returncode)
'''


def mutation_cases(contract, fixture, seed):
    modes = [
        ("status", "first output status changed"),
        ("version", "first output version changed"),
        ("base", "first successful base changed"),
        ("graph", "one free interval omitted"),
        ("missing", "one output line omitted"),
        ("extra", "one extra output line"),
        ("exit", "nonzero runner exit"),
        ("hang", "runner timeout"),
    ]
    out = []
    for mode, description in modes:
        with tempfile.TemporaryDirectory(prefix="c-owned mutant ") as td:
            runner = Path(td) / ("mutant_" + mode + ".py")
            runner.write_text(_mutant_script(mode, fixture), encoding="utf-8")
            result = compare(runner, contract, seed=seed, groups=1, steps=2, timeout=1.0)
        detected = result["summary"].get("status") == "fail"
        first = next((c for c in result["cases"] if c.get("status") == "fail"), None)
        target = {"hang": "timeout", "exit": "runner exit 3", "missing": "line count mismatch",
                  "extra": "line count mismatch"}.get(mode, "output mismatch")
        detected = bool(detected and first and first.get("reason") == target)
        if mode in ("missing", "extra"):
            detected = detected and bool(result.get("first_difference", {}).get("prefix"))
        elif target == "output mismatch":
            detected = detected and bool(first.get("first_diff", {}).get("prefix"))
        out.append({"id": "mutation/" + mode, "description": description,
                    "expected": "comparison fails",
                    "actual": {"summary_status": result["summary"].get("status"),
                               "cases": len(result["cases"]),
                               "first_failure": ({"id": first.get("id"),
                                                  "reason": first.get("reason"),
                                                  "first_diff": first.get("first_diff")}
                                                 if first else None)},
                    "detected": detected, "status": "pass" if detected else "fail",
                    "reason": "fault detected" if detected else "fault not detected"})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", default="fixtures/c-owned-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--json", type=Path,
                        default=Path("c-owned-diff-results.json"))
    args = parser.parse_args(argv)
    contract_path = Path(args.contract)
    try:
        expected, model = _expected_file_matches(contract_path)
        fixture = SCRIPTS / "fixture_runner.py"
        result = compare(fixture, contract_path, seed=args.seed,
                         groups=args.groups, steps=args.steps, timeout=30.0)
        mutations = mutation_cases(contract_path, fixture, args.seed)
    except (OSError, ValueError, ProtocolError, subprocess.SubprocessError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2

    cases = list(result["cases"])
    cases.append(_case("reference/expected", "reference",
                       {"lines": len(expected), "match": True},
                       {"lines": len(model), "match": expected == model},
                       "reference model vs expected.txt"))
    cases += self_tests()
    cases.append(_case("c_only/full", "c_only", "C core returns PX_FULL at 32 live slots",
                       None, "not run: Python OwnedSession has no fixed 32-slot capacity"))
    cases[-1]["status"] = "not_run"
    cases.append(_case("c_only/exhausted", "c_only",
                       "C core returns PX_EXHAUSTED when key reaches UINT64_MAX",
                       None, "not run: Python OwnedSession does not model a fixed exhaustion boundary"))
    cases[-1]["status"] = "not_run"

    failed = sum(1 for c in cases if c["status"] == "fail")
    mut_failed = sum(1 for m in mutations if m["status"] != "pass")
    summary = {
        "fixed_cases": result["summary"].get("fixed_cases", 0),
        "fixed_steps": result["summary"].get("fixed_steps", 0),
        "fixed_failed": result["summary"].get("fixed_failed", 0),
        "random_groups": result["summary"].get("random_groups", 0),
        "random_steps": result["summary"].get("random_steps", 0),
        "random_failed": result["summary"].get("random_failed", 0),
        "self_tests": sum(c["kind"] == "selftest" for c in cases), "self_failed": sum(1 for c in cases if c["kind"] == "selftest" and c["status"] == "fail"),
        "c_only_not_run": 2, "mutations": len(mutations),
        "mutations_detected": len(mutations) - mut_failed,
        "runner_kind": result.get("runner_kind"), "real_c": result.get("real_c"),
        "status": "pass" if failed == 0 and mut_failed == 0 else "fail",
    }
    digests = list(result["input_digests"])
    for p in (SCRIPTS / "compare_owned.py", SCRIPTS / "protocol_ref.py",
              SCRIPTS / "fixture_runner.py", Path(__file__)):
        digests.append({"path": p.resolve().relative_to(ROOT).as_posix(),
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})
    out = {
        "command": "python -B " + " ".join(shlex.quote(x) for x in sys.argv),
        "input_digests": digests,
        "environment": {"python": platform.python_version(), "platform": sys.platform},
        "seed": args.seed, "runner_kind": result.get("runner_kind"),
        "real_c": result.get("real_c"), "cases": cases, "summary": summary,
        "mutations": mutations,
        "notes": [
            "The fixture is a Python test double; real C was not compiled or executed here.",
            "C-only full/exhausted boundaries are reported as not_run rather than assumed.",
            "Faults are injected only through temporary runner copies.",
        ],
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{summary['self_tests']} self-tests; "
          f"fixed_failed={summary['fixed_failed']} random_failed={summary['random_failed']} "
          f"mutations={summary['mutations_detected']}/{summary['mutations']}; "
          f"status={summary['status']}")
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
