#!/usr/bin/env python3
"""Differential checker for the c-window protocol."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from window_protocol import (ReferenceChecker, compare_fields, load_contract,
                             parse_output, run_runner)
from window_ref import (WindowHarness, parse_command, PAGE)
from window_cases import generate_fault_cases, generate_random_cases


def _file_digest(path):
    return {"path": Path(path).as_posix(),
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}


def _reference(lines):
    harness = WindowHarness(lines[0])
    checker = ReferenceChecker(harness)
    expected = [harness.initial_output()]
    initial = parse_output(expected[0])
    problem = checker.check({"op": "INIT"}, initial)
    problems = []
    if problem:
        problems.append({"step": 0, "problem": problem})
    for index, line in enumerate(lines[1:], 1):
        expected.append(harness.step(line))
        fields = parse_output(expected[-1])
        problem = checker.check(parse_command(line), fields)
        if problem:
            problems.append({"step": index, "problem": problem})
    return expected, problems


def _runner_kind(path):
    p = Path(path)
    if p.suffix == ".py":
        return "python_fixture" if p.stem == "fixture_runner" else "python"
    return "external"


def _first_diff(seed, group, step, lines, expected, actual, reason):
    return {"seed": seed, "group": group, "step": step,
            "expected": expected, "actual": actual, "reason": reason,
            "prefix": list(lines[:step + 1])}


def _locate(seed, groups, offset, actual, reason):
    """Map an absolute zero-based command index to a standalone group prefix."""
    for group in groups:
        if offset < len(group["lines"]):
            return _first_diff(seed, group["id"], offset, group["lines"],
                               group["expected"][offset], actual, reason)
        offset -= len(group["lines"])
    return None


def compare(runner, contract_path, seed=20261225, groups=1000, steps=50,
            fault_groups=20, timeout=30.0, max_output=16 * 1024 * 1024):
    if min(groups, steps, fault_groups) <= 0:
        raise ValueError("positive group and step counts required")
    contract_path = Path(contract_path)
    contract = load_contract(contract_path)
    header = ROOT / "tools/c_window/pixel_window.h"
    expected_path = contract_path.parent / "expected.txt"
    if not header.is_file() or not expected_path.is_file():
        raise ValueError("missing header or expected.txt")
    from window_protocol import HEADER_SHA, EXPECTED_SHA
    if hashlib.sha256(header.read_bytes()).hexdigest() != HEADER_SHA:
        raise ValueError("header digest mismatch")
    if hashlib.sha256(expected_path.read_bytes()).hexdigest() != EXPECTED_SHA:
        raise ValueError("expected digest mismatch")

    input_digests = [_file_digest(contract_path), _file_digest(header),
                     _file_digest(expected_path)]
    for rel in ("tools/owned_session.py",
                "tools/owned_lease.py",
                "tools/window_lease.py",
                "tools/uefi_window.py",
                "tools/uefi_session.py",
                "tools/uefi_services.py",
                "tools/c_owned/pixel_owned.h",
                "tools/c_owned/pixel_owned.c"):
        p = ROOT / rel
        if p.is_file():
            input_digests.append({"path": rel,
                                  "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})

    if Path(runner).is_file():
        input_digests.append({"path": Path(runner).name,
                              "sha256": hashlib.sha256(Path(runner).read_bytes()).hexdigest()})
    all_groups = []
    for case in contract["cases"]:
        expected, problems = _reference(case["lines"])
        all_groups.append({"id": "fixed/" + case["id"], "kind": "fixed",
                           "case_id": case["id"], "lines": case["lines"],
                           "expected": expected, "reference_problems": problems})
    random_cases = generate_random_cases(seed, groups, steps)
    for index, lines in enumerate(random_cases):
        expected, problems = _reference(lines)
        all_groups.append({"id": f"random/{index}", "kind": "random",
                           "case_id": str(index), "lines": lines,
                           "expected": expected, "reference_problems": problems})
    fault_cases = generate_fault_cases(fault_groups)
    for item in fault_cases:
        for index, lines in enumerate(item["groups"]):
            expected, problems = _reference(lines)
            all_groups.append({"id": f"fault/{item['fault_class']}/{index}",
                               "kind": "fault", "fault_class": item["fault_class"],
                               "case_id": str(index), "lines": lines,
                               "expected": expected, "reference_problems": problems})

    all_lines = []
    for group in all_groups:
        all_lines.extend(group["lines"])
    text = "\n".join(all_lines) + "\n"
    run = run_runner(runner, text, timeout=timeout, max_output=max_output)
    result = {
        "command": "python -B " + " ".join(shlex.quote(x) for x in sys.argv),
        "input_digests": input_digests,
        "environment": {"python": sys.version.split()[0], "platform": sys.platform},
        "seed": seed, "runner_kind": _runner_kind(runner),
        "real_c": False if str(runner).endswith(".py") else None,
        "runner": str(runner), "cases": [], "summary": {}, "mutations": [],
    }

    def batch_failure(reason, expected, actual, offset=None):
        case = {"id": "runner", "kind": "runner", "expected": expected,
                "actual": actual, "reason": reason,
                "status": "blocked" if reason == "runner_missing" else "fail"}
        if offset is not None and 0 <= offset < len(all_lines):
            case["first_diff"] = _locate(seed, all_groups, offset, actual, reason)
        else:
            # Exit, timeout or extra output can affect the entire batch.
            # Avoid inventing a failing command when no line can be identified.
            case["batch"] = {"seed": seed, "groups": groups, "steps": steps,
                             "fault_groups": fault_groups, "commands": len(all_lines)}
        result["cases"].append(case)
        result["summary"] = {"fixed_cases": 0, "fixed_steps": 0, "fixed_failed": 0,
                             "random_groups": 0, "random_steps": 0, "random_failed": 0,
                             "fault_classes": 0, "fault_groups": 0, "fault_steps": 0,
                             "fault_failed": 0, "status": "fail"}
        return result

    if run["error"] is not None or run["returncode"] != 0 or run["timeout"] or run["output_limit"]:
        reason = run["error"] or (f"runner exit {run['returncode']}" if run["returncode"] is not None else "runner error")
        if run["timeout"]:
            reason = "timeout"
        elif run["output_limit"]:
            reason = "output_limit"
        elif run["error"] == "runner missing":
            reason = "runner_missing"
        elif run["error"] is None:
            reason = "nonzero_exit"
        detail = {"returncode": run["returncode"], "timeout": run["timeout"],
                  "output_limit": run["output_limit"], "error": run["error"]}
        offset = None
        if reason == "nonzero_exit":
            marker = re.fullmatch(rb"([1-9][0-9]{0,9}) ([a-z_]+)\r?\n", run["stderr"])
            if marker:
                offset = int(marker[1]) - 1
                detail["category"] = marker[2].decode("ascii")
        return batch_failure(reason, "exit 0", detail, offset)

    try:
        actual_text = run["stdout"].decode("utf-8")
    except UnicodeDecodeError as exc:
        return batch_failure("bad_encoding", "utf-8", "invalid byte sequence",
                             run["stdout"].count(b"\n", 0, exc.start))
    actual_lines = actual_text.replace("\r\n", "\n").split("\n")
    if actual_lines[-1]:
        return batch_failure("truncated_line", "newline", "EOF", len(actual_lines) - 1)
    actual_lines.pop()
    if len(actual_lines) != len(all_lines):
        reason = "missing_line" if len(actual_lines) < len(all_lines) else "extra_line"
        expected_lines = (line for group in all_groups for line in group["expected"])
        offset = next((i for i, (exp, act) in enumerate(zip(expected_lines, actual_lines))
                       if exp != act), min(len(actual_lines), len(all_lines)))
        return batch_failure(reason, len(all_lines), len(actual_lines), offset)

    offset = 0
    fixed_failed = 0
    fixed_cases = []
    random_failed = 0
    random_first = None
    fault_failed = 0
    fault_groups_meta = []
    for group in all_groups:
        lines = group["lines"]
        expected = group["expected"]
        actual = actual_lines[offset:offset + len(lines)]
        offset += len(lines)
        first = None
        reason = None
        if group["reference_problems"]:
            p = group["reference_problems"][0]
            first = _first_diff(seed, group["id"], p["step"], lines,
                                expected[p["step"]] if p["step"] < len(expected) else None,
                                actual[p["step"]] if p["step"] < len(actual) else None,
                                "reference_invariant")
            reason = "reference_invariant"
        else:
            for index, (exp_line, act_line) in enumerate(zip(expected, actual)):
                try:
                    exp = parse_output(exp_line)
                    act = parse_output(act_line)
                except ValueError:
                    first = _first_diff(seed, group["id"], index, lines,
                                        exp_line, act_line, "parse_error")
                    reason = "parse_error"
                    break
                diff = compare_fields(exp, act)
                if diff:
                    first = _first_diff(seed, group["id"], index, lines,
                                        exp_line, act_line, diff)
                    reason = diff
                    break
        if group["kind"] == "fixed":
            case = {"id": group["id"], "kind": "fixed", "expected": expected,
                    "actual": actual, "status": "pass" if reason is None else "fail",
                    "reason": "match" if reason is None else reason}
            if first is not None:
                case["first_diff"] = first
                fixed_failed += 1
            fixed_cases.append(case)
        elif group["kind"] == "random":
            if reason is not None:
                random_failed += 1
                if random_first is None:
                    random_first = first
        else:
            fault_groups_meta.append((group, actual, reason, first))
            if reason is not None:
                fault_failed += 1

    random_actual = {"groups": groups, "steps": steps, "mismatches": random_failed,
                     "first_failure": random_first}
    result["cases"].append({"id": f"random/{seed}/{groups}x{steps}", "kind": "random",
                            "expected": {"groups": groups, "steps": steps, "mismatches": 0},
                            "actual": random_actual,
                            "status": "pass" if random_failed == 0 else "fail",
                            "reason": "independent lifecycle ledger" if random_failed == 0 else "first random mismatch"})
    fault_by_class = {}
    for item in fault_cases:
        fault_by_class[item["fault_class"]] = {"expected": fault_groups,
                                               "actual": 0, "mismatches": 0,
                                               "first_failure": None}
    for group, actual, reason, first in fault_groups_meta:
        entry = fault_by_class[group["fault_class"]]
        entry["actual"] += 1
        if reason is not None:
            entry["mismatches"] += 1
            if entry["first_failure"] is None:
                entry["first_failure"] = first
    for name, entry in fault_by_class.items():
        result["cases"].append({"id": "fault/" + name, "kind": "fault",
                                "expected": {"fault": name, "groups": entry["expected"]},
                                "actual": {"groups": entry["actual"],
                                           "mismatches": entry["mismatches"],
                                           "first_failure": entry["first_failure"]},
                                "status": "pass" if entry["mismatches"] == 0 else "fail",
                                "reason": "fault path checked" if entry["mismatches"] == 0 else "first fault mismatch"})
    result["cases"] = fixed_cases + result["cases"]
    fault_steps = sum(len(g["lines"]) - 1 for g in all_groups if g["kind"] == "fault")
    result["summary"] = {
        "fixed_cases": len(fixed_cases), "fixed_steps": 234, "fixed_failed": fixed_failed,
        "random_groups": groups, "random_steps": groups * steps,
        "random_steps_per_group": steps,
        "random_failed": random_failed, "fault_classes": len(fault_by_class),
        "fault_groups": sum(x["expected"] for x in fault_by_class.values()),
        "fault_steps": fault_steps, "fault_failed": fault_failed,
        "status": "pass" if fixed_failed == 0 and random_failed == 0 and fault_failed == 0 else "fail",
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", required=True)
    parser.add_argument("--contract", default="fixtures/c-window-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--fault-groups", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-output", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        result = compare(args.runner, args.contract, seed=args.seed, groups=args.groups,
                         steps=args.steps, fault_groups=args.fault_groups,
                         timeout=args.timeout, max_output=args.max_output)
    except (OSError, ValueError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    summary = result["summary"]
    print(f"fixed={summary.get('fixed_cases', 0)} random={summary.get('random_groups', 0)}x"
          f"{summary.get('random_steps_per_group', 0)} "
          f"status={summary.get('status', 'fail')}")
    return 0 if summary.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
