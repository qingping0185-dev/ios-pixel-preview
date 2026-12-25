#!/usr/bin/env python3
"""Python differential checker for the c-cycle protocol."""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
CWIN = ROOT / "tests/c_window"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(CWIN))
from cycle_protocol import CycleChecker, compare_fields, parse_output  # noqa: E402
from cycle_ref import CycleHarness, parse_run  # noqa: E402
from cycle_cases import (generate_callback_cases, generate_fault_cases,
                         generate_random_cases)  # noqa: E402
from window_protocol import run_runner  # noqa: E402

CONTRACT_SHA = "e9a90c95c96aa95b2d936a646d32d78c3937cfc1c25e5473b97c17e29965c6b4"
HEADER_SHA = "7bdc92bfdbf8d5f0db5a65800ac2fbce8db76db95d75f8c0a52ca6e8e71e6efc"
EXPECTED_SHA = "25424b111e69409fcd28fdee0b2b6a9d264b3bf23f6ba9f52741aff69018be55"
FIXED_CASES = 58
FIXED_LINES = 261


def _file_digest(path):
    return {"path": Path(path).as_posix(),
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}


def load_contract(path):
    path = Path(path)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONTRACT_SHA:
        raise ValueError("contract SHA-256 mismatch")
    doc = json.loads(raw.decode("utf-8"))
    cases = doc.get("cases")
    if doc.get("schema") != "ios-pixel.c-cycle.v1" or type(cases) is not list:
        raise ValueError("contract schema")
    ids = set()
    total = 0
    for case in cases:
        if type(case) is not dict or set(case) != {"id", "lines"}:
            raise ValueError("case shape")
        if type(case["id"]) is not str or case["id"] in ids:
            raise ValueError("case id")
        ids.add(case["id"])
        if type(case["lines"]) is not list or not case["lines"] or not all(
                type(x) is str for x in case["lines"]):
            raise ValueError("case lines")
        if not case["lines"][0].startswith("INIT "):
            raise ValueError("first line is not INIT")
        total += len(case["lines"])
    if len(cases) != FIXED_CASES or total != FIXED_LINES:
        raise ValueError("case/line count")
    return doc


def _runner_kind(path):
    p = Path(path)
    if p.suffix == ".py":
        return "python_fixture" if p.stem == "fixture_runner" else "python"
    return "external"


def _reference(lines):
    harness = CycleHarness(lines[0])
    checker = CycleChecker(harness)
    expected = [harness.initial_output()]
    problems = []
    probe = parse_output(expected[0])
    problem = checker.check({"op": "INIT"}, probe)
    if problem:
        problems.append({"step": 0, "problem": problem})
    for index, line in enumerate(lines[1:], 1):
        expected.append(harness.step(line))
        fields = parse_output(expected[-1])
        info = parse_run(line) if line.startswith("RUN ") else None
        op = "RUN" if line.startswith("RUN ") else line.split(" ", 1)[0]
        problem = checker.check({"op": op}, fields, info)
        if problem:
            problems.append({"step": index, "problem": problem})
    return expected, problems


def _first_diff(seed, group, step, lines, expected, actual, reason):
    return {"seed": seed, "group": group, "step": step,
            "expected": expected, "actual": actual, "reason": reason,
            "prefix": list(lines[:step + 1])}


def _runner_failure(result, reason, run, batch_id="batch"):
    result["cases"].append({"id": "runner", "kind": "batch", "expected": "exit 0",
                            "actual": {"returncode": run["returncode"],
                                       "timeout": run["timeout"],
                                       "output_limit": run["output_limit"],
                                       "error": run["error"]},
                            "status": "blocked" if reason == "runner_missing" else "fail",
                            "reason": reason,
                            "first_diff": {"seed": result["seed"], "group": batch_id,
                                           "step": 0, "expected": "exit 0",
                                           "actual": reason, "reason": reason,
                                           "prefix": []}})
    result["summary"] = {"fixed_cases": 0, "fixed_steps": 0, "fixed_failed": 0,
                         "random_groups": 0, "random_steps": 0, "random_failed": 0,
                         "fault_classes": 0, "fault_groups": 0, "fault_steps": 0,
                         "fault_failed": 0, "callback_classes": 0,
                         "callback_groups": 0, "callback_steps": 0,
                         "callback_failed": 0, "status": "fail"}
    return result


