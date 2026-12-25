#!/usr/bin/env python3
"""Build and run the C dual-window core, protocol runner, and self-tests."""
from __future__ import print_function

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIGESTS = {
    "header": "5910c77ad1c58397af19cebf80e2380b7f5ebf2dccd04432e1485385fad27823",
    "cases": "f221d245db224b8c1576f1126fad566ad87219b92456e2239aa12bbe391888f4",
    "expected": "6e27fe105eed5f1586a23a5ed1841060fc6bb3284952865985e7efd48371ff66",
}
TIMEOUT = 20
COMMAND = (
    "python -B tests/c_window/test_c_window.py "
    "--contract fixtures/c-window-v1/cases.json --json c-window-results.json"
)


ROOT = HERE.parents[1]
CONTRACT_DIR = ROOT / "tools/c_window"
CORE_DIR = ROOT / "tools/c_owned"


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
    if zig := shutil.which("zig"):
        candidates.append([zig, "cc"])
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
        "-I", str(CORE_DIR),
        "-I", str(CONTRACT_DIR),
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


def validate_contract(doc, expected_lines):
    if doc.get("schema") != "ios-pixel.c-window.v1":
        return "schema"
    cases = doc.get("cases")
    if not isinstance(cases, list) or len(cases) != 48:
        return "case count"
    ids = []
    lines = 0
    for case in cases:
        if not isinstance(case, dict) or "id" not in case or "lines" not in case:
            return "case shape"
        if not isinstance(case["id"], str) or not isinstance(case["lines"], list):
            return "case types"
        ids.append(case["id"])
        lines += len(case["lines"])
    if len(set(ids)) != 48 or lines != 234 or len(expected_lines) != 234:
        return "uniqueness or steps"
    return None


