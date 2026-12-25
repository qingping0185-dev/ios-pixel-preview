#!/usr/bin/env python3
"""Python differential checker for the C-owned protocol."""
from __future__ import annotations

import argparse
import math
import hashlib
import json
import platform
import random
import shlex
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from protocol_ref import (InvariantChecker, ProtocolError, Reference, PAGE,
                          U64_MAX, format_fields, parse_command, parse_output,
                          validate_free)

CONTRACT_SHA = "7aad4155171cfa4810df26a48178f156da83adc74ad67205b3f3225c73fd0519"
HEADER_SHA = "0ec5c34fa8bcda997ebbf164a83ceee489e305ec9d95a999147ddffef1a66029"
EXPECTED_SHA = "442cefa1183ea20b7a2229728f421555cbf774e5fd8a60cd617f57e84d131903"
FIXED_LINES = 139


def load_contract(path):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONTRACT_SHA:
        raise ValueError("contract SHA-256 mismatch")
    doc = json.loads(raw.decode("utf-8"))
    cases = doc.get("cases")
    if doc.get("schema") != "ios-pixel.c-owned.v1" or type(cases) is not list:
        raise ValueError("contract schema")
    ids = set()
    steps = 0
    for case in cases:
        if type(case) is not dict or set(case) != {"id", "lines"}:
            raise ValueError("case shape")
        if type(case["id"]) is not str or case["id"] in ids:
            raise ValueError("case id")
        ids.add(case["id"])
        if type(case["lines"]) is not list or not case["lines"] or not all(
                type(x) is str for x in case["lines"]):
            raise ValueError("case lines")
        steps += len(case["lines"])
    if len(cases) != 36 or steps != FIXED_LINES:
        raise ValueError("case/step count")
    return doc


def run_runner(runner, text, timeout=30.0, max_output=16 * 1024 * 1024):
    path = Path(runner).resolve()
    if not path.is_file():
        return {"returncode": None, "stdout": b"", "stderr": b"", "timeout": False,
                "output_limit": False, "error": "runner missing"}
    cmd = [sys.executable, "-B", str(path)] if path.suffix == ".py" else [str(path)]
    try:
        fin = tempfile.TemporaryFile()
        fout = tempfile.TemporaryFile()
        ferr = tempfile.TemporaryFile()
        fin.write(text.encode("utf-8"))
        fin.seek(0)
        proc = subprocess.Popen(cmd, stdin=fin, stdout=fout, stderr=ferr)
    except OSError as exc:
        return {"returncode": None, "stdout": b"", "stderr": b"", "timeout": False,
                "output_limit": False, "error": "spawn: " + type(exc).__name__}
    deadline = time.monotonic() + timeout
    timed_out = False
    limit_hit = False
    while proc.poll() is None:
        if time.monotonic() > deadline:
            proc.kill()
            timed_out = True
            break
        if (os.fstat(fout.fileno()).st_size > max_output
                or os.fstat(ferr.fileno()).st_size > max_output):
            proc.kill()
            limit_hit = True
            break
        time.sleep(0.01)
    proc.wait()
    fout.seek(0)
    ferr.seek(0)
    out = fout.read(max_output + 1)
    err = ferr.read(max_output + 1)
    limit_hit = limit_hit or max(len(out), len(err)) > max_output
    fin.close()
    fout.close()
    ferr.close()
    return {"returncode": proc.returncode, "stdout": out, "stderr": err,
            "timeout": timed_out, "output_limit": limit_hit,
            "error": "timeout" if timed_out else ("output limit" if limit_hit else None)}


def _expected_for(lines):
    ref = Reference(lines[0])
    out = [ref.feed(lines[0])]
    for line in lines[1:]:
        out.append(ref.feed(line))
    return out


