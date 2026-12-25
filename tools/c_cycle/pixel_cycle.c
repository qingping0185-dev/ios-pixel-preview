/* Host-only C11 loader cycle. No heap, I/O, OS calls, or mutable globals. */
#include "pixel_cycle.h"

#define PC_PAGE_LIMIT (UINT64_C(1) << 52)

static int pc_lease_ready(const pw_lease *lease)
{
    return lease != 0 && lease->ops.read != 0 && lease->ops.at != 0
        && lease->ops.max != 0 && lease->ops.release != 0;
}

static void pc_zero_view(pw_view *view)
{
    view->state = PW_IDLE;
    view->key = 0;
    view->count = 0;
    view->pending[0].base = 0;
    view->pending[0].pages = 0;
    view->pending[1].base = 0;
    view->pending[1].pages = 0;
}

static void pc_clear_out(pc_result *out)
{
    size_t i;
    out->status = PC_INVALID_REQUEST;
    out->marker_calls = 0;
    out->returned_to_mock = 0;
    out->allow_pack = 0;
    out->fallback_allowed = 0;
    pc_zero_view(&out->snapshot);
    out->count = 0;
    for (i = 0; i < PC_MAX_EVENTS; i++) {
        out->events[i].phase = PC_REENTER;
        out->events[i].status = PC_OK;
    }
}

static void pc_add_event(pc_result *out, pc_phase phase, pc_status status)
{
    if (out->count < PC_MAX_EVENTS) {
        out->events[out->count].phase = phase;
        out->events[out->count].status = status;
        out->count++;
    }
}

static pc_status pc_from_pw(pw_status status)
{
    switch (status) {
    case PW_READY: return PC_OK;
    case PW_ACQUIRED: return PC_ACQUIRED;
    case PW_REUSED: return PC_REUSED;
    case PW_VALID: return PC_VALID;
    case PW_CLOSED: return PC_CLOSED;
    case PW_EMPTY: return PC_IDLE;
    case PW_INVALID_REQUEST: return PC_INVALID_REQUEST;
    case PW_INVALID_POLICY: return PC_INVALID_POLICY;
    case PW_BLOCKED: return PC_BLOCKED;
    case PW_NO_WINDOW: return PC_NO_WINDOW;
    case PW_MAIN_UNAVAILABLE: return PC_MAIN_UNAVAILABLE;
    case PW_LOW_UNAVAILABLE: return PC_LOW_UNAVAILABLE;
    case PW_RETRY_LIMIT: return PC_RETRY_LIMIT;
    case PW_CLEANUP_FAILED: return PC_CLEANUP_FAILED;
    case PW_ROLLBACK_FAILED: return PC_ROLLBACK_FAILED;
    case PW_OWNERSHIP_UNKNOWN: return PC_OWNERSHIP_UNKNOWN;
    case PW_ISOLATED: return PC_QUARANTINED;
    case PW_SERVICE_ERROR: return PC_SERVICE_ERROR;
    case PW_FULL: return PC_FULL;
    case PW_EXHAUSTED: return PC_EXHAUSTED;
    default: return PC_SERVICE_ERROR;
    }
}

static int pc_span_ok(span item)
{
    return item.start < item.end && item.end < PC_PAGE_LIMIT;
}

static int pc_separate(span a, span b)
{
    return a.end <= b.start || b.end <= a.start;
}

static int pc_map_ok(const conditions *target)
{
    unsigned i;
    unsigned j;
    unsigned matches = 0;
    if (target->memory == 0 || target->count == 0 || target->count > 64u) {
        return 0;
    }
    if (!pc_span_ok(target->requested) || !pc_span_ok(target->reserved)
        || !pc_span_ok(target->payload)) {
        return 0;
    }
    if (!pc_separate(target->requested, target->reserved)
        || !pc_separate(target->requested, target->payload)
        || !pc_separate(target->reserved, target->payload)) {
        return 0;
    }
    for (i = 0; i < target->count; i++) {
        span item = target->memory[i];
        if (!pc_span_ok(item)) {
            return 0;
        }
        for (j = 0; j < i; j++) {
            if (!pc_separate(target->memory[j], item)) {
                return 0;
            }
        }
        if (item.start <= target->requested.start && target->requested.end <= item.end) {
            matches++;
        }
    }
    return matches == 1u;
}

