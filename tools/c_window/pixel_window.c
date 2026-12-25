/* Host-only C11 dual-window lease. No heap, I/O, or real addresses. */
#include "pixel_window.h"

#define PW_U64_MAX UINT64_C(0xFFFFFFFFFFFFFFFF)
#define PW_PAGE_LIMIT (UINT64_C(1) << 52)
#define PW_MAX_CUTS PX_CUTS

static int pw_add_ok(uint64_t a, uint64_t b, uint64_t *out)
{
    if (a > PW_U64_MAX - b) {
        return 0;
    }
    *out = a + b;
    return 1;
}

static int pw_mul_pages(uint64_t pages, uint64_t *size)
{
    if (pages == 0 || pages > PW_U64_MAX / PX_PAGE) {
        return 0;
    }
    *size = pages * PX_PAGE;
    return 1;
}

static int pw_span_end(uint64_t base, uint64_t pages, uint64_t *end)
{
    uint64_t size;
    if (!pw_mul_pages(pages, &size)) {
        return 0;
    }
    return pw_add_ok(base, size, end);
}

static int pw_power_of_two(uint64_t value)
{
    return value != 0 && (value & (value - 1u)) == 0;
}

static int pw_handle_live(px_handle handle)
{
    return handle.session != 0 && handle.serial != 0;
}

static void pw_zero_handle(px_handle *handle)
{
    handle->session = 0;
    handle->serial = 0;
}

static void pw_zero_span(pw_span *span)
{
    span->base = 0;
    span->pages = 0;
}

static int pw_ops_ready(const pw_ops *ops)
{
    return ops != 0 && ops->read != 0 && ops->at != 0 && ops->max != 0 && ops->release != 0;
}

static int pw_initialized(const pw_lease *lease)
{
    return lease != 0 && pw_ops_ready(&lease->ops);
}

static int pw_low_enabled(const pw_policy *policy)
{
    return !(policy->low_pages == 0 && policy->low_limit == 0);
}

static int pw_policy_ok(const pw_policy *policy)
{
    uint64_t stride;
    uint64_t size;
    size_t i;
    if (policy == 0) {
        return 0;
    }
    if (!pw_power_of_two(policy->align_pages)) {
        return 0;
    }
    if (!pw_mul_pages(policy->align_pages, &stride)) {
        return 0;
    }
    if (policy->min_pages == 0 || policy->max_pages == 0 || policy->min_pages > policy->max_pages) {
        return 0;
    }
    if ((policy->min_pages % policy->align_pages) != 0 || (policy->max_pages % policy->align_pages) != 0) {
        return 0;
    }
    if (!pw_mul_pages(policy->max_pages, &size)) {
        return 0;
    }
    if (policy->ceiling == 0) {
        return 0;
    }
    if (policy->count > PW_CUTS) {
        return 0;
    }
    for (i = 0; i < policy->count; i++) {
        if (policy->exclude[i].lo >= policy->exclude[i].hi) {
            return 0;
        }
    }
    if (policy->low_pages == 0) {
        return policy->low_limit == 0;
    }
    return pw_mul_pages(policy->low_pages, &size);
}

static int pw_payload_ok(uint64_t first, uint64_t end, uint64_t generation)
{
    return generation != 0 && first < end && end < PW_PAGE_LIMIT;
}

static void pw_copy_policy(pw_policy *dst, const pw_policy *src)
{
    size_t i;
    dst->align_pages = src->align_pages;
    dst->min_pages = src->min_pages;
    dst->max_pages = src->max_pages;
    dst->ceiling = src->ceiling;
    dst->low_pages = src->low_pages;
    dst->low_limit = src->low_limit;
    dst->count = src->count;
    for (i = 0; i < PW_CUTS; i++) {
        if (i < src->count) {
            dst->exclude[i].lo = src->exclude[i].lo;
            dst->exclude[i].hi = src->exclude[i].hi;
        } else {
            dst->exclude[i].lo = 0;
            dst->exclude[i].hi = 0;
        }
    }
}

static void pw_copy_ops(pw_ops *dst, const pw_ops *src)
{
    dst->arg = src->arg;
    dst->read = src->read;
    dst->at = src->at;
    dst->max = src->max;
    dst->release = src->release;
}