def _random_banks(rng):
    if rng.random() < 0.03:
        return []
    if rng.random() < 0.08:
        pages = rng.randint(1, 8)
        top = (U64_MAX // PAGE) * PAGE
        lo = top - pages * PAGE
        return [(lo, top)]
    count = rng.randint(1, 8)
    start_page = rng.randint(0, 120)
    banks = []
    current = start_page
    for _ in range(count):
        current += rng.randint(0, 4)
        pages = rng.randint(1, 12)
        lo = current * PAGE
        hi = lo + pages * PAGE
        if hi > U64_MAX:
            break
        banks.append((lo, hi))
        current += pages
    return banks or [(0, PAGE)]


def _choose_key(rng, current):
    if current <= 0:
        return rng.choice([0, 1])
    roll = rng.random()
    if roll < 0.72:
        return current
    if roll < 0.86:
        return current + 1 if current < U64_MAX else current
    if roll < 0.94:
        return max(0, current - 1)
    return 0


def _new_alias(used):
    for value in range(1, 65):
        if value not in used:
            return value
    return None


def generate_random_case(rng, steps):
    banks = _random_banks(rng)
    init = "INIT " + str(len(banks)) + (" " + " ".join(
        f"{lo} {hi}" for lo, hi in banks) if banks else "")
    ref = Reference(init)
    lines = [init]
    live = {}
    alias_range = {}
    used = set()
    for _ in range(steps):
        if len(live) >= 32:
            action = rng.choice(["REL", "READ"])
        else:
            action = rng.choices(["AT", "MAX", "REL", "READ"],
                                 weights=[35, 25, 25, 15], k=1)[0]
        _, current, free = ref._view()
        alias = None
        if action in ("AT", "MAX"):
            alias = _new_alias(used)
            if alias is None:
                action = "REL"
        if action in ("AT", "MAX"):
            pages = rng.randint(1, 6)
            if rng.random() < 0.03:
                pages = 0
            elif rng.random() < 0.02:
                pages = 1 << 52
            if action == "AT":
                base = 0
                if free and rng.random() < 0.65:
                    lo, hi = rng.choice(free)
                    max_pages = (hi - lo) // PAGE
                    use_pages = min(pages, max(1, max_pages))
                    start = lo // PAGE
                    base = (start + rng.randrange(0, max_pages - use_pages + 1)) * PAGE
                    pages = use_pages
                else:
                    base = rng.randrange(0, 2048) * PAGE
                    if rng.random() < 0.12:
                        base += 1
                key = _choose_key(rng, current)
                line = f"AT {alias} {base} {pages} {key}"
                used.add(alias)
            else:
                limit = rng.choice([U64_MAX, rng.randrange(0, 1 << 20) * PAGE + rng.randrange(0, PAGE)])
                if free and rng.random() < 0.65:
                    lo, hi = rng.choice(free)
                    limit = hi - 1
                cut_count = rng.randint(0, 8)
                cuts = []
                for _ in range(cut_count):
                    if free and rng.random() < 0.7:
                        left, right = rng.choice(free)
                        lo = rng.randrange(left, right)
                        hi = rng.randint(lo + 1, right)
                    else:
                        lo = rng.randint(0, U64_MAX - 1)
                        hi = rng.randint(lo + 1, U64_MAX)
                    cuts.append((lo, hi))
                suffix = " ".join(f"{lo} {hi}" for lo, hi in cuts)
                line = f"MAX {alias} {limit} {pages} {_choose_key(rng, current)} {cut_count}"
                if suffix:
                    line += " " + suffix
                used.add(alias)
            out = ref.feed(line)
            lines.append(line)
            status = out.split(" ", 1)[0]
            if status == "ok":
                live[alias] = pages
                # The actual base may be selected by MAX.
                parsed = parse_output(out)
                alias_range[alias] = (parsed["base"], pages)
        elif action == "REL":
            if live and rng.random() < 0.55:
                alias = rng.choice(list(live))
            elif alias_range and rng.random() < 0.7:
                dead = [a for a in alias_range if a not in live]
                alias = rng.choice(dead or list(alias_range))
            else:
                alias = rng.choice([0, 65, 66])
            if alias in alias_range:
                base, pages = alias_range[alias]
            else:
                base = rng.randrange(0, 2048) * PAGE
                if rng.random() < 0.12:
                    base += 1
                pages = rng.randint(1, 4)
            line = f"REL {alias} {base} {pages} {_choose_key(rng, current)}"
            out = ref.feed(line)
            lines.append(line)
            if out.startswith("ok ") and alias in live:
                live.pop(alias, None)
        else:
            line = "READ"
            ref.feed(line)
            lines.append(line)
    return lines



def generate_random_lines(seed, groups, steps):
    rng = random.Random(seed)
    return [generate_random_case(rng, steps) for _ in range(groups)]


def _runner_kind(path):
    p = Path(path)
    if p.suffix == ".py":
        return "python_fixture" if p.stem == "fixture_runner" else "python"
    return "external"


def _file_digest(path):
    return {"path": Path(path).as_posix(),
            "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}


def _case_record(cid, kind, expected, actual, status, reason, first=None):
    out = {"id": cid, "kind": kind, "expected": expected, "actual": actual,
           "status": status, "reason": reason}
    if first is not None:
        out["first_diff"] = first
    return out


def compare(runner, contract_path, seed=20261225, groups=1000, steps=50,
            timeout=30.0, max_output=16 * 1024 * 1024):
    if (not math.isfinite(timeout) or timeout <= 0 or type(max_output) is not int
            or max_output <= 0 or type(groups) is not int or groups < 0
            or type(steps) is not int or steps <= 0):
        raise ValueError("invalid comparison parameters")
    contract_path = Path(contract_path)
    contract = load_contract(contract_path)
    header = ROOT / "tools/c_owned/pixel_owned.h"
    expected_path = contract_path.parent / "expected.txt"
    if not header.is_file() or not expected_path.is_file():
        raise ValueError("header/expected.txt missing beside contract")
    input_digests = [_file_digest(contract_path), _file_digest(header),
                     _file_digest(expected_path)]
    if hashlib.sha256(header.read_bytes()).hexdigest() != HEADER_SHA:
        raise ValueError("header digest mismatch")
    if hashlib.sha256(expected_path.read_bytes()).hexdigest() != EXPECTED_SHA:
        raise ValueError("expected digest mismatch")
    for rel in ("tools/owned_session.py",
                "tools/uefi_session.py",
                "tools/uefi_services.py"):
        p = ROOT / rel
        if p.is_file():
            input_digests.append({"path": rel,
                                  "sha256": hashlib.sha256(p.read_bytes()).hexdigest()})

    if Path(runner).is_file():
        input_digests.append(_file_digest(runner))
    fixed = []
    all_lines = []
    for case in contract["cases"]:
        ref = Reference(case["lines"][0])
        expected = [ref.feed(case["lines"][0])]
        for line in case["lines"][1:]:
            expected.append(ref.feed(line))
        fixed.append({"id": case["id"], "lines": case["lines"], "expected": expected})
        all_lines.extend(case["lines"])

    random_lines = generate_random_lines(seed, groups, steps)
    random_meta = []
    for gi, lines in enumerate(random_lines):
        ref = Reference(lines[0])
        expected = [ref.feed(lines[0])]
        for line in lines[1:]:
            expected.append(ref.feed(line))
        random_meta.append({"group": gi, "lines": lines, "expected": expected})
        all_lines.extend(lines)

    text = "\n".join(all_lines) + "\n"
    run = run_runner(runner, text, timeout=timeout, max_output=max_output)
    result = {
        "command": "python -B " + " ".join(shlex.quote(x) for x in sys.argv),
        "input_digests": input_digests,
        "environment": {"python": platform.python_version(), "platform": sys.platform},
        "seed": seed, "runner_kind": _runner_kind(runner),
        "real_c": False if str(runner).endswith(".py") else None,
        "runner": str(runner), "cases": [], "summary": {}, "mutations": [],
    }
    if (run["error"] is not None or run["returncode"] != 0
            or run["timeout"] or run["output_limit"]):
        reason = run["error"] or f"runner exit {run['returncode']}"
        result["cases"].append(_case_record(
            "runner", "runner", "exit 0",
            {"returncode": run["returncode"], "timeout": run["timeout"],
             "output_limit": run["output_limit"], "error": run["error"]},
            "blocked" if run["error"] == "runner missing" else "fail", reason))
        result["summary"] = {"fixed_cases": 0, "fixed_steps": 0, "fixed_failed": 0,
                             "random_groups": 0, "random_steps": 0,
                             "random_failed": 0, "status": "fail"}
        return result

    actual_lines = run["stdout"].decode("utf-8", "replace").splitlines()
    if len(actual_lines) != len(all_lines):
        flat = [line for item in fixed + random_meta for line in item["expected"]]
        offset = next((i for i,(a,b) in enumerate(zip(flat,actual_lines)) if a != b),
                      min(len(flat),len(actual_lines)))
        start = 0
        for item in fixed + random_meta:
            if start + len(item["lines"]) > offset:
                break
            start += len(item["lines"])
        if offset == len(flat):
            start -= len(item["lines"])
        result["first_difference"] = {
            "case": item.get("id",item.get("group")), "step": offset-start,
            "prefix": item["lines"][:offset-start+1],
            "expected": flat[offset] if offset < len(flat) else None,
            "actual": actual_lines[offset] if offset < len(actual_lines) else None}
        result["cases"].append(_case_record(
            "runner", "runner", len(all_lines), len(actual_lines), "fail",
            "line count mismatch", {"expected_lines": len(all_lines),
                                    "actual_lines": len(actual_lines)}))
        result["summary"] = {"fixed_cases": 0, "fixed_steps": 0, "fixed_failed": 0,
                             "random_groups": 0, "random_steps": 0,
                             "random_failed": 0, "status": "fail"}
        return result

    index = 0
    fixed_failed = 0
    for item in fixed:
        actual = actual_lines[index:index + len(item["lines"])]
        index += len(item["lines"])
        expected = item["expected"]
        first_diff = None
        problem = None
        checker = InvariantChecker()
        for i, (line, exp_line, act_line) in enumerate(zip(item["lines"], expected, actual)):
            try:
                exp = parse_output(exp_line)
                act = parse_output(act_line)
            except ProtocolError as exc:
                first_diff = {"step": i, "command": line, "expected": exp_line,
                              "actual": act_line, "error": str(exc)}
                problem = "malformed output"
                break
            if format_fields(act) != format_fields(exp):
                first_diff = {"step": i, "command": line, "expected": exp_line,
                              "actual": act_line}
                problem = "output mismatch"
                break
            inv = checker.feed(parse_command(line), act)
            if inv:
                first_diff = {"step": i, "command": line, "expected": "invariant ok",
                              "actual": inv}
                problem = "invariant mismatch"
                break
        status = "pass" if problem is None else "fail"
        if status == "fail":
            first_diff["prefix"] = item["lines"][:first_diff["step"]+1]
            fixed_failed += 1
        result["cases"].append(_case_record(
            "fixed/" + item["id"], "fixed", expected, actual, status,
            "match" if problem is None else problem, first_diff))

    random_failed = 0
    first_random = None
    for item in random_meta:
        actual = actual_lines[index:index + len(item["lines"])]
        index += len(item["lines"])
        checker = InvariantChecker()
        for i, (line, exp_line, act_line) in enumerate(
                zip(item["lines"], item["expected"], actual)):
            try:
                exp = parse_output(exp_line)
                act = parse_output(act_line)
            except ProtocolError as exc:
                first_random = {"group": item["group"], "step": i, "command": line,
                                "expected": exp_line, "actual": act_line,
                                "error": str(exc)}
                break
            if format_fields(act) != format_fields(exp):
                first_random = {"group": item["group"], "step": i, "command": line,
                                "expected": exp_line, "actual": act_line}
                break
            inv = checker.feed(parse_command(line), act)
            if inv:
                first_random = {"group": item["group"], "step": i, "command": line,
                                "expected": "invariant ok", "actual": inv}
                break
        if first_random:
            first_random["prefix"] = item["lines"][:first_random["step"]+1]
            random_failed = 1
            break
    result["cases"].append(_case_record(
        f"random/{seed}/{groups}x{steps}", "random",
        {"groups": groups, "steps": steps, "mismatches": 0},
        {"groups": groups, "steps": steps, "mismatches": random_failed,
         "first_failure": first_random},
        "pass" if random_failed == 0 else "fail",
        "independent ownership ledger" if random_failed == 0 else "first random mismatch"))
    result["summary"] = {
        "fixed_cases": len(fixed), "fixed_steps": sum(len(x["lines"]) for x in fixed),
        "fixed_failed": fixed_failed, "random_groups": groups,
        "random_steps": groups * steps, "random_failed": random_failed,
        "status": "pass" if fixed_failed == 0 and random_failed == 0 else "fail",
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", required=True)
    parser.add_argument("--contract", default="fixtures/c-owned-v1/cases.json")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--groups", type=int, default=1000)
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-output", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        result = compare(args.runner, args.contract, seed=args.seed, groups=args.groups,
                         steps=args.steps, timeout=args.timeout, max_output=args.max_output)
    except (OSError, ValueError, ProtocolError) as exc:
        print("BLOCKED: " + str(exc), file=sys.stderr)
        return 2
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    print(f"fixed={result['summary'].get('fixed_cases', 0)} "
          f"groups={result['summary'].get('random_groups', 0)} steps="
          f"{result['summary'].get('random_steps', 0)} "
          f"status={result['summary'].get('status', 'fail')}")
    return 0 if result["summary"].get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
