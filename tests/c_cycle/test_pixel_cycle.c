/* Native API tests for the C loader cycle. */
#include "pixel_cycle.h"

#include <stdio.h>
#include <string.h>

static int g_pass;
static int g_fail;

static void nop(void *arg)
{
    (void)arg;
}

static px_guard nop_guard(void)
{
    px_guard guard;
    guard.arg = 0;
    guard.enter = nop;
    guard.leave = nop;
    return guard;
}

typedef struct {
    px_session *session;
    unsigned calls;
} probe;

static px_status probe_read(void *arg, px_view *out)
{
    probe *p = (probe *)arg;
    p->calls++;
    return px_read(p->session, out);
}

static px_reply probe_at(void *arg, uint64_t base, uint64_t pages, uint64_t key)
{
    probe *p = (probe *)arg;
    p->calls++;
    return px_at(p->session, base, pages, key);
}

static px_reply probe_max(void *arg, uint64_t limit, uint64_t pages, uint64_t key,
                          const px_range *exclude, size_t count)
{
    probe *p = (probe *)arg;
    p->calls++;
    return px_max(p->session, limit, pages, key, exclude, count);
}

static px_reply probe_release(void *arg, uint64_t base, uint64_t pages, uint64_t key, px_handle handle)
{
    probe *p = (probe *)arg;
    p->calls++;
    return px_release(p->session, base, pages, key, handle);
}

static pw_ops bind_ops(probe *p)
{
    pw_ops ops;
    ops.arg = p;
    ops.read = probe_read;
    ops.at = probe_at;
    ops.max = probe_max;
    ops.release = probe_release;
    return ops;
}

static pw_policy std_policy(void)
{
    pw_policy policy;
    memset(&policy, 0, sizeof(policy));
    policy.align_pages = 1;
    policy.min_pages = 2;
    policy.max_pages = 2;
    policy.ceiling = 73728;
    policy.low_pages = 2;
    policy.low_limit = 73727;
    return policy;
}

static span make_span(page_t start, page_t end)
{
    span item;
    item.start = start;
    item.end = end;
    return item;
}

static conditions good_target(span *memory)
{
    conditions target;
    memory[0] = make_span(8, 16);
    memory[1] = make_span(16, 18);
    memset(&target, 0, sizeof(target));
    target.board = SYNTHETIC;
    target.entry = 1;
    target.returns = 1;
    target.writes = 0;
    target.output = 1;
    target.memory = memory;
    target.count = 2;
    target.requested = make_span(10, 12);
    target.reserved = make_span(8, 10);
    target.payload = make_span(12, 14);
    return target;
}

static int marker_ok(void)
{
    return 1;
}

static int marker_fail(void)
{
    return 0;
}

static int marker_two(void)
{
    return 2;
}

static pc_context *g_ctx;
static conditions *g_target;

static int marker_reenter(void)
{
    pc_result nested;
    pc_run(g_ctx, g_target, 1, 0, marker_ok, &nested);
    return nested.status == PC_REENTRANT ? 1 : 0;
}

static int marker_drop(void)
{
    return pw_close(&g_ctx->lease) == PW_CLOSED ? 1 : 0;
}

static int marker_replace(void)
{
    if (pw_close(&g_ctx->lease) != PW_CLOSED) {
        return 0;
    }
    return pw_acquire(&g_ctx->lease, g_target->payload.start, g_target->payload.end, 1) == PW_ACQUIRED
        ? 1 : 0;
}

static int setup_banks(px_session *session, probe *p, pc_context *ctx, pw_policy policy,
                       const px_range *banks, size_t count, uint64_t tag)
{
    pw_ops ops;
    memset(p, 0, sizeof(*p));
    memset(ctx, 0, sizeof(*ctx));
    p->session = session;
    if (count == 0) {
        if (px_init(session, tag, 0, 0, nop_guard()) != PX_BLOCKED) {
            return 0;
        }
    } else if (px_init(session, tag, banks, count, nop_guard()) != PX_OK) {
        return 0;
    }
    ops = bind_ops(p);
    return pw_init(&ctx->lease, &policy, &ops) == PW_READY;
}