static void pw_clear_pending(pw_lease *lease)
{
    lease->view.count = 0;
    pw_zero_span(&lease->view.pending[0]);
    pw_zero_span(&lease->view.pending[1]);
    pw_zero_handle(&lease->handles[0]);
    pw_zero_handle(&lease->handles[1]);
}

static void pw_set_idle(pw_lease *lease)
{
    lease->view.state = PW_IDLE;
    pw_clear_pending(lease);
    lease->payload_first = 0;
    lease->payload_end = 0;
    lease->generation = 0;
}

static void pw_quarantine(pw_lease *lease)
{
    lease->view.state = PW_QUARANTINED;
}

static int pw_align_up(uint64_t value, uint64_t stride, uint64_t *out)
{
    uint64_t rem;
    uint64_t add;
    if (stride == 0) {
        return 0;
    }
    rem = value % stride;
    if (rem == 0) {
        *out = value;
        return 1;
    }
    add = stride - rem;
    return pw_add_ok(value, add, out);
}

static uint64_t pw_align_down(uint64_t value, uint64_t stride)
{
    return value - (value % stride);
}

static void pw_sort_cuts(px_range *cuts, size_t count)
{
    size_t i;
    size_t j;
    for (i = 1; i < count; i++) {
        px_range cur = cuts[i];
        j = i;
        while (j > 0 && (cuts[j - 1].lo > cur.lo || (cuts[j - 1].lo == cur.lo && cuts[j - 1].hi > cur.hi))) {
            cuts[j] = cuts[j - 1];
            j--;
        }
        cuts[j] = cur;
    }
}

static size_t pw_merge_cuts(px_range *cuts, size_t count)
{
    size_t i;
    size_t n = 0;
    if (count == 0) {
        return 0;
    }
    pw_sort_cuts(cuts, count);
    for (i = 0; i < count; i++) {
        if (n == 0 || cuts[i].lo > cuts[n - 1].hi) {
            cuts[n] = cuts[i];
            n++;
        } else if (cuts[i].hi > cuts[n - 1].hi) {
            cuts[n - 1].hi = cuts[i].hi;
        }
    }
    return n;
}

static size_t pw_build_cuts(const pw_lease *lease, uint64_t first, uint64_t end, px_range *cuts)
{
    size_t i;
    size_t n = 0;
    for (i = 0; i < lease->policy.count; i++) {
        cuts[n] = lease->policy.exclude[i];
        n++;
    }
    cuts[n].lo = first * PX_PAGE;
    cuts[n].hi = end * PX_PAGE;
    n++;
    return pw_merge_cuts(cuts, n);
}

static int pw_plan_main(const px_view *view, const pw_policy *policy, const px_range *cuts,
                        size_t cut_count, uint64_t *base, uint64_t *pages)
{
    uint64_t stride;
    uint64_t best_pages = 0;
    uint64_t best_base = 0;
    int found = 0;
    size_t i;
    if (!pw_mul_pages(policy->align_pages, &stride)) {
        return 0;
    }
    for (i = 0; i < view->count; i++) {
        uint64_t lo = view->free[i].lo;
        uint64_t hi = view->free[i].hi;
        uint64_t starts[PW_MAX_CUTS + 1];
        uint64_t ends[PW_MAX_CUTS + 1];
        size_t n = 1;
        size_t c;
        size_t p;
        if (hi > policy->ceiling) {
            hi = policy->ceiling;
        }
        if (lo >= hi) {
            continue;
        }
        starts[0] = lo;
        ends[0] = hi;
        for (c = 0; c < cut_count; c++) {
            uint64_t next_lo[PW_MAX_CUTS + 1];
            uint64_t next_hi[PW_MAX_CUTS + 1];
            size_t next_n = 0;
            size_t s;
            for (s = 0; s < n; s++) {
                uint64_t plo = starts[s];
                uint64_t phi = ends[s];
                if (cuts[c].hi <= plo || cuts[c].lo >= phi) {
                    next_lo[next_n] = plo;
                    next_hi[next_n] = phi;
                    next_n++;
                    continue;
                }
                if (plo < cuts[c].lo) {
                    next_lo[next_n] = plo;
                    next_hi[next_n] = cuts[c].lo < phi ? cuts[c].lo : phi;
                    next_n++;
                }
                if (cuts[c].hi < phi) {
                    next_lo[next_n] = cuts[c].hi > plo ? cuts[c].hi : plo;
                    next_hi[next_n] = phi;
                    next_n++;
                }
            }
            n = 0;
            for (s = 0; s < next_n; s++) {
                if (next_lo[s] < next_hi[s] && n < PW_MAX_CUTS + 1) {
                    starts[n] = next_lo[s];
                    ends[n] = next_hi[s];
                    n++;
                }
            }
        }
        for (p = 0; p < n; p++) {
            uint64_t start;
            uint64_t stop;
            uint64_t cand_pages;
            if (!pw_align_up(starts[p], stride, &start)) {
                continue;
            }
            stop = pw_align_down(ends[p], stride);
            if (start >= stop) {
                continue;
            }
            cand_pages = (stop - start) / PX_PAGE;
            if (cand_pages > policy->max_pages) {
                cand_pages = policy->max_pages;
            }
            if (cand_pages < policy->min_pages) {
                continue;
            }
            if (!found || cand_pages > best_pages || (cand_pages == best_pages && start < best_base)) {
                found = 1;
                best_pages = cand_pages;
                best_base = start;
            }
        }
    }
    if (!found) {
        return 0;
    }
    *base = best_base;
    *pages = best_pages;
    return 1;
}