static pc_status pc_precheck(const conditions *target, uint64_t generation, unsigned keep,
                             int (*marker)(void))
{
    if (generation == 0 || (keep != 0u && keep != 1u)) {
        return PC_INVALID_REQUEST;
    }
    if (target->board != SYNTHETIC) {
        return PC_UNKNOWN_TARGET;
    }
    if (target->entry != 1) {
        return PC_NO_ENTRY;
    }
    if (target->returns != 1) {
        return PC_RETURN_UNKNOWN;
    }
    if (target->writes != 0) {
        return PC_STORAGE_NOT_CLEARED;
    }
    if (!pc_map_ok(target)) {
        return PC_NO_MAP;
    }
    if (target->output != 1 || marker == 0) {
        return PC_NO_OUTPUT;
    }
    return PC_OK;
}

static int pc_pages_of(uint64_t base, uint64_t pages, span *out)
{
    uint64_t start;
    uint64_t end;
    if (pages == 0 || (base % PX_PAGE) != 0) {
        return 0;
    }
    start = base / PX_PAGE;
    if (start > UINT64_C(0xFFFFFFFFFFFFFFFF) - pages) {
        return 0;
    }
    end = start + pages;
    if (!(start < end && end < PC_PAGE_LIMIT)) {
        return 0;
    }
    out->start = start;
    out->end = end;
    return 1;
}

static int pc_in_memory(span item, const conditions *target)
{
    unsigned i;
    for (i = 0; i < target->count; i++) {
        if (target->memory[i].start <= item.start && item.end <= target->memory[i].end) {
            return 1;
        }
    }
    return 0;
}

static int pc_regions_ok(const conditions *target, const pw_view *snap)
{
    span main_pages;
    span low_pages;
    if (snap->state != PW_HELD || snap->count == 0) {
        return 0;
    }
    if (!pc_pages_of(snap->pending[0].base, snap->pending[0].pages, &main_pages)) {
        return 0;
    }
    if (main_pages.start != target->requested.start || main_pages.end != target->requested.end) {
        return 0;
    }
    if (snap->count == 1) {
        return 1;
    }
    if (snap->count != 2) {
        return 0;
    }
    if (!pc_pages_of(snap->pending[1].base, snap->pending[1].pages, &low_pages)) {
        return 0;
    }
    if (!pc_in_memory(low_pages, target)) {
        return 0;
    }
    if (!pc_separate(low_pages, target->requested) || !pc_separate(low_pages, target->payload)
        || !pc_separate(low_pages, target->reserved)) {
        return 0;
    }
    return 1;
}

static int pc_same_view(const pw_view *a, const pw_view *b)
{
    size_t i;
    if (a->state != b->state || a->key != b->key || a->count != b->count) {
        return 0;
    }
    for (i = 0; i < a->count; i++) {
        if (a->pending[i].base != b->pending[i].base || a->pending[i].pages != b->pending[i].pages) {
            return 0;
        }
    }
    return 1;
}

static int pc_take_snapshot(const pw_lease *lease, pw_view *view)
{
    if (pw_snapshot(lease, view) != PW_READY) {
        pc_zero_view(view);
        return 0;
    }
    return 1;
}

static pc_status pc_finish(pc_context *ctx, pc_result *out, pc_status status)
{
    pc_take_snapshot(&ctx->lease, &out->snapshot);
    out->status = status;
    out->allow_pack = 0;
    out->fallback_allowed = 0;
    ctx->busy = 0;
    return status;
}

static pc_status pc_cleanup(pc_context *ctx, pc_result *out, pc_status diagnostic_status,
                            unsigned calls, unsigned returned)
{
    pw_status closed = pw_close(&ctx->lease);
    pc_status mapped = pc_from_pw(closed);
    pc_add_event(out, PC_CLEANUP, mapped);
    out->marker_calls = calls;
    out->returned_to_mock = returned;
    if (mapped == PC_CLEANUP_FAILED || mapped == PC_OWNERSHIP_UNKNOWN || mapped == PC_QUARANTINED) {
        return pc_finish(ctx, out, mapped);
    }
    if (mapped != PC_CLOSED) {
        return pc_finish(ctx, out, PC_CLEANUP_FAILED);
    }
    return pc_finish(ctx, out, diagnostic_status);
}

