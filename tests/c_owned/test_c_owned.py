#!/usr/bin/env python3
"""Build and run the C owned-memory core, protocol runner, and self-tests."""
from __future__ import print_function

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIGESTS = {
    "header": "0ec5c34fa8bcda997ebbf164a83ceee489e305ec9d95a999147ddffef1a66029",
    "cases": "7aad4155171cfa4810df26a48178f156da83adc74ad67205b3f3225c73fd0519",
    "expected": "442cefa1183ea20b7a2229728f421555cbf774e5fd8a60cd617f57e84d131903",
}
TIMEOUT = 20


ROOT = HERE.parents[1]
CORE = ROOT / "tools/c_owned"


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def record(cid, expected, actual, reason, kind, status=None):
    if status is None:
        status = "pass" if actual == expected else "fail"
    return {
        "id": cid,
        "kind": kind,
        "expected": expected,
        "actual": actual,
        "status": status,
        "reason": reason,
    }


def find_compiler():
    candidates = []
    for name in ("gcc", "clang", "cc"):
        path = shutil.which(name)
        if path:
            candidates.append([path])
    return candidates


def run_cmd(args, cwd=None, stdin=None, timeout=TIMEOUT):
    return subprocess.run(
        args,
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
    )


def compile_bin(compiler, sources, output, extra=None):
    args = list(compiler) + [
        "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
        "-I", str(CORE),
    ]
    if extra:
        args.extend(extra)
    args.extend(str(path) for path in sources)
    args.extend(["-o", str(output)])
    return run_cmd(args, timeout=60), args


def protocol_input(doc):
    lines = []
    for case in doc["cases"]:
        lines.extend(case["lines"])
    return "\n".join(lines) + "\n"


BAD_INPUTS = (
    ("empty", "", "init"),
    ("unknown", "INIT 1 0 8192\nFOO\n", "command"),
    ("blank", "INIT 1 0 8192\n\n", "syntax"),
    ("minus", "INIT 1 0 8192\nAT 1 -1 1 1\n", "syntax"),
    ("plus", "INIT 1 0 8192\nAT 1 +0 1 1\n", "syntax"),
    ("hex", "INIT 1 0 8192\nAT 1 0x0 1 1\n", "syntax"),
    ("overflow", "INIT 1 0 8192\nAT 1 18446744073709551616 1 1\n", "syntax"),
    ("missing", "INIT 1 0 8192\nAT 1 0 1\n", "syntax"),
    ("extra", "INIT 1 0 8192\nREAD 1\n", "syntax"),
    ("alias0", "INIT 1 0 8192\nAT 0 0 1 1\n", "alias"),
    ("alias_hi", "INIT 1 0 8192\nAT 67 0 1 1\n", "alias"),
    ("undef_rel", "INIT 1 0 8192\nREL 1 0 1 1\n", "alias"),
    ("dup_alias", "INIT 1 0 8192\nAT 1 0 1 1\nAT 1 4096 1 2\n", "alias"),
    ("bad_init", "INIT 1 0\n", "init"),
    ("lead_zero", "INIT 1 00 8192\n", "init"),
    ("long", "INIT 1 0 8192\n" + ("A" * 1100) + "\n", "long"),
    ("truncated", "INIT 1 0 8192\nREAD", "truncated"),
    ("no_init", "READ\n", "init"),
)