static int pw_view_ok(const px_view *view)
{
    size_t i;
    uint64_t last = 0;
    if (view->count > PX_RANGES) {
        return 0;
    }
    if (view->key == 0) {
        return view->count == 0;
    }
    for (i = 0; i < view->count; i++) {
        if (view->free[i].lo >= view->free[i].hi) {
            return 0;
        }
        if ((view->free[i].lo % PX_PAGE) != 0 || (view->free[i].hi % PX_PAGE) != 0) {
            return 0;
        }
        if (i > 0 && view->free[i].lo < last) {
            return 0;
        }
        last = view->free[i].hi;
    }
    return 1;
}

static int pw_span_occupied(const px_view *view, uint64_t base, uint64_t pages)
{
    uint64_t end;
    size_t i;
    if (!pw_span_end(base, pages, &end)) {
        return 0;
    }
    for (i = 0; i < view->count; i++) {
        if (view->free[i].lo < end && base < view->free[i].hi) {
            return 0;
        }
    }
    return 1;
}

static int pw_span_free(const px_view *view, uint64_t base, uint64_t pages)
{
    uint64_t end;
    size_t i;
    if (!pw_span_end(base, pages, &end)) {
        return 0;
    }
    for (i = 0; i < view->count; i++) {
        if (view->free[i].lo <= base && end <= view->free[i].hi) {
            return 1;
        }
    }
    return 0;
}

static int pw_pending_occupied(const pw_lease *lease, const px_view *view)
{
    size_t i;
    for (i = 0; i < lease->view.count; i++) {
        if (!pw_span_occupied(view, lease->view.pending[i].base, lease->view.pending[i].pages)) {
            return 0;
        }
    }
    return lease->view.count > 0;
}

static px_status pw_read_view(pw_lease *lease, px_view *view)
{
    px_status status = lease->ops.read(lease->ops.arg, view);
    if (status == PX_BLOCKED) {
        return PX_BLOCKED;
    }
    if (status != PX_OK || !pw_view_ok(view) || view->key == 0) {
        return PX_INVALID_REQUEST;
    }
    return PX_OK;
}

/* Check the highest eligible address against the pre-allocation map.
 * Each conflict skips a whole cut or the main span, never a single page. */
static int pw_plan_low(const px_view *view, const pw_policy *policy, const px_range *cuts,
                       size_t count, uint64_t base, uint64_t pages, uint64_t *expected)
{
    uint64_t size;
    px_range main_span;
    size_t i;
    main_span.lo = base;
    if (!pw_span_end(base, pages, &main_span.hi) || !pw_mul_pages(policy->low_pages, &size)) {
        return 0;
    }
    for (i = view->count; i > 0; --i) {
        uint64_t lo = view->free[i - 1].lo;
        uint64_t hi = view->free[i - 1].hi;
        if (policy->low_limit != PW_U64_MAX && hi > policy->low_limit + 1u) {
            hi = policy->low_limit + 1u;
        }
        while (hi >= size) {
            uint64_t candidate = pw_align_down(hi - size, PX_PAGE);
            size_t j;
            if (candidate < lo) {
                break;
            }
            for (j = 0; j <= count; ++j) {
                const px_range *cut = j == count ? &main_span : &cuts[j];
                if (candidate < cut->hi && cut->lo < candidate + size) {
                    hi = cut->lo;
                    break;
                }
            }
            if (j > count) {
                *expected = candidate;
                return 1;
            }
        }
    }
    return 0;
}

