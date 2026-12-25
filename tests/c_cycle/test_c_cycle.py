#!/usr/bin/env python3
"""Build and run the C loader cycle, protocol runner, and self-tests."""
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
    "header": "7bdc92bfdbf8d5f0db5a65800ac2fbce8db76db95d75f8c0a52ca6e8e71e6efc",
    "cases": "e9a90c95c96aa95b2d936a646d32d78c3937cfc1c25e5473b97c17e29965c6b4",
    "expected": "25424b111e69409fcd28fdee0b2b6a9d264b3bf23f6ba9f52741aff69018be55",
}
TIMEOUT = 20
COMMAND = (
    "python -B tests/c_cycle/test_c_cycle.py "
    "--contract fixtures/c-cycle-v1/cases.json --json c-cycle-results.json"
)


ROOT = HERE.parents[1]
CONTRACT_DIR = ROOT / "tools/c_cycle"
OWNED_DIR = ROOT / "tools" / "c_owned"
WINDOW_DIR = ROOT / "tools" / "c_window"
DIAG_C = ROOT / "tools" / "diagnostic.c"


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
        "-I", str(OWNED_DIR),
        "-I", str(WINDOW_DIR),
        "-I", str(CONTRACT_DIR),
    ]
    if extra:
        args.extend(extra)
    args.extend(str(path) for path in sources)
    args.extend(["-o", str(output)])
    return run_cmd(args, timeout=60), args


def core_sources(cycle_c):
    return [
        OWNED_DIR / "pixel_owned.c",
        WINDOW_DIR / "pixel_window.c",
        DIAG_C,
        cycle_c,
    ]


def protocol_input(doc):
    lines = []
    for case in doc["cases"]:
        lines.extend(case["lines"])
    return "\n".join(lines) + "\n"


def validate_contract(doc, expected_lines):
    if doc.get("schema") != "ios-pixel.c-cycle.v1":
        return "schema"
    cases = doc.get("cases")
    if not isinstance(cases, list) or len(cases) != 58:
        return "case count"
    ids = []
    lines = 0
    for case in cases:
        if not isinstance(case, dict) or "id" not in case or "lines" not in case:
            return "case shape"
        if not isinstance(case["id"], str) or not isinstance(case["lines"], list) or not case["lines"]:
            return "case types"
        if not str(case["lines"][0]).startswith("INIT "):
            return "first init"
        ids.append(case["id"])
        lines += len(case["lines"])
    if len(set(ids)) != 58 or lines != 261 or len(expected_lines) != 261:
        return "uniqueness or steps"
    return None


INIT = "INIT 2 40960 65536 65536 73728 1 2 2 73728 2 73727 0\n"
BAD_INPUTS = (
    ("empty", "", "init"),
    ("no_init", "RUN GOOD 1 0 OK NONE\n", "init"),
    ("unknown", INIT + "FOO\n", "command"),
    ("blank", INIT + "\n", "syntax"),
    ("minus", INIT + "RUN GOOD 1 -1 OK NONE\n", "syntax"),
    ("plus", INIT + "RUN GOOD +1 0 OK NONE\n", "syntax"),
    ("hex", INIT + "RUN GOOD 0x1 0 OK NONE\n", "syntax"),
    ("overflow", INIT + "RUN GOOD 18446744073709551616 0 OK NONE\n", "syntax"),
    ("missing_run", INIT + "RUN GOOD 1 0 OK\n", "syntax"),
    ("keep_high", INIT + "RUN GOOD 1 3 OK NONE\n", "syntax"),
    ("bad_profile", INIT + "RUN good 1 0 OK NONE\n", "profile"),
    ("bad_marker", INIT + "RUN GOOD 1 0 YES NONE\n", "marker"),
    ("bad_fault", INIT + "RUN GOOD 1 0 OK BOOM\n", "fault"),
    ("bad_close_fault", INIT + "CLOSE LOW_SKIP\n", "fault"),
    ("bad_init", "INIT 2 40960\n", "init"),
    ("lead_zero", "INIT 2 040960 65536 65536 73728 1 2 2 73728 2 73727 0\n", "init"),
    ("n_high", "INIT 9 0 8192 1 2 2 73728 2 73727 0\n", "init"),
    ("nul", INIT + "SNAP\x00tail\n", "syntax"),
    ("long_eof", INIT + "A" * 1100, "long"),
    ("over_by_one", INIT + "A" * 1025 + "\r\n", "long"),
    ("long", INIT + ("A" * 1100) + "\n", "long"),
    ("trunc", INIT.rstrip("\n"), "truncated"),
    ("take_missing", INIT + "TAKE 40960\n", "syntax"),
    ("double_space", INIT + "RUN  GOOD 1 0 OK NONE\n", "syntax"),
)


