/* In-process synthetic check for the already reviewed C window. No device interfaces.
 * No guest memory is dereferenced. The exit code identifies the first failed check. */
#include "pixel_window.h"

static void noop(void *arg) { (void)arg; }
static px_status read_map(void *p, px_view *out) { return px_read(p, out); }
static px_reply at(void *p, uint64_t b, uint64_t n, uint64_t k) { return px_at(p, b, n, k); }
static px_reply high(void *p, uint64_t limit, uint64_t n, uint64_t k, const px_range *x, size_t cnt)
{
    return px_max(p, limit, n, k, x, cnt);
}
static px_reply release(void *p, uint64_t b, uint64_t n, uint64_t k, px_handle h)
{
    return px_release(p, b, n, k, h);
}

int main(void)
{
    px_session session;
    /* Construct on the stack to keep the standalone PIE free of relocations. */
    px_guard guard = {&session, noop, noop};
    px_range banks[] = {{40960, 65536}, {65536, 73728}};
    pw_ops ops = {&session, read_map, at, high, release};
    pw_policy policy = {.align_pages=1, .min_pages=2, .max_pages=2, .ceiling=73728,
                        .low_pages=2, .low_limit=73727};
    pw_lease lease = {0};
    pw_view snap;
    px_view actual;
    if (px_init(&session, 1, banks, 2, guard) != PX_OK) return 11;
    if (pw_init(&lease, &policy, &ops) != PW_READY) return 12;
    if (pw_acquire(&lease, 12, 14, 1) != PW_ACQUIRED) return 13;
    if (pw_snapshot(&lease, &snap) != PW_READY || snap.state != PW_HELD || snap.key != 3
        || snap.count != 2 || snap.pending[0].base != 40960 || snap.pending[1].base != 65536
        || snap.pending[0].pages != 2 || snap.pending[1].pages != 2) return 14;
    if (pw_acquire(&lease, 12, 14, 1) != PW_REUSED || pw_check(&lease) != PW_VALID) return 15;
    if (pw_close(&lease) != PW_CLOSED || pw_close(&lease) != PW_CLOSED) return 16;
    if (px_read(&session, &actual) != PX_OK || actual.key != 5 || actual.count != 2) return 17;
    policy.low_limit = 0;
    if (pw_init(&lease, &policy, &ops) != PW_READY) return 18;
    if (pw_acquire(&lease, 12, 14, 2) != PW_LOW_UNAVAILABLE) return 19;
    if (pw_snapshot(&lease, &snap) != PW_READY || snap.state != PW_IDLE
        || snap.count || snap.key != 7) return 20;
    if (px_read(&session, &actual) != PX_OK || actual.key != 7 || actual.count != 2) return 21;
    for (size_t i = 0; i < 2; ++i) {
        if (actual.free[i].lo != banks[i].lo || actual.free[i].hi != banks[i].hi) return 22;
    }
    return 0;
}