static int pw_alloc_receipt_ok(const px_reply *reply, uint64_t expected, uint64_t request_key)
{
    return reply->status == PX_OK && request_key != PW_U64_MAX
        && reply->key == request_key + 1u && reply->base == expected
        && pw_handle_live(reply->handle) && reply->handle.serial == reply->key;
}

static int pw_fail_consistent(const px_reply *reply, uint64_t request_key)
{
    if (reply->status == PX_OK) {
        return 0;
    }
    if (reply->handle.session != 0 || reply->handle.serial != 0 || reply->base != 0) {
        return 0;
    }
    if (reply->status == PX_BLOCKED) {
        return reply->key == 0;
    }
    if (reply->status == PX_STALE_KEY) {
        return reply->key > request_key;
    }
    if (reply->status == PX_UNAVAILABLE || reply->status == PX_INVALID_REQUEST
        || reply->status == PX_FULL || reply->status == PX_EXHAUSTED
        || reply->status == PX_NOT_OWNER) {
        return reply->key == request_key;
    }
    return 0;
}

static pw_status pw_map_alloc_fail(px_status status, int main_side)
{
    if (status == PX_BLOCKED) {
        return PW_BLOCKED;
    }
    if (status == PX_FULL) {
        return PW_FULL;
    }
    if (status == PX_EXHAUSTED) {
        return PW_EXHAUSTED;
    }
    if (status == PX_UNAVAILABLE) {
        return main_side ? PW_MAIN_UNAVAILABLE : PW_LOW_UNAVAILABLE;
    }
    if (status == PX_STALE_KEY) {
        return PW_RETRY_LIMIT;
    }
    return PW_SERVICE_ERROR;
}

static int pw_release_receipt_ok(const px_reply *reply, uint64_t base, uint64_t request_key)
{
    return request_key != PW_U64_MAX && reply->status == PX_OK && reply->base == base
        && reply->key == request_key + 1u
        && reply->handle.session == 0 && reply->handle.serial == 0;
}

static pw_status pw_confirm_held(pw_lease *lease)
{
    px_view view;
    px_status status;
    if (lease->view.state != PW_HELD || lease->view.count == 0 || lease->view.key == 0) {
        pw_quarantine(lease);
        return PW_OWNERSHIP_UNKNOWN;
    }
    status = pw_read_view(lease, &view);
    if (status != PX_OK || view.key != lease->view.key || !pw_pending_occupied(lease, &view)) {
        pw_quarantine(lease);
        return PW_OWNERSHIP_UNKNOWN;
    }
    return PW_VALID;
}

static pw_status pw_release_one(pw_lease *lease, size_t index, int rollback)
{
    px_view view;
    px_status status;
    px_reply reply;
    uint64_t base;
    uint64_t pages;
    uint64_t key;
    px_handle handle;
    if (index >= lease->view.count) {
        pw_quarantine(lease);
        return rollback ? PW_ROLLBACK_FAILED : PW_OWNERSHIP_UNKNOWN;
    }
    base = lease->view.pending[index].base;
    pages = lease->view.pending[index].pages;
    handle = lease->handles[index];
    key = lease->view.key;
    status = pw_read_view(lease, &view);
    if (status != PX_OK || view.key != key || !pw_span_occupied(&view, base, pages)
        || !pw_handle_live(handle)) {
        pw_quarantine(lease);
        return rollback ? PW_ROLLBACK_FAILED : PW_OWNERSHIP_UNKNOWN;
    }
    reply = lease->ops.release(lease->ops.arg, base, pages, key, handle);
    if (reply.status != PX_OK) {
        pw_quarantine(lease);
        return rollback ? PW_ROLLBACK_FAILED : PW_CLEANUP_FAILED;
    }
    if (!pw_release_receipt_ok(&reply, base, key)) {
        pw_quarantine(lease);
        return rollback ? PW_ROLLBACK_FAILED : PW_OWNERSHIP_UNKNOWN;
    }
    status = pw_read_view(lease, &view);
    if (status != PX_OK || view.key != reply.key || !pw_span_free(&view, base, pages)) {
        pw_quarantine(lease);
        return rollback ? PW_ROLLBACK_FAILED : PW_OWNERSHIP_UNKNOWN;
    }
    lease->view.key = reply.key;
    pw_zero_handle(&lease->handles[index]);
    if (index + 1u == lease->view.count) {
        pw_zero_span(&lease->view.pending[index]);
        lease->view.count -= 1u;
    } else {
        lease->view.pending[index] = lease->view.pending[index + 1u];
        lease->handles[index] = lease->handles[index + 1u];
        pw_zero_span(&lease->view.pending[index + 1u]);
        pw_zero_handle(&lease->handles[index + 1u]);
        lease->view.count -= 1u;
    }
    return PW_CLOSED;
}