def compare(runner, contract_path, seed=20261226, groups=1000, steps=40,
            fault_groups=20, callback_groups=20, timeout=30.0,
            max_output=16 * 1024 * 1024):
    if min(groups, steps, fault_groups, callback_groups) <= 0:
        raise ValueError("positive group and step counts required")
    contract_path = Path(contract_path)
    contract = load_contract(contract_path)
    header = ROOT / "tools/c_cycle/pixel_cycle.h"
    expected_path = contract_path.parent / "expected.txt"
    if not header.is_file() or not expected_path.is_file():
        raise ValueError("missing header or expected.txt")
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
                "tools/loader_caller.py",
                "tools/host_diagnostic.py",
                "tools/diagnostic.c",
                "tools/c_owned/pixel_owned.h",
                "tools/c_owned/pixel_owned.c",
                "tools/c_window/pixel_window.h",
                "tools/c_window/pixel_window.c"):
        p = ROOT / rel
        if p.is_file():
            input_digests.append({"path": rel,
                                  "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})

    if Path(runner).is_file():
        input_digests.append({"path": Path(runner).name,
                              "sha256": hashlib.sha256(Path(runner).read_bytes()).hexdigest()})
    group_meta = []
    for case in contract["cases"]:
        expected, problems = _reference(case["lines"])
        group_meta.append({"kind": "fixed", "id": "fixed/" + case["id"],
                           "case_id": case["id"], "lines": case["lines"],
                           "expected": expected, "problems": problems})
    for index, lines in enumerate(generate_random_cases(seed, groups, steps)):
        expected, problems = _reference(lines)
        group_meta.append({"kind": "random", "id": f"random/{index}",
                           "case_id": str(index), "lines": lines,
                           "expected": expected, "problems": problems})
    fault_cases = generate_fault_cases(fault_groups)
    for item in fault_cases:
        for index, lines in enumerate(item["groups"]):
            expected, problems = _reference(lines)
            group_meta.append({"kind": "fault", "id": f"fault/{item['fault_class']}/{index}",
                               "case_id": str(index), "lines": lines,
                               "fault_class": item["fault_class"],
                               "expected": expected, "problems": problems})
    callback_cases = generate_callback_cases(callback_groups)
    for item in callback_cases:
        for index, lines in enumerate(item["groups"]):
            expected, problems = _reference(lines)
            group_meta.append({"kind": "callback",
                               "id": f"callback/{item['callback']}/{index}",
                               "case_id": str(index), "lines": lines,
                               "callback": item["callback"],
                               "expected": expected, "problems": problems})

    all_lines = [line for group in group_meta for line in group["lines"]]
    run = run_runner(runner, "\n".join(all_lines) + "\n", timeout=timeout,
                     max_output=max_output)
    result = {
        "command": "python -B " + " ".join(shlex.quote(x) for x in sys.argv),
        "input_digests": input_digests,
        "environment": {"python": sys.version.split()[0], "platform": sys.platform},
        "seed": seed, "runner_kind": _runner_kind(runner),
        "real_c": False if str(runner).endswith(".py") else None,
        "runner": str(runner), "cases": [], "summary": {}, "mutations": [],
    }
    if run["error"] is not None or run["returncode"] != 0 or run["timeout"] or run["output_limit"]:
        if run["timeout"]:
            reason = "timeout"
        elif run["output_limit"]:
            reason = "output_limit"
        elif run["error"] == "runner missing":
            reason = "runner_missing"
        elif run["error"] is not None:
            reason = "runner_error"
        else:
            reason = "nonzero_exit"
        return _runner_failure(result, reason, run)
    try:
        actual_text = run["stdout"].decode("utf-8")
    except UnicodeDecodeError:
        return _runner_failure(result, "bad_encoding", run)
    actual_lines = actual_text.replace("\r\n", "\n").split("\n")
    if actual_lines[-1]:
        return _runner_failure(result, "truncated_line", run)
    actual_lines.pop()
    if len(actual_lines) != len(all_lines):
        reason = "missing_line" if len(actual_lines) < len(all_lines) else "extra_line"
        result["cases"].append({"id": "batch", "kind": "batch",
                                "expected": len(all_lines), "actual": len(actual_lines),
                                "status": "fail", "reason": reason,
                                "first_diff": {"seed": seed, "group": "batch",
                                               "step": min(len(actual_lines), len(all_lines)),
                                               "expected": len(all_lines),
                                               "actual": len(actual_lines),
                                               "reason": reason, "prefix": []}})
        expected_lines = (line for g in group_meta for line in g["expected"])
        offset = next((i for i, (exp, act) in enumerate(zip(expected_lines, actual_lines))
                       if exp != act), min(len(actual_lines), len(all_lines)))
        observed = actual_lines[offset] if offset < len(actual_lines) else None
        for g in group_meta:
            if offset < len(g["lines"]):
                result["cases"][-1]["first_diff"] = _first_diff(
                    seed, g["id"], offset, g["lines"], g["expected"][offset],
                    observed, reason)
                break
            offset -= len(g["lines"])
        result["summary"] = {"fixed_cases": 0, "fixed_steps": 0, "fixed_failed": 0,
                             "random_groups": 0, "random_steps": 0, "random_failed": 0,
                             "fault_classes": 0, "fault_groups": 0, "fault_steps": 0,
                             "fault_failed": 0, "callback_classes": 0,
                             "callback_groups": 0, "callback_steps": 0,
                             "callback_failed": 0, "status": "fail"}
        return result

    offset = 0
    grouped = {"fixed": [], "random": [], "fault": [], "callback": []}
    for group in group_meta:
        actual = actual_lines[offset:offset + len(group["lines"])]
        offset += len(group["lines"])
        first = None
        reason = None
        if group["problems"]:
            p = group["problems"][0]
            first = _first_diff(seed, group["id"], p["step"], group["lines"],
                                group["expected"][p["step"]] if p["step"] < len(group["expected"]) else None,
                                actual[p["step"]] if p["step"] < len(actual) else None,
                                "reference_invariant")
            reason = "reference_invariant"
        else:
            for index, (exp_line, act_line) in enumerate(zip(group["expected"], actual)):
                try:
                    exp = parse_output(exp_line)
                    act = parse_output(act_line)
                except ValueError:
                    reason = "parse_error"
                    first = _first_diff(seed, group["id"], index, group["lines"],
                                        exp_line, act_line, reason)
                    break
                diff = compare_fields(exp, act)
                if diff:
                    reason = diff
                    first = _first_diff(seed, group["id"], index, group["lines"],
                                        exp_line, act_line, reason)
                    break
        grouped[group["kind"]].append((group, actual, reason, first))

    fixed_failed = 0
    fixed_cases_out = []
    for group, actual, reason, first in grouped["fixed"]:
        status = "pass" if reason is None else "fail"
        if status == "fail":
            fixed_failed += 1
        item = {"id": group["id"], "kind": "fixed", "expected": group["expected"],
                "actual": actual, "status": status,
                "reason": "match" if reason is None else reason}
        if first:
            item["first_diff"] = first
        fixed_cases_out.append(item)
    result["cases"].extend(fixed_cases_out)

    random_failed = 0
    random_first = None
    for group, actual, reason, first in grouped["random"]:
        if reason is not None:
            random_failed += 1
            if random_first is None:
                random_first = first
    result["cases"].append({"id": f"random/{seed}/{groups}x{steps}", "kind": "random",
                            "expected": {"groups": groups, "steps": steps, "mismatches": 0},
                            "actual": {"groups": groups, "steps": steps,
                                       "mismatches": random_failed,
                                       "first_failure": random_first},
                            "status": "pass" if random_failed == 0 else "fail",
                            "reason": "independent cycle ledger" if random_failed == 0 else "first random mismatch"})

    def _aggregate(kind, label, expected_count, classes):
        entries = {name: {"expected": expected_count, "actual": 0, "mismatches": 0,
                          "first_failure": None} for name in classes}
        for group, actual, reason, first in grouped[kind]:
            entry = entries[group[label]]
            entry["actual"] += 1
            if reason is not None:
                entry["mismatches"] += 1
                if entry["first_failure"] is None:
                    entry["first_failure"] = first
        return entries

    fault_class_names = [x["fault_class"] for x in fault_cases]
    fault_entries = _aggregate("fault", "fault_class", fault_groups, fault_class_names)
    for name, entry in fault_entries.items():
        result["cases"].append({"id": "fault/" + name, "kind": "fault",
                                "expected": {"fault": name, "groups": entry["expected"]},
                                "actual": {"groups": entry["actual"],
                                           "mismatches": entry["mismatches"],
                                           "first_failure": entry["first_failure"]},
                                "status": "pass" if entry["mismatches"] == 0 else "fail",
                                "reason": "fault path checked" if entry["mismatches"] == 0 else "first fault mismatch"})
    callback_names = [x["callback"] for x in callback_cases]
    callback_entries = _aggregate("callback", "callback", callback_groups, callback_names)
    for name, entry in callback_entries.items():
        result["cases"].append({"id": "callback/" + name, "kind": "callback",
                                "expected": {"callback": name, "groups": entry["expected"]},
                                "actual": {"groups": entry["actual"],
                                           "mismatches": entry["mismatches"],
                                           "first_failure": entry["first_failure"]},
                                "status": "pass" if entry["mismatches"] == 0 else "fail",
                                "reason": "callback path checked" if entry["mismatches"] == 0 else "first callback mismatch"})
    fault_failed = sum(x["mismatches"] for x in fault_entries.values())
    callback_failed = sum(x["mismatches"] for x in callback_entries.values())
    result["summary"] = {
        "fixed_cases": len(grouped["fixed"]), "fixed_steps": 261,
        "fixed_failed": fixed_failed, "random_groups": groups,
        "random_steps": groups * steps, "random_steps_per_group": steps,
        "random_failed": random_failed, "fault_classes": len(fault_entries),
        "fault_groups": sum(x["expected"] for x in fault_entries.values()),
        "fault_steps": sum(len(g["lines"]) - 1 for g, *_ in grouped["fault"]),
        "fault_failed": fault_failed, "callback_classes": len(callback_entries),
        "callback_groups": sum(x["expected"] for x in callback_entries.values()),
        "callback_steps": sum(len(g["lines"]) - 1 for g, *_ in grouped["callback"]),
        "callback_failed": callback_failed,
        "status": "pass" if fixed_failed == 0 and random_failed == 0
                  and fault_failed == 0 and callback_failed == 0 else "fail",
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", required=True)
    parser.add_argument("--contract", default="fixtures/c-cycle-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--fault-groups", type=int, default=20)
    parser.add_argument("--callback-groups", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-output", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        result = compare(args.runner, args.contract, seed=args.seed, groups=args.groups,
                         steps=args.steps, fault_groups=args.fault_groups,
                         callback_groups=args.callback_groups,
                         timeout=args.timeout, max_output=args.max_output)
    except (OSError, ValueError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    s = result["summary"]
    print(f"fixed={s.get('fixed_cases', 0)} random={s.get('random_groups', 0)}x"
          f"{s.get('random_steps_per_group', 0)} status={s.get('status', 'fail')}")
    return 0 if s.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