pc_status pc_run(pc_context *ctx, const conditions *target, uint64_t generation,
                 unsigned keep, int (*marker)(void), pc_result *out)
{
    pw_view before;
    pw_view original;
    pw_view after;
    pw_status acquired;
    pw_status checked;
    pc_status pre;
    pc_status acquire_status;
    pc_status check_status;
    pc_status simulate_status;
    diagnostic diag;
    unsigned calls = 0;
    unsigned returned = 0;

    if (out == 0) {
        return PC_INVALID_REQUEST;
    }
    pc_clear_out(out);
    if (ctx == 0 || target == 0 || !pc_lease_ready(&ctx->lease)) {
        out->status = PC_INVALID_REQUEST;
        return PC_INVALID_REQUEST;
    }
    if (ctx->busy) {
        pc_take_snapshot(&ctx->lease, &out->snapshot);
        pc_add_event(out, PC_REENTER, PC_REENTRANT);
        out->status = PC_REENTRANT;
        return PC_REENTRANT;
    }
    ctx->busy = 1;
    pc_take_snapshot(&ctx->lease, &before);
    if (before.state == PW_QUARANTINED) {
        pc_add_event(out, PC_QUARANTINE, PC_QUARANTINED);
        return pc_finish(ctx, out, PC_QUARANTINED);
    }

    pre = pc_precheck(target, generation, keep, marker);
    if (pre != PC_OK) {
        pc_add_event(out, PC_PRECHECK, pre);
        return pc_finish(ctx, out, pre);
    }
    pc_add_event(out, PC_PRECHECK, PC_OK);

    acquired = pw_acquire(&ctx->lease, target->payload.start, target->payload.end, generation);
    acquire_status = pc_from_pw(acquired);
    pc_take_snapshot(&ctx->lease, &after);
    pc_add_event(out, PC_ACQUIRE, acquire_status);
    if (acquired != PW_ACQUIRED && acquired != PW_REUSED) {
        if (after.state == PW_HELD && !pc_same_view(&after, &before)) {
            return pc_cleanup(ctx, out, PC_OWNERSHIP_UNKNOWN, 0, 0);
        }
        return pc_finish(ctx, out, acquire_status);
    }
    if (after.state != PW_HELD || after.key == 0) {
        pc_add_event(out, PC_ACQUIRE, PC_OWNERSHIP_UNKNOWN);
        return pc_cleanup(ctx, out, PC_OWNERSHIP_UNKNOWN, 0, 0);
    }
    if (!pc_regions_ok(target, &after)) {
        pc_add_event(out, PC_REGIONS, PC_WINDOW_MISMATCH);
        return pc_cleanup(ctx, out, PC_WINDOW_MISMATCH, 0, 0);
    }
    original = after;
    pc_add_event(out, PC_REGIONS, PC_OK);

    diag = ios_pixel_diagnose(target, marker);
    calls = diag.marker_calls;
    returned = diag.returned_to_mock;
    if (diag.status == MOCK_MARKER) {
        simulate_status = PC_MOCK_MARKER;
    } else if (diag.status == MARKER_FAILED) {
        simulate_status = PC_MARKER_FAILED;
    } else if (diag.status == NO_OUTPUT) {
        simulate_status = PC_NO_OUTPUT;
    } else if (diag.status == UNKNOWN_TARGET) {
        simulate_status = PC_UNKNOWN_TARGET;
    } else if (diag.status == NO_ENTRY) {
        simulate_status = PC_NO_ENTRY;
    } else if (diag.status == RETURN_UNKNOWN) {
        simulate_status = PC_RETURN_UNKNOWN;
    } else if (diag.status == STORAGE_NOT_CLEARED) {
        simulate_status = PC_STORAGE_NOT_CLEARED;
    } else if (diag.status == NO_MAP) {
        simulate_status = PC_NO_MAP;
    } else {
        simulate_status = PC_BLOCKED;
    }
    pc_add_event(out, PC_SIMULATE, simulate_status);

    checked = pw_check(&ctx->lease);
    check_status = pc_from_pw(checked);
    pc_take_snapshot(&ctx->lease, &after);
    pc_add_event(out, PC_CHECK, check_status);

    if (!pc_same_view(&after, &original)) {
        pc_status own = PC_OWNERSHIP_UNKNOWN;
        if (after.state == PW_QUARANTINED && check_status == PC_QUARANTINED) {
            own = PC_QUARANTINED;
        }
        pc_add_event(out, PC_OWNERSHIP, own);
        out->marker_calls = calls;
        out->returned_to_mock = returned;
        return pc_finish(ctx, out, own);
    }
    if (checked != PW_VALID || !pc_same_view(&after, &original)) {
        pc_add_event(out, PC_OWNERSHIP, PC_OWNERSHIP_UNKNOWN);
        return pc_cleanup(ctx, out, PC_OWNERSHIP_UNKNOWN, calls, returned);
    }

    if (simulate_status == PC_MOCK_MARKER && keep == 1u && checked == PW_VALID) {
        pc_add_event(out, PC_RETAIN, PC_HELD);
        out->marker_calls = calls;
        out->returned_to_mock = returned;
        return pc_finish(ctx, out, PC_MOCK_MARKER);
    }
    return pc_cleanup(ctx, out, simulate_status, calls, returned);
}