static pw_status pw_release_all(pw_lease *lease)
{
    while (lease->view.count > 0) {
        pw_status status = pw_confirm_held(lease);
        if (status != PW_VALID) {
            return status;
        }
        status = pw_release_one(lease, lease->view.count - 1u, 0);
        if (status != PW_CLOSED) {
            return status;
        }
    }
    pw_set_idle(lease);
    return PW_CLOSED;
}

static pw_status pw_rollback_main(pw_lease *lease)
{
    pw_status status = pw_release_one(lease, 0, 1);
    if (status != PW_CLOSED) {
        return PW_ROLLBACK_FAILED;
    }
    pw_set_idle(lease);
    return PW_LOW_UNAVAILABLE;
}

static pw_status pw_finish_hold(pw_lease *lease, uint64_t first, uint64_t end, uint64_t generation)
{
    px_view view;
    px_status status = pw_read_view(lease, &view);
    if (status != PX_OK || view.key != lease->view.key || !pw_pending_occupied(lease, &view)) {
        pw_quarantine(lease);
        return PW_OWNERSHIP_UNKNOWN;
    }
    lease->view.state = PW_HELD;
    lease->payload_first = first;
    lease->payload_end = end;
    lease->generation = generation;
    return PW_ACQUIRED;
}

static pw_status pw_start_acquire(pw_lease *lease, uint64_t first, uint64_t end, uint64_t generation)
{
    unsigned attempt;
    px_range cuts[PW_MAX_CUTS];
    size_t cut_count = pw_build_cuts(lease, first, end, cuts);
    for (attempt = 0; attempt < PW_ATTEMPTS; attempt++) {
        px_view view;
        px_status read_status;
        px_reply main_reply;
        px_reply low_reply;
        uint64_t base;
        uint64_t pages;
        uint64_t request_key;
        read_status = pw_read_view(lease, &view);
        if (read_status == PX_BLOCKED) {
            return PW_BLOCKED;
        }
        if (read_status != PX_OK) {
            return PW_SERVICE_ERROR;
        }
        if (!pw_plan_main(&view, &lease->policy, cuts, cut_count, &base, &pages)) {
            return PW_NO_WINDOW;
        }
        request_key = view.key;
        main_reply = lease->ops.at(lease->ops.arg, base, pages, request_key);
        if (main_reply.status == PX_STALE_KEY && pw_fail_consistent(&main_reply, request_key)) {
            continue;
        }
        if (main_reply.status != PX_OK) {
            if (!pw_fail_consistent(&main_reply, request_key)) {
                pw_quarantine(lease);
                return PW_OWNERSHIP_UNKNOWN;
            }
            return pw_map_alloc_fail(main_reply.status, 1);
        }
        if (!pw_alloc_receipt_ok(&main_reply, base, request_key)) {
            pw_quarantine(lease);
            return PW_OWNERSHIP_UNKNOWN;
        }
        lease->view.pending[0].base = main_reply.base;
        lease->view.pending[0].pages = pages;
        lease->handles[0] = main_reply.handle;
        lease->view.count = 1;
        lease->view.key = main_reply.key;
        if (!pw_low_enabled(&lease->policy)) {
            return pw_finish_hold(lease, first, end, generation);
        }
        low_reply = lease->ops.max(lease->ops.arg, lease->policy.low_limit, lease->policy.low_pages,
                                   lease->view.key, cuts, cut_count);
        if (low_reply.status == PX_OK) {
            uint64_t expected;
            if (!pw_plan_low(&view, &lease->policy, cuts, cut_count, base, pages, &expected)
                || !pw_alloc_receipt_ok(&low_reply, expected, lease->view.key)
                || low_reply.handle.session != main_reply.handle.session) {
                pw_quarantine(lease);
                return PW_OWNERSHIP_UNKNOWN;
            }
            lease->view.pending[1].base = low_reply.base;
            lease->view.pending[1].pages = lease->policy.low_pages;
            lease->handles[1] = low_reply.handle;
            lease->view.count = 2;
            lease->view.key = low_reply.key;
            return pw_finish_hold(lease, first, end, generation);
        }
        if (!pw_fail_consistent(&low_reply, lease->view.key)) {
            pw_quarantine(lease);
            return PW_OWNERSHIP_UNKNOWN;
        }
        if (low_reply.status == PX_STALE_KEY) {
            pw_status rolled = pw_rollback_main(lease);
            if (rolled != PW_LOW_UNAVAILABLE) {
                return PW_ROLLBACK_FAILED;
            }
            continue;
        }
        {
            pw_status rolled = pw_rollback_main(lease);
            if (rolled != PW_LOW_UNAVAILABLE) {
                return PW_ROLLBACK_FAILED;
            }
            return pw_map_alloc_fail(low_reply.status, 0);
        }
    }
    return PW_RETRY_LIMIT;
}

