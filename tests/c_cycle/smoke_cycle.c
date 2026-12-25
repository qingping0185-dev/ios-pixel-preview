/* Portable userspace test. No firmware, device addresses or I/O.
 * Each nonzero return identifies the first failing check. */
#include "pixel_cycle.h"

static pc_context ctx;
static conditions target;
static unsigned calls, nested_calls, attempts;

static void noop(void *arg) { (void)arg; }
static px_status read_map(void *p, px_view *out) { return px_read(p, out); }
static px_reply at(void *p, uint64_t b, uint64_t n, uint64_t k) { return px_at(p, b, n, k); }
static px_reply high(void *p, uint64_t limit, uint64_t n, uint64_t k, const px_range *x, size_t cnt)
{
    return px_max(p, limit, n, k, x, cnt);
}
static px_reply release(void *p, uint64_t b, uint64_t n, uint64_t k, px_handle h)
{
    ++attempts;
    return px_release(p, b, n, k, h);
}

static int unexpected(void) { ++nested_calls; return 0; }
static int reenter(void)
{
    pc_result inner;
    ++calls;
    return pc_run(&ctx, &target, 1, 0, unexpected, &inner) == PC_REENTRANT
        && ctx.busy && inner.status == PC_REENTRANT && inner.count == 1
        && inner.events[0].phase == PC_REENTER && !inner.marker_calls
        && !inner.returned_to_mock && !inner.allow_pack && !inner.fallback_allowed;
}
static int replace(void)
{
    ++calls;
    return pw_close(&ctx.lease) == PW_CLOSED && pw_acquire(&ctx.lease, 12, 14, 1) == PW_ACQUIRED;
}
static int fail(void) { ++calls; return 0; }

static int finished(const pc_result *r, pc_status status, pw_state state, unsigned markers)
{
    return !ctx.busy && r->status == status && r->snapshot.state == state
        && r->marker_calls == markers && r->returned_to_mock == markers
        && !r->allow_pack && !r->fallback_allowed;
}

int main(void)
{
    px_session session;
    px_guard guard = {&session, noop, noop};
    px_range banks[] = {{40960, 65536}, {65536, 73728}};
    pw_ops ops = {&session, read_map, at, high, release};
    pw_policy policy = {.align_pages=1, .min_pages=2, .max_pages=2, .ceiling=73728,
                        .low_pages=2, .low_limit=73727};
    span memory[] = {{8, 16}, {16, 18}};
    pc_result r;
    px_view actual;
    target.board = SYNTHETIC;
    target.entry = target.returns = target.output = 1;
    target.memory = memory;
    target.count = 2;
    target.requested = (span){10, 12};
    target.reserved = (span){8, 10};
    target.payload = (span){12, 14};
    if (px_init(&session, 1, banks, 2, guard) != PX_OK) return 31;
    if (pw_init(&ctx.lease, &policy, &ops) != PW_READY) return 32;
    if (pc_run(&ctx, &target, 1, 1, reenter, &r) != PC_MOCK_MARKER
        || !finished(&r, PC_MOCK_MARKER, PW_HELD, 1) || calls != 1 || nested_calls
        || attempts || r.snapshot.key != 3 || r.snapshot.count != 2) return 33;

    /* A real board descriptor must never dispatch this callback. */
    target.board = CAIMAN_MP;
    if (pc_run(&ctx, &target, 1, 0, unexpected, &r) != PC_UNKNOWN_TARGET
        || !finished(&r, PC_UNKNOWN_TARGET, PW_HELD, 0) || nested_calls
        || attempts || r.snapshot.key != 3) return 34;
    target.board = SYNTHETIC;

    /* Preserve the replacement even though its physical ranges compare equal. */
    if (pc_run(&ctx, &target, 1, 0, replace, &r) != PC_OWNERSHIP_UNKNOWN
        || !finished(&r, PC_OWNERSHIP_UNKNOWN, PW_HELD, 1) || calls != 2
        || attempts != 2 || r.snapshot.key != 7 || r.snapshot.count != 2
        || r.snapshot.pending[0].base != 40960 || r.snapshot.pending[1].base != 65536
        || pw_check(&ctx.lease) != PW_VALID) return 35;
    if (pc_run(&ctx, &target, 1, 1, fail, &r) != PC_MARKER_FAILED
        || !finished(&r, PC_MARKER_FAILED, PW_IDLE, 1) || calls != 3
        || attempts != 4 || r.snapshot.key != 9 || r.snapshot.count) return 36;
    if (px_read(&session, &actual) != PX_OK || actual.key != 9 || actual.count != 2) return 37;
    for (size_t i = 0; i < 2; ++i) {
        if (actual.free[i].lo != banks[i].lo || actual.free[i].hi != banks[i].hi) return 38;
    }
    return 0;
}