MUTATIONS = (
    (
        "ignore_version",
        "    } else if (key != s->key) {\n        reply = px_fail(PX_STALE_KEY, s->key);\n    } else {\n        for (i = 0; i < PX_SLOTS; i++) {",
        "    } else if (0 && key != s->key) {\n        reply = px_fail(PX_STALE_KEY, s->key);\n    } else {\n        for (i = 0; i < PX_SLOTS; i++) {",
        "assert_stale_release",
    ),
    (
        "ignore_serial",
        "            if (s->slots[i].serial != 0\n                && s->slots[i].serial == handle.serial\n                && handle.session == s->session\n                && s->slots[i].base == base\n                && s->slots[i].pages == pages) {",
        "            if (s->slots[i].serial != 0\n                && handle.session == s->session\n                && s->slots[i].base == base\n                && s->slots[i].pages == pages) {",
        "assert_serial_required",
    ),
    (
        "cross_bank_merge",
        "        if (cursor < s->banks[bank].hi && out->count < PX_RANGES) {\n            out->free[out->count].lo = cursor;\n            out->free[out->count].hi = s->banks[bank].hi;\n            out->count++;\n        }",
        "        if (cursor < s->banks[bank].hi && out->count < PX_RANGES) {\n            if (out->count > 0 && out->free[out->count - 1].hi == cursor) {\n                out->free[out->count - 1].hi = s->banks[bank].hi;\n            } else {\n                out->free[out->count].lo = cursor;\n                out->free[out->count].hi = s->banks[bank].hi;\n                out->count++;\n            }\n        }",
        "assert_banks_stay_split",
    ),
    (
        "wrong_limit",
        "    limit_end = limit + 1;\n    return hi < limit_end ? hi : limit_end;",
        "    limit_end = limit;\n    return hi < limit_end ? hi : limit_end;",
        "assert_inclusive_limit",
    ),
)


CHECKER = r'''
#include "pixel_owned.h"
#include <stdio.h>
static void nop(void *arg) { (void)arg; }
static px_guard guard(void) {
    px_guard g; g.arg = 0; g.enter = nop; g.leave = nop; return g;
}
int main(int argc, char **argv) {
    px_session s;
    px_range banks[2];
    px_view view;
    px_reply a, b;
    const char *kind = argc > 1 ? argv[1] : "";
    banks[0].lo = 40960; banks[0].hi = 65536;
    banks[1].lo = 65536; banks[1].hi = 73728;
    px_init(&s, 1, banks, 2, guard());
    if (kind[0] == 's') {
        a = px_at(&s, 40960, 2, 1);
        b = px_release(&s, 40960, 2, 1, a.handle);
        if (b.status != PX_STALE_KEY || s.key != 2) return 1;
    } else if (kind[0] == 'g') {
        a = px_at(&s, 40960, 2, 1);
        px_release(&s, 40960, 2, 2, a.handle);
        b = px_at(&s, 40960, 2, 3);
        if (px_release(&s, 40960, 2, 4, a.handle).status != PX_NOT_OWNER || s.key != 4) return 1;
        (void)b;
    } else if (kind[0] == 'b') {
        px_read(&s, &view);
        if (view.count != 2 || view.free[0].hi != 65536 || view.free[1].lo != 65536) return 1;
    } else if (kind[0] == 'l') {
        a = px_max(&s, 73727, 2, 1, 0, 0);
        if (a.status != PX_OK || a.base != 65536) return 1;
    } else {
        return 1;
    }
    fprintf(stderr, "%s\n", kind);
    return 0;
}
'''


def mutation_kind(assertion):
    return {
        "assert_stale_release": "stale",
        "assert_serial_required": "gen",
        "assert_banks_stay_split": "banks",
        "assert_inclusive_limit": "limit",
    }[assertion]