static int setup(px_session *session, probe *p, pc_context *ctx)
{
    px_range banks[2];
    banks[0].lo = 40960;
    banks[0].hi = 65536;
    banks[1].lo = 65536;
    banks[1].hi = 73728;
    return setup_banks(session, p, ctx, std_policy(), banks, 2, 7);
}

static void expect(const char *name, int cond)
{
    if (cond) {
        printf("PASS %s\n", name);
        g_pass++;
    } else {
        printf("FAIL %s\n", name);
        g_fail++;
    }
}

static int unused_zero(const pc_result *out)
{
    size_t i;
    if (out->snapshot.count < 2
        && (out->snapshot.pending[1].base != 0 || out->snapshot.pending[1].pages != 0)) {
        return 0;
    }
    for (i = out->count; i < PC_MAX_EVENTS; i++) {
        if (out->events[i].phase != PC_REENTER || out->events[i].status != PC_OK) {
            return 0;
        }
    }
    return out->allow_pack == 0 && out->fallback_allowed == 0;
}

int main(void)
{
    px_session session;
    pc_context ctx;
    probe p;
    span memory[66];
    conditions target;
    pc_result out;
    pc_result nested;
    pw_policy policy;
    pw_ops ops;
    px_range banks[2];
    px_range one;
    px_view view;
    unsigned i;
    unsigned before;

    memset(&out, 0x5a, sizeof(out));
    memset(&ctx, 0, sizeof(ctx));
    target = good_target(memory);
    expect("null_out", pc_run(&ctx, &target, 1, 0, marker_ok, 0) == PC_INVALID_REQUEST);
    expect("null_ctx", pc_run(0, &target, 1, 0, marker_ok, &out) == PC_INVALID_REQUEST
           && out.status == PC_INVALID_REQUEST && unused_zero(&out));
    expect("null_target", pc_run(&ctx, 0, 1, 0, marker_ok, &out) == PC_INVALID_REQUEST);
    expect("uninit_lease", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_INVALID_REQUEST);

    expect("run_good_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    expect("good_cleanup", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER
           && out.marker_calls == 1 && out.returned_to_mock == 1
           && out.snapshot.state == PW_IDLE && out.count == 6 && unused_zero(&out));

    expect("keep_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    expect("keep_retain", pc_run(&ctx, &target, 1, 1, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_HELD && out.events[5].phase == PC_RETAIN);
    expect("keep_reuse", pc_run(&ctx, &target, 1, 1, marker_ok, &out) == PC_MOCK_MARKER
           && out.events[1].status == PC_REUSED && out.snapshot.state == PW_HELD);
    expect("keep_then_close", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_IDLE);

    expect("precheck_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    expect("gen0_keeps", pc_run(&ctx, &target, 0, 0, marker_ok, &out) == PC_INVALID_REQUEST
           && out.snapshot.state == PW_HELD && out.marker_calls == 0);
    expect("keep2_keeps", pc_run(&ctx, &target, 1, 2, marker_ok, &out) == PC_INVALID_REQUEST
           && out.snapshot.state == PW_HELD);
    target.board = CAIMAN_MP;
    expect("board_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_UNKNOWN_TARGET
           && out.snapshot.state == PW_HELD && out.marker_calls == 0);
    target = good_target(memory);
    target.board = UNKNOWN_BOARD;
    expect("other_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_UNKNOWN_TARGET
           && out.snapshot.state == PW_HELD);
    target = good_target(memory);
    target.entry = 0;
    expect("entry0_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_ENTRY
           && out.snapshot.state == PW_HELD);
    target.entry = -1;
    expect("entry_neg_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_ENTRY
           && out.snapshot.state == PW_HELD);
    target = good_target(memory);
    target.returns = 0;
    expect("returns0_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_RETURN_UNKNOWN
           && out.snapshot.state == PW_HELD);
    target.returns = -3;
    expect("returns_neg_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_RETURN_UNKNOWN);
    target = good_target(memory);
    target.writes = 1;
    expect("writes1_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_STORAGE_NOT_CLEARED
           && out.snapshot.state == PW_HELD);
    target.writes = -1;
    expect("writes_neg_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_STORAGE_NOT_CLEARED);
    target = good_target(memory);
    target.output = 0;
    expect("output0_keeps", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_OUTPUT
           && out.snapshot.state == PW_HELD);
    target = good_target(memory);
    expect("absent_marker_keeps", pc_run(&ctx, &target, 1, 0, 0, &out) == PC_NO_OUTPUT
           && out.snapshot.state == PW_HELD && out.marker_calls == 0);

    target = good_target(memory);
    target.memory = 0;
    target.count = 0;
    expect("empty_map", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP
           && out.snapshot.state == PW_HELD);
    target = good_target(memory);
    memory[0] = make_span(8, 17);
    memory[1] = make_span(16, 18);
    expect("overlap_map", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);
    target = good_target(memory);
    target.reserved = make_span(10, 11);
    expect("reserved_overlap", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);
    target = good_target(memory);
    target.payload = make_span(11, 14);
    expect("payload_overlap", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);
    target = good_target(memory);
    target.requested = make_span(10, UINT64_C(1) << 52);
    expect("end_limit", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);
    target = good_target(memory);
    target.payload = make_span(12, 12);
    expect("empty_payload", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);

    target = good_target(memory);
    for (i = 0; i < 64; i++) {
        memory[i] = make_span(8 + i, 9 + i);
    }
    target.memory = memory;
    target.count = 64;
    target.requested = make_span(10, 11);
    target.reserved = make_span(8, 9);
    target.payload = make_span(20, 21);
    expect("map_64_setup", setup(&session, &p, &ctx));
    expect("map_64_not_nomap", pc_run(&ctx, &target, 1, 0, marker_ok, &out) != PC_NO_MAP);
    target.count = 65;
    memory[64] = make_span(80, 81);
    expect("map_65_reject", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_MAP);

    target = good_target(memory);
    memory[0] = make_span(8, 12);
    memory[1] = make_span(12, 18);
    expect("adjacent_map_setup", setup(&session, &p, &ctx));
    expect("adjacent_map", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER);

    expect("short_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    target.requested = make_span(10, 11);
    expect("short_mismatch", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_WINDOW_MISMATCH
           && out.snapshot.state == PW_IDLE && out.marker_calls == 0);

    expect("nolow_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    target.count = 1;
    expect("nolow_mismatch", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_WINDOW_MISMATCH
           && out.marker_calls == 0);

    expect("lowres_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    target.reserved = make_span(16, 18);
    expect("lowres_mismatch", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_WINDOW_MISMATCH);

    expect("fail_marker_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    expect("marker_fail_cleans", pc_run(&ctx, &target, 1, 0, marker_fail, &out) == PC_MARKER_FAILED
           && out.marker_calls == 1 && out.returned_to_mock == 1 && out.snapshot.state == PW_IDLE);
    expect("marker_two_setup", setup(&session, &p, &ctx));
    expect("marker_non1", pc_run(&ctx, &target, 1, 1, marker_two, &out) == PC_MARKER_FAILED
           && out.snapshot.state == PW_IDLE);

    expect("reenter_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    g_ctx = &ctx;
    g_target = &target;
    expect("reenter_outer", pc_run(&ctx, &target, 1, 1, marker_reenter, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_HELD && ctx.busy == 0);
    ctx.busy = 1;
    expect("busy_reenter", pc_run(&ctx, &target, 1, 0, marker_ok, &nested) == PC_REENTRANT
           && nested.events[0].phase == PC_REENTER && ctx.busy == 1
           && nested.snapshot.state == PW_HELD);
    ctx.busy = 0;
    expect("after_reenter_close", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_IDLE);

    expect("drop_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    g_ctx = &ctx;
    expect("drop_unknown", pc_run(&ctx, &target, 1, 0, marker_drop, &out) == PC_OWNERSHIP_UNKNOWN
           && out.snapshot.state == PW_IDLE && out.marker_calls == 1
           && out.events[4].status == PC_IDLE);

    expect("replace_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    g_ctx = &ctx;
    g_target = &target;
    expect("replace_keeps_new", pc_run(&ctx, &target, 1, 0, marker_replace, &out) == PC_OWNERSHIP_UNKNOWN
           && out.snapshot.state == PW_HELD && out.marker_calls == 1);

    expect("quarantine_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    px_read(&session, &view);
    px_at(&session, 57344, 1, view.key);
    expect("taken_acquire_unknown", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_OWNERSHIP_UNKNOWN
           && out.snapshot.state == PW_QUARANTINED);
    before = p.calls;
    expect("quarantine_no_service", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_QUARANTINED
           && out.events[0].phase == PC_QUARANTINE && p.calls == before);

    expect("blocked_setup", setup_banks(&session, &p, &ctx, std_policy(), 0, 0, 3));
    target = good_target(memory);
    expect("blocked_acquire", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_BLOCKED
           && out.marker_calls == 0);

    one.lo = 57344;
    one.hi = 65536;
    policy = std_policy();
    policy.low_pages = 0;
    policy.low_limit = 0;
    expect("mismatch_bank_setup", setup_banks(&session, &p, &ctx, policy, &one, 1, 4));
    target = good_target(memory);
    expect("window_mismatch_cleans", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_WINDOW_MISMATCH
           && out.snapshot.state == PW_IDLE && out.marker_calls == 0);

    banks[0].lo = 0;
    banks[0].hi = 16384;
    banks[1].lo = 65536;
    banks[1].hi = 73728;
    expect("zero_setup", setup_banks(&session, &p, &ctx, std_policy(), banks, 2, 5));
    target = good_target(memory);
    memory[0] = make_span(0, 4);
    memory[1] = make_span(16, 18);
    target.requested = make_span(0, 2);
    expect("zero_base_run", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_IDLE);

    expect("move_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    target.payload = make_span(13, 15);
    expect("move_payload", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_IDLE);

    expect("renew_setup", setup(&session, &p, &ctx));
    target = good_target(memory);
    pc_run(&ctx, &target, 1, 1, marker_ok, &out);
    expect("renew_generation", pc_run(&ctx, &target, 2, 1, marker_ok, &out) == PC_MOCK_MARKER
           && out.snapshot.state == PW_HELD && out.snapshot.key == 7);

    one.lo = 40960;
    one.hi = 65536;
    policy = std_policy();
    policy.ceiling = 65536;
    policy.low_pages = 0;
    policy.low_limit = 0;
    expect("main_only_setup", setup_banks(&session, &p, &ctx, policy, &one, 1, 6));
    target = good_target(memory);
    expect("main_only_run", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_MOCK_MARKER);

    expect("low_unavail_setup", setup(&session, &p, &ctx));
    ctx.lease.policy.low_limit = 0;
    target = good_target(memory);
    expect("low_unavailable", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_LOW_UNAVAILABLE
           && out.snapshot.state == PW_IDLE && out.marker_calls == 0);

    one.lo = 40960;
    one.hi = 45056;
    policy = std_policy();
    policy.low_pages = 0;
    policy.low_limit = 0;
    expect("small_setup", setup_banks(&session, &p, &ctx, policy, &one, 1, 8));
    target = good_target(memory);
    expect("no_window", pc_run(&ctx, &target, 1, 0, marker_ok, &out) == PC_NO_WINDOW);

    expect("flags_always_zero", out.allow_pack == 0 && out.fallback_allowed == 0);
    expect("busy_cleared", ctx.busy == 0);
    expect("output_status_sync", out.status == PC_NO_WINDOW);
    expect("unused_events_zero", unused_zero(&out));

    (void)ops;
    printf("api_pass=%d api_fail=%d\n", g_pass, g_fail);
    return g_fail == 0 && g_pass >= 60 ? 0 : 1;
}
