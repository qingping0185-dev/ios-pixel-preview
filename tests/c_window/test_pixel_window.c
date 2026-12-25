/* Native API tests for the C dual-window lease. */
#include "pixel_window.h"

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
    unsigned reads;
    unsigned ats;
    unsigned maxs;
    unsigned releases;
    unsigned calls;
    int stale_left;
    px_status force_at;
    px_status force_max;
    int fake_release;
    int bad_main_receipt;
    int bad_low_receipt;
    int freeze_release;
} probe;

static px_status probe_read(void *arg, px_view *out)
{
    probe *p = (probe *)arg;
    p->reads++;
    p->calls++;
    return px_read(p->session, out);
}

static px_reply probe_at(void *arg, uint64_t base, uint64_t pages, uint64_t key)
{
    probe *p = (probe *)arg;
    px_reply reply;
    p->ats++;
    p->calls++;
    if (p->stale_left > 0) {
        p->stale_left--;
        reply.status = PX_STALE_KEY;
        reply.key = key + 1u;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = 0;
        return reply;
    }
    if (p->force_at != PX_OK) {
        reply.status = p->force_at;
        reply.key = (p->force_at == PX_STALE_KEY) ? key + 1u : key;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = p->bad_main_receipt == 3 ? 1 : 0;
        return reply;
    }
    reply = px_at(p->session, base, pages, key);
    if (p->bad_main_receipt && reply.status == PX_OK) {
        if (p->bad_main_receipt == 2) {
            reply.handle.serial++;
        } else {
            reply.base += PX_PAGE;
        }
    }
    return reply;
}

static px_reply probe_max(void *arg, uint64_t limit, uint64_t pages, uint64_t key,
                          const px_range *exclude, size_t count)
{
    probe *p = (probe *)arg;
    p->maxs++;
    p->calls++;
    if (p->force_max != PX_OK) {
        px_reply reply;
        reply.status = p->force_max;
        reply.key = key;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = 0;
        return reply;
    }
    px_reply reply = px_max(p->session, limit, pages, key, exclude, count);
    if (reply.status == PX_OK) {
        switch (p->bad_low_receipt) {
        case 1: reply.base = 40960; break;
        case 2: reply.base = 0; break;
        case 3: reply.handle.serial++; break;
        case 4: reply.handle.session++; break;
        case 5: reply.base = 57344; break;
        }
    }
    return reply;
}

static px_reply probe_release(void *arg, uint64_t base, uint64_t pages, uint64_t key, px_handle handle)
{
    probe *p = (probe *)arg;
    px_reply reply;
    p->releases++;
    p->calls++;
    if (p->fake_release) {
        reply.status = PX_OK;
        reply.key = key + 1u;
        reply.base = base;
        reply.handle.session = 0;
        reply.handle.serial = 0;
        return reply;
    }
    reply = px_release(p->session, base, pages, key, handle);
    if (p->freeze_release && reply.status == PX_OK) {
        reply.key = key;
    }
    return reply;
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
    policy.count = 0;
    return policy;
}

static void std_banks(px_range *banks)
{
    banks[0].lo = 40960;
    banks[0].hi = 65536;
    banks[1].lo = 65536;
    banks[1].hi = 73728;
}

static int setup_banks(px_session *session, probe *p, pw_lease *lease, pw_policy policy,
                       const px_range *banks, size_t count, uint64_t tag)
{
    pw_ops ops;
    memset(p, 0, sizeof(*p));
    memset(lease, 0, sizeof(*lease));
    p->session = session;
    if (count == 0) {
        if (px_init(session, tag, 0, 0, nop_guard()) != PX_BLOCKED) {
            return 0;
        }
    } else if (px_init(session, tag, banks, count, nop_guard()) != PX_OK) {
        return 0;
    }
    ops = bind_ops(p);
    return pw_init(lease, &policy, &ops) == PW_READY;
}