pw_status pw_init(pw_lease *lease, const pw_policy *policy, const pw_ops *ops)
{
    if (lease == 0 || policy == 0 || !pw_ops_ready(ops)) {
        return PW_INVALID_REQUEST;
    }
    if (!pw_policy_ok(policy)) {
        return PW_INVALID_POLICY;
    }
    if (pw_initialized(lease) && lease->view.state != PW_IDLE) {
        return PW_INVALID_REQUEST;
    }
    pw_copy_policy(&lease->policy, policy);
    pw_copy_ops(&lease->ops, ops);
    lease->view.state = PW_IDLE;
    lease->view.key = 0;
    pw_clear_pending(lease);
    lease->payload_first = 0;
    lease->payload_end = 0;
    lease->generation = 0;
    return PW_READY;
}

pw_status pw_acquire(pw_lease *lease, uint64_t payload_first, uint64_t payload_end, uint64_t generation)
{
    if (!pw_initialized(lease)) {
        return PW_INVALID_REQUEST;
    }
    if (!pw_payload_ok(payload_first, payload_end, generation)) {
        return PW_INVALID_REQUEST;
    }
    if (lease->view.state == PW_QUARANTINED) {
        return PW_ISOLATED;
    }
    if (lease->view.state == PW_HELD) {
        if (lease->payload_first == payload_first && lease->payload_end == payload_end
            && lease->generation == generation) {
            pw_status checked = pw_confirm_held(lease);
            return checked == PW_VALID ? PW_REUSED : checked;
        }
        {
            pw_status checked = pw_confirm_held(lease);
            pw_status closed;
            if (checked != PW_VALID) {
                return checked;
            }
            closed = pw_release_all(lease);
            if (closed != PW_CLOSED) {
                return closed;
            }
        }
    }
    return pw_start_acquire(lease, payload_first, payload_end, generation);
}

pw_status pw_check(pw_lease *lease)
{
    if (!pw_initialized(lease)) {
        return PW_INVALID_REQUEST;
    }
    if (lease->view.state == PW_QUARANTINED) {
        return PW_ISOLATED;
    }
    if (lease->view.state == PW_IDLE) {
        return PW_EMPTY;
    }
    return pw_confirm_held(lease);
}

pw_status pw_close(pw_lease *lease)
{
    if (!pw_initialized(lease)) {
        return PW_INVALID_REQUEST;
    }
    if (lease->view.state == PW_QUARANTINED) {
        return PW_ISOLATED;
    }
    if (lease->view.state == PW_IDLE) {
        return PW_CLOSED;
    }
    return pw_release_all(lease);
}

pw_status pw_snapshot(const pw_lease *lease, pw_view *out)
{
    size_t i;
    if (!pw_initialized(lease) || out == 0) {
        return PW_INVALID_REQUEST;
    }
    out->state = lease->view.state;
    out->key = lease->view.key;
    out->count = lease->view.count;
    for (i = 0; i < 2; i++) {
        if (i < lease->view.count) {
            out->pending[i] = lease->view.pending[i];
        } else {
            pw_zero_span(&out->pending[i]);
        }
    }
    return PW_READY;
}