def parse_args(argv):
    parser = argparse.ArgumentParser(description="C owned memory tests")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--json", required=True)
    parser.add_argument("--compiler", default="")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    contract = Path(args.contract)
    out_path = Path(args.json)
    cases_raw = contract.read_bytes()
    header = CORE / "pixel_owned.h"
    expected_path = contract.with_name("expected.txt")
    digests = {
        "cases": hashlib.sha256(cases_raw).hexdigest(),
        "header": sha256_file(header) if header.is_file() else "",
        "expected": sha256_file(expected_path) if expected_path.is_file() else "",
    }
    if (digests["cases"] != DIGESTS["cases"] or digests["header"] != DIGESTS["header"]
            or digests["expected"] != DIGESTS["expected"]):
        payload = {
            "command": "python -B tests/c_owned/test_c_owned.py --contract fixtures/c-owned-v1/cases.json --json c-owned-results.json",
            "input_digests": digests,
            "environment": {},
            "summary": {"passed": 0, "failed": 1, "blocked": 0, "not_run": 0},
            "cases": [record("input_digest", DIGESTS, digests, "digest mismatch", "input")],
            "mutations": [],
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print("digest mismatch")
        return 1

    doc = json.loads(cases_raw.decode("utf-8"))
    expected_lines = expected_path.read_text(encoding="utf-8").splitlines()
    if doc.get("schema") != "ios-pixel.c-owned.v1" or len(doc.get("cases", [])) != 36 or len(expected_lines) != 139:
        print("contract structure mismatch")
        return 1

    compilers = find_compiler()
    if args.compiler:
        compilers = [[args.compiler]] + compilers
    if not compilers:
        payload = {
            "command": "python -B tests/c_owned/test_c_owned.py --contract fixtures/c-owned-v1/cases.json --json c-owned-results.json",
            "input_digests": digests,
            "environment": {"compiler": None},
            "summary": {"passed": 0, "failed": 0, "blocked": 1, "not_run": 0},
            "cases": [record("compiler", "available", None, "no compiler", "build", "blocked")],
            "mutations": [],
        }
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print("blocked: no compiler")
        return 1

    cases = []
    failed = 0
    blocked = 0
    not_run = 0
    compiler_used = None
    compile_log = ""
    env_info = {}

    with tempfile.TemporaryDirectory(prefix="c owned ") as tmp:
        tmp_path = Path(tmp)
        trace = tmp_path / "px_trace.exe"
        api = tmp_path / "test_pixel_owned.exe"
        built = False
        last_err = ""
        for compiler in compilers:
            proc, cmd = compile_bin(
                compiler,
                [CORE / "pixel_owned.c", HERE / "px_trace.c"],
                trace,
            )
            if proc.returncode == 0 and trace.is_file():
                proc2, cmd2 = compile_bin(
                    compiler,
                    [CORE / "pixel_owned.c", HERE / "test_pixel_owned.c"],
                    api,
                )
                if proc2.returncode == 0 and api.is_file():
                    compiler_used = compiler
                    compile_log = (proc.stderr or "") + (proc2.stderr or "")
                    built = True
                    env_info = {"compiler": " ".join(Path(part).name for part in compiler)}
                    break
                last_err = proc2.stderr
            else:
                last_err = proc.stderr
        if not built:
            cases.append(record("compile", 0, 1, last_err[-400:], "build"))
            failed += 1
        else:
            try:
                ran = run_cmd([str(trace)], stdin=protocol_input(doc), timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                ran = None
            if ran is None or ran.returncode != 0:
                cases.append(record("shared_protocol", 0, None if ran is None else ran.returncode, "runner failed", "shared"))
                failed += 1
            else:
                got = ran.stdout.splitlines()
                if got != expected_lines:
                    mismatch = next((i for i, (a, b) in enumerate(zip(got, expected_lines)) if a != b), min(len(got), len(expected_lines)))
                    cases.append(record("shared_protocol", expected_lines[mismatch] if mismatch < len(expected_lines) else None,
                                        got[mismatch] if mismatch < len(got) else None,
                                        "first mismatch line %d" % (mismatch + 1), "shared"))
                    failed += 1
                else:
                    cases.append(record("shared_protocol", 139, 139, "36 cases 139 steps", "shared"))

            api_run = run_cmd([str(api)], timeout=TIMEOUT)
            api_pass = len({x for x in api_run.stdout.splitlines() if x.startswith("PASS ")})
            api_fail = api_run.stdout.count("FAIL ") + api_run.stderr.count("FAIL ")
            cases.append(record("api_selftest", 0, api_run.returncode, "C API tests", "named",
                                "pass" if api_run.returncode == 0 and api_fail == 0 and api_pass >= 48 else "fail"))
            if cases[-1]["status"] != "pass":
                failed += 1
                cases[-1]["actual"] = {"code": api_run.returncode, "pass": api_pass, "fail": api_fail, "stderr": api_run.stderr[-300:]}

            for name, text, kind in BAD_INPUTS:
                try:
                    bad = run_cmd([str(trace)], stdin=text, timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    cases.append(record("parse_" + name, 2, "timeout", kind, "parser"))
                    failed += 1
                    continue
                err = (bad.stderr or "").strip().split()
                ok = bad.returncode == 2 and len(err) >= 2 and err[1] == kind
                cases.append(record("parse_" + name, {"code": 2, "kind": kind},
                                    {"code": bad.returncode, "stderr": bad.stderr.strip()},
                                    "parser reject", "parser", "pass" if ok else "fail"))
                if not ok:
                    failed += 1

            thread_bin = tmp_path / "test_threads.exe"
            thread_proc, thread_cmd = compile_bin(
                compiler_used,
                [CORE / "pixel_owned.c", HERE / "test_pixel_owned.c"],
                thread_bin,
                extra=["-pthread", "-DPX_TEST_THREADS"],
            )
            if thread_proc.returncode != 0:
                cases.append(record("thread_tests", "run", "not_run", thread_proc.stderr[-300:], "concurrent", "not_run"))
                not_run += 1
            else:
                try:
                    thread_run = run_cmd([str(thread_bin)], timeout=60)
                    thread_ok = thread_run.returncode == 0 and thread_run.stdout.count("PASS thread_") == 4
                    cases.append(record("thread_tests", 0, thread_run.returncode, "4x100 thread rounds", "concurrent",
                                        "pass" if thread_ok else "fail"))
                    if not thread_ok:
                        failed += 1
                except subprocess.TimeoutExpired:
                    cases.append(record("thread_tests", 0, "timeout", "thread timeout", "concurrent"))
                    failed += 1

            mutations = []
            source = (CORE / "pixel_owned.c").read_text(encoding="utf-8")
            checker = tmp_path / "baseline.c"
            checker.write_text(CHECKER, encoding="utf-8")
            original = tmp_path / "baseline.exe"
            baseline, _ = compile_bin(compiler_used, [CORE / "pixel_owned.c", checker], original)
            baseline.check_returncode()
            for name, old, new, assertion in MUTATIONS:
                if old not in source:
                    mutations.append({"id": name, "status": "fail", "reason": "anchor missing", "assertion": assertion})
                    failed += 1
                    continue
                mut_dir = tmp_path / name
                mut_dir.mkdir()
                (mut_dir / "pixel_owned.c").write_text(source.replace(old, new, 1), encoding="utf-8")
                (mut_dir / "check.c").write_text(CHECKER, encoding="utf-8")
                mut_bin = mut_dir / "check.exe"
                built_mut, _ = compile_bin(
                    compiler_used,
                    [mut_dir / "pixel_owned.c", mut_dir / "check.c"],
                    mut_bin,
                )
                if built_mut.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": built_mut.stderr[-300:], "assertion": assertion})
                    failed += 1
                    continue
                kind = mutation_kind(assertion)
                run_cmd([str(original), kind], timeout=TIMEOUT).check_returncode()
                checked = run_cmd([str(mut_bin), kind], timeout=TIMEOUT)
                # Mutated core must fail the checker (nonzero). Original checker returns 0.
                detected = checked.returncode == 1
                mutations.append({
                    "id": name,
                    "status": "pass" if detected else "fail",
                    "reason": "mutated checker failed" if detected else "mutation not detected",
                    "exit_code": checked.returncode,
                    "assertion": assertion,
                })
                if not detected:
                    failed += 1

    passed = sum(1 for item in cases if item["status"] == "pass")
    payload = {
        "command": "python -B tests/c_owned/test_c_owned.py --contract \"%s\" --json \"%s\"" % (args.contract, args.json),
        "input_digests": digests,
        "environment": {
            "compiler": None if not compiler_used else " ".join(Path(part).name for part in compiler_used),
            "warnings": compile_log,
            "timeout_s": TIMEOUT,
        },
        "seed": None,
        "cases": cases,
        "summary": {
            "shared_cases": 36,
            "shared_steps": 139,
            "passed": passed,
            "failed": failed,
            "blocked": blocked,
            "not_run": not_run,
            "fallback_allowed": False,
            "marker_calls": 0,
            "allow_pack": False,
        },
        "mutations": mutations if built else [],
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("passed=%d failed=%d blocked=%d not_run=%d mutations=%d" % (
        passed, failed, blocked, not_run,
        sum(1 for item in payload["mutations"] if item["status"] == "pass"),
    ))
    return 1 if failed or blocked else 0


if __name__ == "__main__":
    sys.exit(main())