BAD_INPUTS = (
    ("empty", "", "init"),
    ("no_init", "GET 12 14 1 NONE\n", "init"),
    ("unknown", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nFOO\n", "command"),
    ("blank", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\n\n", "syntax"),
    ("minus", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 12 -1 1 NONE\n", "syntax"),
    ("plus", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 12 +14 1 NONE\n", "syntax"),
    ("hex", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 0xc 14 1 NONE\n", "syntax"),
    ("overflow", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 12 14 18446744073709551616 NONE\n", "syntax"),
    ("missing_get", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 12 14 1\n", "syntax"),
    ("extra_check", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nCHECK 1\n", "syntax"),
    ("bad_fault", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET 12 14 1 BOOM\n", "fault"),
    ("bad_close_fault", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nCLOSE LOW_SKIP\n", "fault"),
    ("bad_init", "INIT 2 40960\n", "init"),
    ("lead_zero", "INIT 2 040960 65536 65536 73728 1 2 2 73728 2 73727 0\n", "init"),
    ("n_high", "INIT 9 0 8192 1 2 2 73728 2 73727 0\n", "init"),
    ("k_high", "INIT 1 0 8192 1 2 2 73728 2 73727 8\n", "init"),
    ("nul", "INIT 0 1 1 1 8192 0 0 0\nSNAP\x00tail\n", "syntax"),
    ("over_by_one", "A" * 1025 + "\n", "long"),
    ("long_eof", "INIT 0 1 1 1 8192 0 0 0\n" + "A" * 1030, "long"),
    ("long", "INIT 1 0 8192 1 2 2 73728 0 0 0\n" + ("A" * 1100) + "\n", "long"),
    ("trunc", "INIT 1 0 8192 1 2 2 73728 0 0 0", "truncated"),
    ("take_missing", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nTAKE 40960\n", "syntax"),
    ("swap_extra", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nSWAP 1\n", "syntax"),
    ("double_space", "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\nGET  12 14 1 NONE\n", "syntax"),
)


MUTATIONS = (
    (
        "ignore_payload",
        "    cuts[n].lo = first * PX_PAGE;\n    cuts[n].hi = end * PX_PAGE;\n    n++;\n    return pw_merge_cuts(cuts, n);",
        "    (void)first;\n    (void)end;\n    return pw_merge_cuts(cuts, n);",
        "payload",
    ),
    (
        "ignore_generation",
        "        if (lease->payload_first == payload_first && lease->payload_end == payload_end\n            && lease->generation == generation) {",
        "        if (lease->payload_first == payload_first && lease->payload_end == payload_end) {",
        "generation",
    ),
    (
        "fresh_release_key",
        "    key = lease->view.key;\n    status = pw_read_view(lease, &view);\n    if (status != PX_OK || view.key != key || !pw_span_occupied(&view, base, pages)\n        || !pw_handle_live(handle)) {",
        "    status = pw_read_view(lease, &view);\n    key = view.key;\n    if (status != PX_OK || !pw_span_occupied(&view, base, pages)\n        || !pw_handle_live(handle)) {",
        "fresh_key",
    ),
    (
        "forward_release",
        "        status = pw_release_one(lease, lease->view.count - 1u, 0);",
        "        status = pw_release_one(lease, 0, 0);",
        "order",
    ),
    (
        "continue_after_fail",
        "        status = pw_release_one(lease, lease->view.count - 1u, 0);\n        if (status != PW_CLOSED) {\n            return status;\n        }",
        "        status = pw_release_one(lease, lease->view.count - 1u, 0);\n        if (status != PW_CLOSED) {\n            if (lease->view.count > 1u) {\n                lease->view.state = PW_HELD;\n                (void)pw_release_one(lease, 0, 0);\n            }\n            return status;\n        }",
        "continue_fail",
    ),
    (
        "rollback_drop_pending",
        "    if (status != PW_CLOSED) {\n        return PW_ROLLBACK_FAILED;\n    }\n    pw_set_idle(lease);\n    return PW_LOW_UNAVAILABLE;",
        "    if (status != PW_CLOSED) {\n        pw_clear_pending(lease);\n        return PW_ROLLBACK_FAILED;\n    }\n    pw_set_idle(lease);\n    return PW_LOW_UNAVAILABLE;",
        "rollback_pending",
    ),
)


CHECKER = r'''
#include "pixel_window.h"
#include <stdio.h>
#include <string.h>

static void nop(void *arg) { (void)arg; }

typedef struct {
    px_session *session;
    int bump_on_release_read;
    int fail_first_release;
    int drift_before_rollback;
    unsigned reads;
    unsigned releases;
    uint64_t first_release_base;
} probe;

static px_status rd(void *arg, px_view *out) {
    probe *p = (probe *)arg;
    p->reads++;
    if (p->bump_on_release_read && p->reads == 2) {
        px_view cur;
        px_read(p->session, &cur);
        px_at(p->session, 57344, 1, cur.key);
    }
    return px_read(p->session, out);
}
static px_reply at(void *arg, uint64_t b, uint64_t n, uint64_t k) {
    probe *p = (probe *)arg; return px_at(p->session, b, n, k);
}
static px_reply mx(void *arg, uint64_t l, uint64_t n, uint64_t k, const px_range *e, size_t c) {
    probe *p = (probe *)arg;
    if (p->drift_before_rollback) {
        px_view cur;
        px_read(p->session, &cur);
        px_at(p->session, 57344, 1, cur.key);
    }
    return px_max(p->session, l, n, k, e, c);
}
static px_reply rel(void *arg, uint64_t b, uint64_t n, uint64_t k, px_handle h) {
    probe *p = (probe *)arg;
    px_reply reply;
    p->releases++;
    if (p->releases == 1) p->first_release_base = b;
    if (p->fail_first_release && p->releases == 1) {
        reply.status = PX_UNAVAILABLE;
        reply.key = k;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = 0;
        return reply;
    }
    return px_release(p->session, b, n, k, h);
}

static pw_policy policy(void) {
    pw_policy p;
    memset(&p, 0, sizeof(p));
    p.align_pages = 1; p.min_pages = 2; p.max_pages = 2;
    p.ceiling = 73728; p.low_pages = 2; p.low_limit = 73727;
    return p;
}

static int setup(px_session *session, probe *p, pw_lease *lease, pw_policy pol) {
    pw_ops ops;
    px_guard guard;
    px_range banks[2];
    banks[0].lo = 40960; banks[0].hi = 65536;
    banks[1].lo = 65536; banks[1].hi = 73728;
    guard.arg = 0; guard.enter = nop; guard.leave = nop;
    memset(p, 0, sizeof(*p));
    memset(lease, 0, sizeof(*lease));
    p->session = session;
    if (px_init(session, 1, banks, 2, guard) != PX_OK) return 0;
    ops.arg = p; ops.read = rd; ops.at = at; ops.max = mx; ops.release = rel;
    return pw_init(lease, &pol, &ops) == PW_READY;
}

int main(int argc, char **argv) {
    px_session session;
    pw_lease lease;
    probe p;
    pw_policy pol = policy();
    pw_view snap;
    const char *kind = argc > 1 ? argv[1] : "";
    if (!setup(&session, &p, &lease, pol)) return 1;
    if (kind[0] == 'p') {
        if (pw_acquire(&lease, 10, 18, 1) != PW_NO_WINDOW) return 1;
    } else if (kind[0] == 'g') {
        if (pw_acquire(&lease, 12, 14, 1) != PW_ACQUIRED) return 1;
        if (pw_acquire(&lease, 12, 14, 2) != PW_ACQUIRED) return 1;
        if (lease.generation != 2) return 1;
    } else if (kind[0] == 'f') {
        if (pw_acquire(&lease, 12, 14, 1) != PW_ACQUIRED) return 1;
        p.reads = 0;
        p.bump_on_release_read = 1;
        if (pw_close(&lease) != PW_OWNERSHIP_UNKNOWN) return 1;
        if (lease.view.state != PW_QUARANTINED || p.releases != 0) return 1;
    } else if (kind[0] == 'o') {
        if (pw_acquire(&lease, 12, 14, 1) != PW_ACQUIRED) return 1;
        if (pw_close(&lease) != PW_CLOSED) return 1;
        if (p.first_release_base != 65536) return 1;
    } else if (kind[0] == 'c') {
        if (pw_acquire(&lease, 12, 14, 1) != PW_ACQUIRED) return 1;
        p.fail_first_release = 1;
        if (pw_close(&lease) != PW_CLEANUP_FAILED) return 1;
        if (lease.view.count != 2 || p.releases != 1) return 1;
    } else if (kind[0] == 'r') {
        pol.low_limit = 40959;
        if (!setup(&session, &p, &lease, pol)) return 1;
        p.drift_before_rollback = 1;
        if (pw_acquire(&lease, 12, 14, 1) != PW_ROLLBACK_FAILED) return 1;
        if (pw_snapshot(&lease, &snap) != PW_READY || snap.count != 1) return 1;
        if (snap.pending[0].base != 40960) return 1;
    } else {
        return 1;
    }
    fprintf(stderr, "%s\n", kind);
    return 0;
}
'''


def parse_args(argv):
    parser = argparse.ArgumentParser(description="C dual-window tests")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--json", required=True)
    parser.add_argument("--compiler", default="")
    return parser.parse_args(argv)


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    contract = Path(args.contract)
    out_path = Path(args.json)
    cases_raw = contract.read_bytes()
    header = CONTRACT_DIR / "pixel_window.h"
    expected_path = contract.with_name("expected.txt")
    digests = {
        "cases": hashlib.sha256(cases_raw).hexdigest(),
        "header": sha256_file(header) if header.is_file() else "",
        "expected": sha256_file(expected_path) if expected_path.is_file() else "",
    }
    if (digests["cases"] != DIGESTS["cases"] or digests["header"] != DIGESTS["header"]
            or digests["expected"] != DIGESTS["expected"]):
        write_json(out_path, {
            "command": COMMAND,
            "input_digests": digests,
            "environment": {},
            "runner_kind": "c-window",
            "seed": None,
            "summary": {"passed": 0, "failed": 1, "blocked": 0, "not_run": 0},
            "cases": [record("input_digest", DIGESTS, digests, "digest mismatch", "input")],
            "mutations": [],
        })
        print("digest mismatch")
        return 1

    doc = json.loads(cases_raw.decode("utf-8"))
    expected_lines = expected_path.read_text(encoding="utf-8").splitlines()
    problem = validate_contract(doc, expected_lines)
    if problem:
        print("contract structure mismatch")
        return 1

    compilers = find_compiler()
    if args.compiler:
        compilers = [[args.compiler]] + compilers
    if not compilers:
        write_json(out_path, {
            "command": COMMAND,
            "input_digests": digests,
            "environment": {"compiler": None},
            "runner_kind": "c-window",
            "seed": None,
            "summary": {"passed": 0, "failed": 0, "blocked": 1, "not_run": 0},
            "cases": [record("compiler", "available", None, "no compiler", "build", "blocked")],
            "mutations": [],
        })
        print("blocked: no compiler")
        return 1

    cases = []
    failed = 0
    blocked = 0
    not_run = 0
    compiler_used = None
    compile_log = ""
    mutations = []
    built = False

    with tempfile.TemporaryDirectory(prefix="c window ") as tmp:
        tmp_path = Path(tmp)
        trace = tmp_path / "pw_trace.exe"
        api = tmp_path / "test_pixel_window.exe"
        last_err = ""
        for compiler in compilers:
            proc, _cmd = compile_bin(
                compiler,
                [CORE_DIR / "pixel_owned.c", CONTRACT_DIR / "pixel_window.c", HERE / "pw_trace.c"],
                trace,
            )
            if proc.returncode == 0 and trace.is_file():
                proc2, _cmd2 = compile_bin(
                    compiler,
                    [CORE_DIR / "pixel_owned.c", CONTRACT_DIR / "pixel_window.c", HERE / "test_pixel_window.c"],
                    api,
                )
                if proc2.returncode == 0 and api.is_file():
                    compiler_used = compiler
                    compile_log = (proc.stderr or "") + (proc2.stderr or "")
                    built = True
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
                cases.append(record("shared_protocol", 0, None if ran is None else {
                    "code": ran.returncode, "stderr": ran.stderr[-300:], "stdout": ran.stdout[-300:]
                }, "runner failed", "shared"))
                failed += 1
            else:
                got = ran.stdout.splitlines()
                if got != expected_lines:
                    mismatch = next((i for i, (a, b) in enumerate(zip(got, expected_lines)) if a != b),
                                    min(len(got), len(expected_lines)))
                    cases.append(record(
                        "shared_protocol",
                        expected_lines[mismatch] if mismatch < len(expected_lines) else None,
                        got[mismatch] if mismatch < len(got) else None,
                        "first mismatch line %d" % (mismatch + 1),
                        "shared",
                    ))
                    failed += 1
                else:
                    cases.append(record("shared_protocol", 234, 234, "48 cases 234 steps", "shared"))

            api_run = run_cmd([str(api)], timeout=TIMEOUT)
            api_pass = api_run.stdout.count("PASS ")
            api_fail = api_run.stdout.count("FAIL ") + api_run.stderr.count("FAIL ")
            api_ok = api_run.returncode == 0 and api_fail == 0 and api_pass >= 60
            cases.append(record("api_selftest", {"pass": ">=60", "fail": 0},
                                {"code": api_run.returncode, "pass": api_pass, "fail": api_fail,
                                 "stdout": api_run.stdout[-400:]},
                                "C API tests", "named", "pass" if api_ok else "fail"))
            if not api_ok:
                failed += 1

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

            source = (CONTRACT_DIR / "pixel_window.c").read_text(encoding="utf-8")
            owned = CORE_DIR / "pixel_owned.c"
            for name, old, new, kind in MUTATIONS:
                if old not in source:
                    mutations.append({"id": name, "status": "fail", "reason": "anchor missing", "assertion": kind})
                    failed += 1
                    continue
                mut_dir = tmp_path / name
                mut_dir.mkdir()
                (mut_dir / "pixel_window.c").write_text(source.replace(old, new, 1), encoding="utf-8")
                (mut_dir / "check.c").write_text(CHECKER, encoding="utf-8")
                orig_bin = mut_dir / "orig.exe"
                mut_bin = mut_dir / "mut.exe"
                built_orig, _ = compile_bin(
                    compiler_used,
                    [owned, CONTRACT_DIR / "pixel_window.c", mut_dir / "check.c"],
                    orig_bin,
                )
                if built_orig.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": built_orig.stderr[-300:], "assertion": kind})
                    failed += 1
                    continue
                orig_run = run_cmd([str(orig_bin), kind], timeout=TIMEOUT)
                if orig_run.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": "original assertion failed", "assertion": kind})
                    failed += 1
                    continue
                built_mut, _ = compile_bin(
                    compiler_used,
                    [owned, mut_dir / "pixel_window.c", mut_dir / "check.c"],
                    mut_bin,
                )
                if built_mut.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": "mutation compile failed", "assertion": kind})
                    failed += 1
                    continue
                try:
                    checked = run_cmd([str(mut_bin), kind], timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    mutations.append({"id": name, "status": "fail", "reason": "timeout", "assertion": kind})
                    failed += 1
                    continue
                detected = checked.returncode == 1
                mutations.append({
                    "id": name,
                    "status": "pass" if detected else "fail",
                    "reason": "mutated checker failed" if detected else "mutation not detected",
                    "exit_code": checked.returncode,
                    "assertion": kind,
                })
                if not detected:
                    failed += 1

    passed = sum(1 for item in cases if item["status"] == "pass")
    write_json(out_path, {
        "command": COMMAND,
        "input_digests": digests,
        "environment": {
            "compiler": None if not compiler_used else " ".join(Path(part).name for part in compiler_used),
            "warnings": compile_log,
            "timeout_s": TIMEOUT,
        },
        "runner_kind": "c-window",
        "seed": None,
        "cases": cases,
        "summary": {
            "shared_cases": 48,
            "shared_steps": 234,
            "passed": passed,
            "failed": failed,
            "blocked": blocked,
            "not_run": not_run,
            "fallback_allowed": False,
            "marker_calls": 0,
            "allow_pack": False,
        },
        "mutations": mutations if built else [],
    })
    print("passed=%d failed=%d blocked=%d not_run=%d mutations=%d" % (
        passed, failed, blocked, not_run,
        sum(1 for item in mutations if item["status"] == "pass"),
    ))
    return 1 if failed or blocked else 0


if __name__ == "__main__":
    sys.exit(main())