static int setup(px_session *session, probe *p, pw_lease *lease, pw_policy policy)
{
    px_range banks[2];
    std_banks(banks);
    return setup_banks(session, p, lease, policy, banks, 2, 7);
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

int main(void)
{
    px_session session;
    pw_lease lease;
    probe p;
    pw_policy policy;
    pw_ops ops;
    pw_view snap;
    px_view view;
    px_range banks[2];
    px_range one;
    unsigned before;
    unsigned i;
    px_reply taken;
    px_reply rel;
    px_reply again;

    policy = std_policy();
    ops = bind_ops(&p);
    memset(&lease, 0, sizeof(lease));
    expect("init_null_lease", pw_init(0, &policy, &ops) == PW_INVALID_REQUEST);
    expect("init_null_policy", pw_init(&lease, 0, &ops) == PW_INVALID_REQUEST);
    expect("init_null_ops", pw_init(&lease, &policy, 0) == PW_INVALID_REQUEST);
    ops.read = 0;
    expect("init_missing_read", pw_init(&lease, &policy, &ops) == PW_INVALID_REQUEST);

    policy = std_policy();
    policy.align_pages = 3;
    memset(&lease, 0, sizeof(lease));
    ops = bind_ops(&p);
    expect("policy_align_not_pow2", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.min_pages = 4;
    policy.max_pages = 2;
    expect("policy_min_gt_max", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.ceiling = 0;
    expect("policy_zero_ceiling", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.low_pages = 0;
    policy.low_limit = 10;
    expect("policy_half_low", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.min_pages = 3;
    expect("policy_unaligned_min", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.count = 8;
    expect("policy_too_many_cuts", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.count = 1;
    policy.exclude[0].lo = 10;
    policy.exclude[0].hi = 10;
    expect("policy_empty_cut", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.align_pages = UINT64_C(1) << 63;
    expect("align_overflow_policy", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    policy = std_policy();
    policy.min_pages = 1;
    policy.max_pages = (UINT64_C(0xFFFFFFFFFFFFFFFF) / PX_PAGE) + 1u;
    expect("max_pages_overflow", pw_init(&lease, &policy, &ops) == PW_INVALID_POLICY);

    expect("init_ready", setup(&session, &p, &lease, std_policy()) && p.calls == 0);
    expect("snapshot_idle", pw_snapshot(&lease, &snap) == PW_READY && snap.state == PW_IDLE
           && snap.key == 0 && snap.count == 0 && snap.pending[0].base == 0);
    expect("snapshot_clears_unused", snap.pending[1].base == 0 && snap.pending[1].pages == 0);
    expect("snapshot_null", pw_snapshot(&lease, 0) == PW_INVALID_REQUEST);

    expect("acquire_std", pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.state == PW_HELD && lease.view.count == 2
           && lease.view.pending[0].base == 40960 && lease.view.pending[1].base == 65536);
    expect("held_key_advances", lease.view.key == 3);
    expect("reuse_same", pw_acquire(&lease, 12, 14, 1) == PW_REUSED && p.ats == 1 && p.maxs == 1);
    expect("check_valid", pw_check(&lease) == PW_VALID);
    expect("snapshot_held", pw_snapshot(&lease, &snap) == PW_READY
           && snap.state == PW_HELD && snap.count == 2
           && snap.pending[0].pages == 2 && snap.pending[1].base == 65536);
    expect("close_ok", pw_close(&lease) == PW_CLOSED && lease.view.state == PW_IDLE);
    expect("close_updates_key", lease.view.key == 5);
    expect("close_idle_again", pw_close(&lease) == PW_CLOSED);
    expect("check_idle", pw_check(&lease) == PW_EMPTY);
    policy = std_policy();
    expect("reinit_idle", pw_init(&lease, &policy, &lease.ops) == PW_READY);

    expect("invalid_payload_keeps", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && pw_acquire(&lease, 12, 12, 2) == PW_INVALID_REQUEST
           && lease.view.state == PW_HELD && lease.view.pending[0].base == 40960);
    expect("invalid_generation_keeps", pw_acquire(&lease, 12, 14, 0) == PW_INVALID_REQUEST
           && lease.view.state == PW_HELD);
    policy = std_policy();
    expect("init_held_rejected", pw_init(&lease, &policy, &lease.ops) == PW_INVALID_REQUEST
           && lease.view.state == PW_HELD);

    expect("page_limit", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 1, UINT64_C(1) << 52, 1) == PW_INVALID_REQUEST
           && lease.view.state == PW_IDLE);

    expect("renew_generation", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && pw_acquire(&lease, 12, 14, 2) == PW_ACQUIRED
           && lease.generation == 2 && p.releases == 2);

    expect("move_payload", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && pw_acquire(&lease, 10, 12, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 49152);

    policy = std_policy();
    policy.low_pages = 0;
    policy.low_limit = 0;
    expect("single_region", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.count == 1 && p.maxs == 0);

    policy = std_policy();
    policy.low_limit = 40959;
    expect("low_unavailable_rollback", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_LOW_UNAVAILABLE
           && lease.view.state == PW_IDLE && lease.view.count == 0 && p.releases == 1);
    expect("rollback_repeat", pw_acquire(&lease, 12, 14, 1) == PW_LOW_UNAVAILABLE
           && lease.view.state == PW_IDLE);

    expect("blocked_map", setup_banks(&session, &p, &lease, std_policy(), 0, 0, 3)
           && pw_acquire(&lease, 12, 14, 1) == PW_BLOCKED
           && lease.view.state == PW_IDLE);

    policy = std_policy();
    policy.ceiling = 49151;
    expect("no_window_ceiling", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_NO_WINDOW);
    expect("read_does_not_update_key", lease.view.key == 0);

    one.lo = 0;
    one.hi = 32768;
    policy = std_policy();
    policy.low_limit = 32767;
    expect("zero_base", setup_banks(&session, &p, &lease, policy, &one, 1, 4)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 0);

    policy = std_policy();
    policy.max_pages = 4;
    policy.low_pages = 0;
    policy.low_limit = 0;
    banks[0].lo = 0;
    banks[0].hi = 16384;
    banks[1].lo = 20480;
    banks[1].hi = 36864;
    expect("tie_lowest", setup_banks(&session, &p, &lease, policy, banks, 2, 5)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 0 && lease.view.pending[0].pages == 4);

    policy = std_policy();
    policy.min_pages = 3;
    policy.max_pages = 4;
    policy.low_pages = 0;
    policy.low_limit = 0;
    banks[0].lo = 0;
    banks[0].hi = 8192;
    banks[1].lo = 8192;
    banks[1].hi = 16384;
    expect("adjacent_unmerged", setup_banks(&session, &p, &lease, policy, banks, 2, 6)
           && pw_acquire(&lease, 12, 14, 1) == PW_NO_WINDOW);

    policy = std_policy();
    policy.align_pages = 4;
    policy.min_pages = 4;
    policy.max_pages = 8;
    policy.low_pages = 0;
    policy.low_limit = 0;
    one.lo = 4096;
    one.hi = 49152;
    expect("align_inward", setup_banks(&session, &p, &lease, policy, &one, 1, 8)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 16384 && lease.view.pending[0].pages == 8);

    policy = std_policy();
    policy.low_limit = 65535;
    expect("inclusive_low_limit", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[1].base == 57344);

    policy = std_policy();
    policy.ceiling = 131072;
    policy.low_limit = 131071;
    policy.count = 7;
    for (i = 0; i < 7; i++) {
        policy.exclude[i].lo = (uint64_t)i * 8192u;
        policy.exclude[i].hi = policy.exclude[i].lo + 1u;
    }
    one.lo = 0;
    one.hi = 131072;
    expect("seven_cuts", setup_banks(&session, &p, &lease, policy, &one, 1, 9)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 57344);

    expect("policy_copy", setup(&session, &p, &lease, std_policy()));
    lease.policy.ceiling = 73728;
    policy = std_policy();
    policy.ceiling = 1;
    expect("policy_copy_acquire", lease.policy.min_pages == 2
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);

    expect("external_take_check", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    px_read(&session, &view);
    taken = px_at(&session, 57344, 1, view.key);
    expect("external_take_unknown", taken.status == PX_OK
           && pw_check(&lease) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED);
    before = p.calls;
    expect("quarantine_no_calls", pw_acquire(&lease, 12, 14, 1) == PW_ISOLATED
           && pw_check(&lease) == PW_ISOLATED
           && pw_close(&lease) == PW_ISOLATED
           && p.calls == before
           && pw_snapshot(&lease, &snap) == PW_READY
           && snap.state == PW_QUARANTINED && snap.count == 2);
    policy = std_policy();
    expect("init_quarantine_rejected", pw_init(&lease, &policy, &lease.ops) == PW_INVALID_REQUEST
           && lease.view.state == PW_QUARANTINED);

    expect("stale_then_success", setup(&session, &p, &lease, std_policy()));
    p.stale_left = 1;
    expect("stale_then_success_acquire", pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED && p.ats == 2);

    expect("stale_retry_setup", setup(&session, &p, &lease, std_policy()));
    p.stale_left = 3;
    expect("stale_retry_limit", pw_acquire(&lease, 12, 14, 1) == PW_RETRY_LIMIT
           && lease.view.state == PW_IDLE && p.ats == 3);

    expect("force_full_setup", setup(&session, &p, &lease, std_policy()));
    p.force_at = PX_FULL;
    expect("force_full", pw_acquire(&lease, 12, 14, 1) == PW_FULL && lease.view.state == PW_IDLE);

    expect("force_exhausted_setup", setup(&session, &p, &lease, std_policy()));
    p.force_at = PX_EXHAUSTED;
    expect("force_exhausted", pw_acquire(&lease, 12, 14, 1) == PW_EXHAUSTED
           && lease.view.state == PW_IDLE);

    expect("map_exhausted_setup", setup(&session, &p, &lease, std_policy()));
    session.key = UINT64_C(0xFFFFFFFFFFFFFFFF);
    expect("map_exhausted_session", pw_acquire(&lease, 12, 14, 1) == PW_EXHAUSTED);

    expect("same_addr_setup", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    px_read(&session, &view);
    rel = px_release(&session, 40960, 2, view.key, lease.handles[0]);
    px_read(&session, &view);
    again = px_at(&session, 40960, 2, view.key);
    expect("same_addr_reoccupy", rel.status == PX_OK && again.status == PX_OK
           && pw_close(&lease) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED);

    expect("partial_cleanup_setup", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    p.freeze_release = 1;
    expect("partial_cleanup_stop", pw_close(&lease) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED
           && lease.view.count == 2
           && p.releases == 1);

    expect("lost_release_setup", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    p.fake_release = 1;
    expect("lost_release_receipt", pw_close(&lease) == PW_OWNERSHIP_UNKNOWN
           && lease.view.count == 2 && p.releases == 1);

    expect("bad_main_setup", setup(&session, &p, &lease, std_policy()));
    p.bad_main_receipt = 1;
    expect("bad_main_receipt", pw_acquire(&lease, 12, 14, 1) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED);

    expect("renew_no_window", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && pw_acquire(&lease, 10, 18, 2) == PW_NO_WINDOW
           && lease.view.state == PW_IDLE && lease.view.count == 0);

    expect("failed_new_setup", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    lease.policy.ceiling = 49151;
    expect("failed_new_no_revive", pw_acquire(&lease, 10, 12, 1) == PW_NO_WINDOW
           && lease.view.state == PW_IDLE);

    expect("release_order_setup", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);
    before = p.releases;
    expect("release_order_low_first", pw_close(&lease) == PW_CLOSED && p.releases == before + 2);

    memset(&lease, 0, sizeof(lease));
    expect("uninitialized_acquire", pw_acquire(&lease, 12, 14, 1) == PW_INVALID_REQUEST);
    expect("uninitialized_check", pw_check(&lease) == PW_INVALID_REQUEST);
    expect("uninitialized_close", pw_close(&lease) == PW_INVALID_REQUEST);
    expect("uninitialized_snapshot", pw_snapshot(&lease, &snap) == PW_INVALID_REQUEST);

    expect("payload_exclude", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 10, 18, 1) == PW_NO_WINDOW);

    one.lo = UINT64_C(18446744073709522944);
    one.hi = UINT64_C(18446744073709547520);
    policy = std_policy();
    policy.ceiling = UINT64_C(18446744073709551615);
    policy.low_limit = UINT64_C(18446744073709551615);
    expect("upper_edge", setup_banks(&session, &p, &lease, policy, &one, 1, 12)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == one.lo
           && lease.view.pending[1].base == UINT64_C(18446744073709539328));

    policy = std_policy();
    policy.count = 1;
    policy.exclude[0].lo = 73727;
    policy.exclude[0].hi = 73728;
    expect("low_byte_cut", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[1].base == 57344);

    policy = std_policy();
    policy.low_pages = 0;
    policy.low_limit = 0;
    policy.count = 3;
    policy.exclude[0].lo = 49151;
    policy.exclude[0].hi = 53248;
    policy.exclude[1].lo = 45056;
    policy.exclude[1].hi = 49152;
    policy.exclude[2].lo = 40960;
    policy.exclude[2].hi = 40961;
    expect("overlap_cuts", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 57344);

    policy = std_policy();
    policy.max_pages = 6;
    policy.low_pages = 0;
    policy.low_limit = 0;
    policy.ceiling = 40960;
    banks[0].lo = 0;
    banks[0].hi = 8192;
    banks[1].lo = 16384;
    banks[1].hi = 40960;
    expect("largest_bank", setup_banks(&session, &p, &lease, policy, banks, 2, 13)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 16384 && lease.view.pending[0].pages == 6);

    expect("take_before_setup", setup(&session, &p, &lease, std_policy()));
    px_read(&session, &view);
    taken = px_at(&session, 40960, 2, view.key);
    expect("take_before_acquire", taken.status == PX_OK
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 57344);

    policy = std_policy();
    policy.max_pages = 4;
    policy.low_pages = 1;
    policy.low_limit = 4095;
    banks[0].lo = 0;
    banks[0].hi = 8192;
    banks[1].lo = 16384;
    banks[1].hi = 32768;
    expect("single_low_page", setup_banks(&session, &p, &lease, policy, banks, 2, 14)
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && lease.view.pending[0].base == 16384
           && lease.view.pending[1].base == 0 && lease.view.pending[1].pages == 1);

    expect("last_generation", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, UINT64_C(0xFFFFFFFFFFFFFFFF)) == PW_ACQUIRED
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED);

    expect("close_after_reuse", setup(&session, &p, &lease, std_policy())
           && pw_acquire(&lease, 12, 14, 1) == PW_ACQUIRED
           && pw_acquire(&lease, 12, 14, 1) == PW_REUSED
           && pw_close(&lease) == PW_CLOSED);
    expect("check_after_close", lease.view.state == PW_IDLE && pw_check(&lease) == PW_EMPTY);

    expect("banks_full_setup", setup(&session, &p, &lease, std_policy()));
    px_read(&session, &view);
    taken = px_at(&session, 40960, 2, view.key);
    px_read(&session, &view);
    rel = px_at(&session, 49152, 2, view.key);
    px_read(&session, &view);
    again = px_at(&session, 57344, 2, view.key);
    px_read(&session, &view);
    {
        px_reply last = px_at(&session, 65536, 2, view.key);
        expect("banks_full_no_window", taken.status == PX_OK && rel.status == PX_OK && again.status == PX_OK
               && last.status == PX_OK && pw_acquire(&lease, 12, 14, 1) == PW_NO_WINDOW);
    }

    expect("force_main_setup", setup(&session, &p, &lease, std_policy()));
    p.force_at = PX_UNAVAILABLE;
    expect("force_main_unavailable", pw_acquire(&lease, 12, 14, 1) == PW_MAIN_UNAVAILABLE);

    expect("force_low_full_setup", setup(&session, &p, &lease, std_policy()));
    p.force_max = PX_FULL;
    expect("force_low_full", pw_acquire(&lease, 12, 14, 1) == PW_FULL
           && lease.view.state == PW_IDLE);

    policy = std_policy();
    policy.low_limit = 0;
    expect("limit_zero_rollback", setup(&session, &p, &lease, policy)
           && pw_acquire(&lease, 12, 14, 1) == PW_LOW_UNAVAILABLE
           && lease.view.state == PW_IDLE && lease.view.count == 0
           && p.maxs == 1 && p.releases == 1 && lease.view.key == 3);
    expect("main_serial_setup", setup(&session, &p, &lease, std_policy()));
    p.bad_main_receipt = 2;
    expect("main_serial_unknown", pw_acquire(&lease, 12, 14, 1) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED && p.maxs == 0 && p.releases == 0);
    expect("partial_handle_setup", setup(&session, &p, &lease, std_policy()));
    p.force_at = PX_UNAVAILABLE;
    p.bad_main_receipt = 3;
    expect("partial_handle_unknown", pw_acquire(&lease, 12, 14, 1) == PW_OWNERSHIP_UNKNOWN
           && lease.view.state == PW_QUARANTINED && p.maxs == 0 && p.releases == 0);
    {
        const char *names[] = {"low_alias_main", "low_outside_banks", "low_serial",
                               "low_session", "low_other_owner"};
        for (int kind = 1; kind <= 5; ++kind) {
            int ok = setup(&session, &p, &lease, std_policy());
            if (ok && kind == 5) {
                ok = px_at(&session, 57344, 2, 1).status == PX_OK;
            }
            p.bad_low_receipt = kind;
            ok = ok && pw_acquire(&lease, 12, 14, 1) == PW_OWNERSHIP_UNKNOWN
                && lease.view.state == PW_QUARANTINED && lease.view.count == 1
                && lease.view.pending[0].base == 40960 && p.maxs == 1;
            unsigned calls = p.calls;
            expect(names[kind - 1], ok && pw_close(&lease) == PW_ISOLATED
                   && pw_check(&lease) == PW_ISOLATED && p.calls == calls && p.releases == 0);
        }
    }
    printf("api_pass=%d api_fail=%d\n", g_pass, g_fail);
    return g_fail == 0 && g_pass >= 60 ? 0 : 1;
}