MUTATIONS = (
    (
        "allow_board",
        "    if (target->board != SYNTHETIC) {\n        return PC_UNKNOWN_TARGET;\n    }",
        "    if (target->board != SYNTHETIC && target->board != CAIMAN_MP) {\n        return PC_UNKNOWN_TARGET;\n    }",
        "board",
    ),
    (
        "skip_regions",
        "    if (!pc_regions_ok(target, &after)) {\n        pc_add_event(out, PC_REGIONS, PC_WINDOW_MISMATCH);\n        return pc_cleanup(ctx, out, PC_WINDOW_MISMATCH, 0, 0);\n    }",
        "    if (0 && !pc_regions_ok(target, &after)) {\n        pc_add_event(out, PC_REGIONS, PC_WINDOW_MISMATCH);\n        return pc_cleanup(ctx, out, PC_WINDOW_MISMATCH, 0, 0);\n    }",
        "regions",
    ),
    (
        "repeat_marker",
        "    diag = ios_pixel_diagnose(target, marker);",
        "    diag = ios_pixel_diagnose(target, marker);\n    if (marker != 0) {\n        (void)marker();\n        calls = 2;\n    }",
        "once",
    ),
    (
        "allow_reenter",
        "    if (ctx->busy) {\n        pc_take_snapshot(&ctx->lease, &out->snapshot);\n        pc_add_event(out, PC_REENTER, PC_REENTRANT);\n        out->status = PC_REENTRANT;\n        return PC_REENTRANT;\n    }",
        "    if (0 && ctx->busy) {\n        pc_take_snapshot(&ctx->lease, &out->snapshot);\n        pc_add_event(out, PC_REENTER, PC_REENTRANT);\n        out->status = PC_REENTRANT;\n        return PC_REENTRANT;\n    }",
        "reenter",
    ),
    (
        "skip_check",
        "    if (!pc_same_view(&after, &original)) {",
        "    if (0 && !pc_same_view(&after, &original)) {",
        "check",
    ),
    (
        "release_new",
        "        pc_add_event(out, PC_OWNERSHIP, own);\n        out->marker_calls = calls;\n        out->returned_to_mock = returned;\n        return pc_finish(ctx, out, own);",
        "        pc_add_event(out, PC_OWNERSHIP, own);\n        out->marker_calls = calls;\n        out->returned_to_mock = returned;\n        (void)pw_close(&ctx->lease);\n        return pc_finish(ctx, out, own);",
        "replace",
    ),
    (
        "retain_on_fail",
        "    if (simulate_status == PC_MOCK_MARKER && keep == 1u && checked == PW_VALID) {",
        "    if (keep == 1u && checked == PW_VALID) {",
        "retain",
    ),
    (
        "hide_cleanup_fail",
        "    if (mapped == PC_CLEANUP_FAILED || mapped == PC_OWNERSHIP_UNKNOWN || mapped == PC_QUARANTINED) {\n        return pc_finish(ctx, out, mapped);\n    }",
        "    if (mapped == PC_CLEANUP_FAILED || mapped == PC_OWNERSHIP_UNKNOWN || mapped == PC_QUARANTINED) {\n        return pc_finish(ctx, out, diagnostic_status);\n    }",
        "cleanup",
    ),
)


CHECKER = r'''
#include "pixel_cycle.h"
#include <stdio.h>
#include <string.h>

static void nop(void *arg) { (void)arg; }
static px_session *g_session;
static pc_context *g_ctx;
static unsigned g_marks;
static int g_fail_release;
static px_status rd(void *arg, px_view *out) { (void)arg; return px_read(g_session, out); }
static px_reply at(void *arg, uint64_t b, uint64_t p, uint64_t k) { (void)arg; return px_at(g_session, b, p, k); }
static px_reply mx(void *arg, uint64_t l, uint64_t p, uint64_t k, const px_range *e, size_t c) {
    (void)arg; return px_max(g_session, l, p, k, e, c);
}
static px_reply rel(void *arg, uint64_t b, uint64_t p, uint64_t k, px_handle h) {
    px_reply reply;
    (void)arg;
    reply = px_release(g_session, b, p, k, h);
    if (g_fail_release && reply.status == PX_OK) {
        reply.status = PX_UNAVAILABLE;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = 0;
    }
    return reply;
}
static int mark_ok(void) { g_marks++; return 1; }
static int mark_fail(void) { g_marks++; return 0; }
static int mark_reenter(void) {
    pc_result nested;
    conditions t;
    span mem[2];
    g_marks++;
    mem[0].start = 8; mem[0].end = 16; mem[1].start = 16; mem[1].end = 18;
    memset(&t, 0, sizeof(t));
    t.board = SYNTHETIC; t.entry = 1; t.returns = 1; t.output = 1;
    t.memory = mem; t.count = 2;
    t.requested.start = 10; t.requested.end = 12;
    t.reserved.start = 8; t.reserved.end = 10;
    t.payload.start = 12; t.payload.end = 14;
    if (pc_run(g_ctx, &t, 1, 0, mark_ok, &nested) != PC_REENTRANT) return 0;
    return 1;
}
static int mark_replace(void) {
    g_marks++;
    if (pw_close(&g_ctx->lease) != PW_CLOSED) return 0;
    return pw_acquire(&g_ctx->lease, 12, 14, 1) == PW_ACQUIRED ? 1 : 0;
}

static int setup(px_session *session, pc_context *ctx) {
    pw_ops ops;
    pw_policy pol;
    px_guard guard;
    px_range banks[2];
    banks[0].lo = 40960; banks[0].hi = 65536;
    banks[1].lo = 65536; banks[1].hi = 73728;
    guard.arg = 0; guard.enter = nop; guard.leave = nop;
    memset(ctx, 0, sizeof(*ctx));
    memset(&pol, 0, sizeof(pol));
    pol.align_pages = 1; pol.min_pages = 2; pol.max_pages = 2;
    pol.ceiling = 73728; pol.low_pages = 2; pol.low_limit = 73727;
    g_session = session;
    g_ctx = ctx;
    g_fail_release = 0;
    if (px_init(session, 1, banks, 2, guard) != PX_OK) return 0;
    ops.arg = 0; ops.read = rd; ops.at = at; ops.max = mx; ops.release = rel;
    return pw_init(&ctx->lease, &pol, &ops) == PW_READY;
}

static conditions good(span *mem) {
    conditions t;
    mem[0].start = 8; mem[0].end = 16; mem[1].start = 16; mem[1].end = 18;
    memset(&t, 0, sizeof(t));
    t.board = SYNTHETIC; t.entry = 1; t.returns = 1; t.output = 1;
    t.memory = mem; t.count = 2;
    t.requested.start = 10; t.requested.end = 12;
    t.reserved.start = 8; t.reserved.end = 10;
    t.payload.start = 12; t.payload.end = 14;
    return t;
}

int main(int argc, char **argv) {
    px_session session;
    pc_context ctx;
    span mem[2];
    conditions t;
    pc_result out;
    const char *kind = argc > 1 ? argv[1] : "";
    g_marks = 0;
    if (!setup(&session, &ctx)) return 1;
    t = good(mem);
    if (kind[0] == 'b') {
        t.board = CAIMAN_MP;
        if (pc_run(&ctx, &t, 1, 0, mark_ok, &out) != PC_UNKNOWN_TARGET) return 1;
        if (g_marks != 0) return 1;
    } else if (kind[0] == 'r' && kind[1] == 'e' && kind[2] == 'g') {
        px_range one;
        pw_ops ops;
        pw_policy pol;
        px_guard guard;
        one.lo = 57344; one.hi = 65536;
        guard.arg = 0; guard.enter = nop; guard.leave = nop;
        memset(&ctx, 0, sizeof(ctx));
        memset(&pol, 0, sizeof(pol));
        pol.align_pages = 1; pol.min_pages = 2; pol.max_pages = 2;
        pol.ceiling = 73728; pol.low_pages = 0; pol.low_limit = 0;
        if (px_init(&session, 2, &one, 1, guard) != PX_OK) return 1;
        ops.arg = 0; ops.read = rd; ops.at = at; ops.max = mx; ops.release = rel;
        if (pw_init(&ctx.lease, &pol, &ops) != PW_READY) return 1;
        if (pc_run(&ctx, &t, 1, 0, mark_ok, &out) != PC_WINDOW_MISMATCH) return 1;
        if (g_marks != 0) return 1;
    } else if (kind[0] == 'o') {
        if (pc_run(&ctx, &t, 1, 0, mark_ok, &out) != PC_MOCK_MARKER) return 1;
        if (g_marks != 1 || out.marker_calls != 1) return 1;
    } else if (kind[0] == 'r' && kind[1] == 'e' && kind[2] == 'e') {
        if (pc_run(&ctx, &t, 1, 1, mark_reenter, &out) != PC_MOCK_MARKER) return 1;
        if (g_marks != 1) return 1;
    } else if (kind[0] == 'c' && kind[1] == 'h') {
        if (pc_run(&ctx, &t, 1, 1, mark_ok, &out) != PC_MOCK_MARKER) return 1;
        if (pw_close(&ctx.lease) != PW_CLOSED) return 1;
        if (!setup(&session, &ctx)) return 1;
        if (pc_run(&ctx, &t, 1, 0, mark_replace, &out) != PC_OWNERSHIP_UNKNOWN) return 1;
        if (out.snapshot.state != PW_HELD) return 1;
    } else if (kind[0] == 'r' && kind[1] == 'e' && kind[2] == 'p') {
        if (pc_run(&ctx, &t, 1, 0, mark_replace, &out) != PC_OWNERSHIP_UNKNOWN) return 1;
        if (out.snapshot.state != PW_HELD) return 1;
    } else if (kind[0] == 'r' && kind[1] == 'e' && kind[2] == 't') {
        if (pc_run(&ctx, &t, 1, 1, mark_fail, &out) != PC_MARKER_FAILED) return 1;
        if (out.snapshot.state != PW_IDLE) return 1;
    } else if (kind[0] == 'c' && kind[1] == 'l') {
        g_fail_release = 1;
        if (pc_run(&ctx, &t, 1, 0, mark_ok, &out) != PC_CLEANUP_FAILED) return 1;
        if (out.marker_calls != 1 || out.returned_to_mock != 1) return 1;
    } else {
        return 1;
    }
    fprintf(stderr, "%s\n", kind);
    return 0;
}
'''


def parse_args(argv):
    parser = argparse.ArgumentParser(description="C loader cycle tests")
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
    header = CONTRACT_DIR / "pixel_cycle.h"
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
            "runner_kind": "c-cycle",
            "seed": None,
            "summary": {"passed": 0, "failed": 1, "blocked": 0, "not_run": 0},
            "cases": [record("input_digest", DIGESTS, digests, "digest mismatch", "input")],
            "mutations": [],
        })
        print("digest mismatch")
        return 1

    doc = json.loads(cases_raw.decode("utf-8"))
    expected_lines = expected_path.read_text(encoding="utf-8").splitlines()
    if validate_contract(doc, expected_lines):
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
            "runner_kind": "c-cycle",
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

    with tempfile.TemporaryDirectory(prefix="c cycle ") as tmp:
        tmp_path = Path(tmp)
        trace = tmp_path / "pc_trace.exe"
        api = tmp_path / "test_pixel_cycle.exe"
        last_err = ""
        for compiler in compilers:
            proc, _cmd = compile_bin(compiler, core_sources(CONTRACT_DIR / "pixel_cycle.c") + [HERE / "pc_trace.c"], trace)
            if proc.returncode == 0 and trace.is_file():
                proc2, _cmd2 = compile_bin(
                    compiler,
                    core_sources(CONTRACT_DIR / "pixel_cycle.c") + [HERE / "test_pixel_cycle.c"],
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
                    "code": ran.returncode, "stderr": ran.stderr[-300:], "stdout": ran.stdout[-400:]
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
                    cases.append(record("shared_protocol", 261, 261, "58 cases 261 steps", "shared"))
                    offset = 0
                    for case in doc["cases"]:
                        count = len(case["lines"])
                        chunk_exp = expected_lines[offset:offset + count]
                        chunk_got = got[offset:offset + count]
                        ok = chunk_got == chunk_exp
                        cases.append(record(
                            case["id"],
                            chunk_exp[-1] if chunk_exp else None,
                            chunk_got[-1] if chunk_got else None,
                            "case lines %d" % count,
                            "shared",
                            "pass" if ok else "fail",
                        ))
                        if not ok:
                            failed += 1
                        offset += count
                    crlf = protocol_input(doc).replace("\n", "\r\n")
                    try:
                        crlf_run = run_cmd([str(trace)], stdin=crlf, timeout=TIMEOUT)
                    except subprocess.TimeoutExpired:
                        crlf_run = None
                    crlf_ok = crlf_run is not None and crlf_run.returncode == 0 and crlf_run.stdout.splitlines() == expected_lines
                    cases.append(record(
                        "shared_protocol_crlf",
                        261,
                        None if crlf_run is None else len(crlf_run.stdout.splitlines()),
                        "CRLF replay",
                        "shared",
                        "pass" if crlf_ok else "fail",
                    ))
                    if not crlf_ok:
                        failed += 1

            api_run = run_cmd([str(api)], timeout=TIMEOUT)
            api_pass = len({line[5:] for line in api_run.stdout.splitlines() if line.startswith("PASS ")})
            api_fail = api_run.stdout.count("FAIL ") + api_run.stderr.count("FAIL ")
            api_ok = api_run.returncode == 0 and api_fail == 0 and api_pass >= 60
            cases.append(record("api_selftest", {"pass": ">=60", "fail": 0},
                                {"code": api_run.returncode, "pass": api_pass, "fail": api_fail,
                                 "stdout": api_run.stdout[-500:]},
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

            source = (CONTRACT_DIR / "pixel_cycle.c").read_text(encoding="utf-8")
            for name, old, new, kind in MUTATIONS:
                if old not in source:
                    mutations.append({"id": name, "status": "fail", "reason": "anchor missing", "assertion": kind})
                    failed += 1
                    continue
                mut_dir = tmp_path / name
                mut_dir.mkdir()
                (mut_dir / "pixel_cycle.c").write_text(source.replace(old, new, 1), encoding="utf-8")
                (mut_dir / "check.c").write_text(CHECKER, encoding="utf-8")
                orig_bin = mut_dir / "orig.exe"
                mut_bin = mut_dir / "mut.exe"
                built_orig, _ = compile_bin(compiler_used, core_sources(CONTRACT_DIR / "pixel_cycle.c") + [mut_dir / "check.c"], orig_bin)
                if built_orig.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": built_orig.stderr[-300:], "assertion": kind})
                    failed += 1
                    continue
                orig_run = run_cmd([str(orig_bin), kind], timeout=TIMEOUT)
                if orig_run.returncode != 0:
                    mutations.append({"id": name, "status": "fail", "reason": "original assertion failed", "assertion": kind})
                    failed += 1
                    continue
                built_mut, _ = compile_bin(compiler_used, core_sources(mut_dir / "pixel_cycle.c") + [mut_dir / "check.c"], mut_bin)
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
        "runner_kind": "c-cycle",
        "seed": None,
        "cases": cases,
        "summary": {
            "shared_cases": 58,
            "shared_steps": 261,
            "passed": passed,
            "failed": failed,
            "blocked": blocked,
            "not_run": not_run,
            "fallback_allowed": False,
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
