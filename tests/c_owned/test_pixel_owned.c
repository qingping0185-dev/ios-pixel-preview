/* C API self-tests for the owned allocator. */
#include "pixel_owned.h"

#include <stdio.h>
#include <string.h>

#ifdef PX_TEST_THREADS
#include <pthread.h>
#include <stdlib.h>
static pthread_mutex_t g_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t start_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t start_cond = PTHREAD_COND_INITIALIZER;
static int arrived;

static void checked(int code)
{
    if (code != 0) {
        fprintf(stderr, "FAIL pthread %d\n", code);
        exit(1);
    }
}
static void m_enter(void *arg)
{
    (void)arg;
    checked(pthread_mutex_lock(&g_mutex));
}
static void m_leave(void *arg)
{
    (void)arg;
    checked(pthread_mutex_unlock(&g_mutex));
}
static px_session make_locked(void)
{
    px_session s;
    px_range banks[2];
    px_guard guard;
    banks[0].lo = 40960;
    banks[0].hi = 65536;
    banks[1].lo = 65536;
    banks[1].hi = 73728;
    guard.arg = 0;
    guard.enter = m_enter;
    guard.leave = m_leave;
    px_init(&s, 1, banks, 2, guard);
    return s;
}
#endif

static int g_fails;
static int g_enter;
static int g_leave;
static int g_depth;
static int g_nested;

static void t_enter(void *arg)
{
    (void)arg;
    g_enter++;
    g_depth++;
    if (g_depth > 1) {
        g_nested++;
    }
}

static void t_leave(void *arg)
{
    (void)arg;
    g_leave++;
    g_depth--;
}

static px_guard t_guard(void)
{
    px_guard guard;
    guard.arg = 0;
    guard.enter = t_enter;
    guard.leave = t_leave;
    return guard;
}

static void expect(int cond, const char *name)
{
    if (!cond) {
        fprintf(stderr, "FAIL %s\n", name);
        g_fails++;
    } else {
        printf("PASS %s\n", name);
    }
}

static px_session make_std(void)
{
    px_session s;
    px_range banks[2];
    banks[0].lo = 40960;
    banks[0].hi = 65536;
    banks[1].lo = 65536;
    banks[1].hi = 73728;
    px_init(&s, 1, banks, 2, t_guard());
    return s;
}

static void test_api(void)
{
    px_session s;
    px_session other;
    px_view view;
    px_reply a;
    px_reply b;
    px_range banks[2];
    px_range bad[2];
    px_range cuts[3];
    px_guard guard = t_guard();
    uint64_t key_before;

    g_enter = g_leave = g_depth = g_nested = 0;
    banks[0].lo = 40960;
    banks[0].hi = 65536;
    banks[1].lo = 65536;
    banks[1].hi = 73728;

    expect(px_init(0, 1, banks, 2, guard) == PX_INVALID_REQUEST, "init_null_session");
    expect(px_init(&s, 0, banks, 2, guard) == PX_INVALID_REQUEST, "init_zero_tag");
    guard.enter = 0;
    expect(px_init(&s, 1, banks, 2, guard) == PX_INVALID_REQUEST, "init_null_enter");
    guard = t_guard();
    expect(px_init(&s, 1, 0, 0, guard) == PX_BLOCKED, "init_blocked");
    expect(s.key == 0, "init_blocked_key");
    expect(px_read(&s, &view) == PX_BLOCKED && view.count == 0 && view.key == 0, "read_blocked");

    bad[0].lo = 40961;
    bad[0].hi = 65536;
    expect(px_init(&s, 1, bad, 1, t_guard()) == PX_INVALID_REQUEST, "init_unaligned");
    bad[0].lo = 65536;
    bad[0].hi = 40960;
    expect(px_init(&s, 1, bad, 1, t_guard()) == PX_INVALID_REQUEST, "init_inverted");
    bad[0].lo = 40960;
    bad[0].hi = 65536;
    bad[1].lo = 49152;
    bad[1].hi = 73728;
    expect(px_init(&s, 1, bad, 2, t_guard()) == PX_INVALID_REQUEST, "init_overlap");

    expect(px_init(&s, 1, banks, 2, t_guard()) == PX_OK, "init_source");
    banks[0].lo = 0;
    expect(px_read(&s, &view) == PX_OK && view.free[0].lo == 40960, "init_copy_banks");
    expect(px_read(0, &view) == PX_INVALID_REQUEST, "read_null_session");
    expect(px_read(&s, 0) == PX_INVALID_REQUEST, "read_null_out");

    {
        px_range zero;
        zero.lo = 0;
        zero.hi = 8192;
        px_init(&s, 1, &zero, 1, t_guard());
        a = px_at(&s, 0, 1, 1);
        expect(a.status == PX_OK && a.base == 0 && a.key == 2, "zero_base_alloc");
        expect(a.handle.session == 1 && a.handle.serial == 2, "handle_new_key");
        expect(px_read(&s, &view) == PX_OK && view.free[0].lo == 4096, "zero_base_split");
        b = px_release(&s, 0, 1, 2, a.handle);
        expect(b.status == PX_OK && b.base == 0 && b.handle.session == 0 && b.handle.serial == 0, "release_clears_handle");
    }

    s = make_std();
    a = px_at(&s, 40960, 2, 1);
    expect(a.status == PX_OK && a.base == 40960, "at_std");
    b = px_at(&s, 45056, 2, 2);
    expect(b.status == PX_UNAVAILABLE && b.base == 0 && b.handle.serial == 0, "overlap_unavailable");
    b = px_release(&s, 40960, 1, 2, a.handle);
    expect(b.status == PX_NOT_OWNER, "partial_release");
    b = px_release(&s, 45056, 2, 2, a.handle);
    expect(b.status == PX_NOT_OWNER, "offset_release");
    b = px_release(&s, 40960, 2, 1, a.handle);
    expect(b.status == PX_STALE_KEY && s.slots[0].serial == a.handle.serial, "stale_keeps_slot");
    b = px_release(&s, 40960, 2, 2, a.handle);
    expect(b.status == PX_OK, "whole_release");
    b = px_release(&s, 40960, 2, 3, a.handle);
    expect(b.status == PX_NOT_OWNER, "replay_release");

    s = make_std();
    a = px_at(&s, 40960, 2, 1);
    b = px_at(&s, 40960, 2, 2);
    expect(b.status == PX_UNAVAILABLE, "busy_same_span");
    px_release(&s, 40960, 2, 2, a.handle);
    b = px_at(&s, 40960, 2, 3);
    expect(b.status == PX_OK && b.handle.serial != a.handle.serial, "reuse_new_serial");
    expect(px_release(&s, 40960, 2, 4, a.handle).status == PX_NOT_OWNER, "old_serial_rejected");
    expect(px_release(&s, 40960, 2, 4, b.handle).status == PX_OK, "new_serial_ok");

    s = make_std();
    other = make_std();
    other.session = 2;
    a = px_at(&s, 40960, 2, s.key);
    b = px_at(&other, 40960, 2, 1);
    expect(px_release(&s, 40960, 2, s.key, b.handle).status == PX_NOT_OWNER, "foreign_handle");
    px_release(&s, 40960, 2, s.key, a.handle);
    px_release(&other, 40960, 2, 2, b.handle);

    s = make_std();
    a = px_max(&s, 73727, 2, 1, 0, 0);
    expect(a.status == PX_OK && a.base == 65536, "max_highest");
    px_release(&s, 65536, 2, 2, a.handle);
    a = px_max(&s, 40959, 2, 3, 0, 0);
    expect(a.status == PX_UNAVAILABLE, "max_below");

    s = make_std();
    cuts[0].lo = 73727;
    cuts[0].hi = 73728;
    a = px_max(&s, 73727, 2, 1, cuts, 1);
    expect(a.status == PX_OK && a.base == 57344, "max_byte_cut");

    s = make_std();
    cuts[0].lo = 61440;
    cuts[0].hi = 73728;
    cuts[1].lo = 49153;
    cuts[1].hi = 65536;
    cuts[2].lo = 49152;
    cuts[2].hi = 53248;
    a = px_max(&s, 73727, 2, 1, cuts, 3);
    expect(a.status == PX_OK && a.base == 40960, "max_overlap_cuts");

    s = make_std();
    a = px_max(&s, 73726, 2, 1, 0, 0);
    expect(a.status == PX_OK && a.base == 57344, "max_limit_short");

    s = make_std();
    expect(px_at(&s, 40961, 1, 1).status == PX_INVALID_REQUEST, "at_unaligned");
    expect(px_at(&s, 40960, 0, 1).status == PX_INVALID_REQUEST, "at_zero_pages");
    expect(px_at(&s, 40960, 1, 0).status == PX_INVALID_REQUEST, "at_zero_key");
    cuts[0].lo = 10;
    cuts[0].hi = 9;
    expect(px_max(&s, 65535, 1, 1, cuts, 1).status == PX_INVALID_REQUEST, "max_bad_cut_shape");
    cuts[0].lo = 9;
    cuts[0].hi = 9;
    expect(px_max(&s, 65535, 1, 1, cuts, 1).status == PX_INVALID_REQUEST, "max_empty_cut");
    expect(px_release(&s, 0, 0, 1, a.handle).status == PX_INVALID_REQUEST, "rel_zero_pages");

    s = make_std();
    expect(px_at(&s, UINT64_C(18446744073709547520), 1, 1).status == PX_INVALID_REQUEST, "at_high_unmapped");
    expect(px_at(&s, 40960, UINT64_C(4503599627370496), 1).status == PX_INVALID_REQUEST, "pages_overflow");

    {
        px_range edge;
        edge.lo = UINT64_C(18446744073709539328);
        edge.hi = UINT64_C(18446744073709547520);
        px_init(&s, 3, &edge, 1, t_guard());
        a = px_max(&s, UINT64_C(18446744073709551615), 1, 1, 0, 0);
        expect(a.status == PX_OK && a.base == UINT64_C(18446744073709543424), "upper_edge_max");
        expect(px_release(&s, a.base, 1, 2, a.handle).status == PX_OK, "upper_edge_free");
    }

    s = make_std();
    a = px_at(&s, 61440, 2, 1);
    expect(a.status == PX_UNAVAILABLE, "no_cross_bank_max");
    b = px_max(&s, 73727, 7, 1, 0, 0);
    expect(b.status == PX_UNAVAILABLE, "no_cross_bank_three");

    s = make_std();
    a = px_at(&s, 49152, 2, 1);
    b = px_at(&s, 40960, 2, 2);
    px_release(&s, 49152, 2, 3, a.handle);
    px_release(&s, 40960, 2, 4, b.handle);
    expect(px_read(&s, &view) == PX_OK && view.count == 2
           && view.free[0].lo == 40960 && view.free[0].hi == 65536, "merge_within_bank");

    s = make_std();
    {
        int i;
        px_reply last;
        for (i = 0; i < 6; i++) {
            last = px_at(&s, 40960 + (uint64_t)i * 4096, 1, s.key);
            expect(last.status == PX_OK, "fill_first_bank");
        }
        last = px_at(&s, 65536, 1, s.key);
        expect(last.status == PX_OK, "fill_second_bank_partial");
        expect(px_read(&s, &view) == PX_OK, "read_after_fill");
    }

    s = make_std();
    {
        px_reply held[32];
        int i;
        px_range wide;
        wide.lo = 0;
        wide.hi = 4096 * 40;
        px_init(&s, 4, &wide, 1, t_guard());
        for (i = 0; i < 32; i++) {
            held[i] = px_at(&s, (uint64_t)i * 4096, 1, s.key);
            expect(held[i].status == PX_OK, "slot_fill");
        }
        expect(px_at(&s, 32 * 4096, 1, s.key).status == PX_FULL, "slot_full");
        expect(px_release(&s, 0, 1, s.key, held[0].handle).status == PX_OK, "slot_free_one");
        expect(px_at(&s, 0, 1, s.key).status == PX_OK, "slot_reuse_after_full");
    }

    s = make_std();
    s.key = UINT64_C(0xFFFFFFFFFFFFFFFF);
    key_before = s.key;
    a = px_at(&s, 40960, 1, s.key);
    expect(a.status == PX_EXHAUSTED && s.key == key_before, "exhausted_alloc");
    s.key = UINT64_C(0xFFFFFFFFFFFFFFFE);
    a = px_at(&s, 40960, 1, s.key);
    expect(a.status == PX_OK && s.key == UINT64_C(0xFFFFFFFFFFFFFFFF), "near_max_key");
    expect(px_release(&s, 40960, 1, s.key, a.handle).status == PX_EXHAUSTED, "exhausted_release");

    s = make_std();
    a = px_at(&s, 40960, 6, 1);
    b = px_at(&s, 65536, 2, 2);
    expect(px_read(&s, &view) == PX_OK && view.count == 0, "fully_exhausted_ok");
    expect(px_max(&s, 73727, 1, 3, 0, 0).status == PX_UNAVAILABLE, "exhausted_unavailable");
    px_release(&s, 65536, 2, 3, b.handle);
    px_release(&s, 40960, 6, 4, a.handle);
    expect(px_read(&s, &view) == PX_OK && view.count == 2, "restore_after_empty");

    /* The most fragmented representable map has 8 banks plus 32 holes. */
    {
        px_range eight[PX_BANKS];
        size_t i;
        for (i = 0; i < PX_BANKS; ++i) {
            eight[i].lo = i * 9 * PX_PAGE;
            eight[i].hi = (i + 1) * 9 * PX_PAGE;
        }
        expect(px_init(&s, 12, eight, PX_BANKS, t_guard()) == PX_OK, "eight_banks");
        for (i = 0; i < PX_SLOTS; ++i) {
            uint64_t page = (i / 4) * 9 + (i % 4) * 2 + 1;
            expect(px_at(&s, page * PX_PAGE, 1, i + 1).status == PX_OK, "fragment");
        }
        expect(px_read(&s, &view) == PX_OK && view.count == PX_RANGES, "all_40_ranges");
        for (i = 0; i < view.count; ++i) {
            uint64_t page = (i / 5) * 9 + (i % 5) * 2;
            expect(view.free[i].lo == page * PX_PAGE &&
                   view.free[i].hi == (page + 1) * PX_PAGE, "fragment_bounds");
        }
        expect(px_max(&s, UINT64_MAX, 1, 33, NULL, 0).status == PX_FULL, "max_full");
        expect(px_init(&s, 13, NULL, 1, t_guard()) == PX_INVALID_REQUEST &&
               s.session == 12 && s.key == 33, "invalid_init_preserves_state");
    }
    expect(g_nested == 0, "guard_no_nest");
    expect(g_enter == g_leave && g_depth == 0, "guard_paired");
}

#ifdef PX_TEST_THREADS
struct thread_job {
    px_session *session;
    px_reply reply;
    uint64_t base;
    uint64_t pages;
    uint64_t key;
    px_handle handle;
    int kind;
    px_view view;
};

static void *thread_main(void *arg)
{
    struct thread_job *job = (struct thread_job *)arg;
    checked(pthread_mutex_lock(&start_lock));
    arrived++;
    checked(pthread_cond_broadcast(&start_cond));
    while (arrived < 2) checked(pthread_cond_wait(&start_cond, &start_lock));
    checked(pthread_mutex_unlock(&start_lock));
    if (job->kind == 0) {
        job->reply = px_release(job->session, job->base, job->pages, job->key, job->handle);
    } else if (job->kind == 1) {
        job->reply = px_at(job->session, job->base, job->pages, job->key);
    } else {
        job->reply.status = px_read(job->session, &job->view);
    }
    return 0;
}

static void race(struct thread_job *a, struct thread_job *b)
{
    pthread_t ta, tb;
    arrived = 0;
    checked(pthread_create(&ta, NULL, thread_main, a));
    checked(pthread_create(&tb, NULL, thread_main, b));
    checked(pthread_join(ta, NULL));
    checked(pthread_join(tb, NULL));
}

static int same_view(const px_view *a, const px_view *b)
{
    size_t i;
    if (a->key != b->key || a->count != b->count) return 0;
    for (i = 0; i < a->count; ++i) {
        if (a->free[i].lo != b->free[i].lo || a->free[i].hi != b->free[i].hi)
            return 0;
    }
    return 1;
}

static int final_map(px_session *s, uint64_t key, uint64_t held)
{
    px_view actual;
    px_view expected = {key, 2, {{40960,65536}, {65536,73728}}};
    if (held == 40960) {
        expected.free[0].lo = 49152;
    } else if (held == 57344) {
        expected.count = 3;
        expected.free[0].hi = 57344;
        expected.free[2] = expected.free[1];
        expected.free[1].lo = 61440;
        expected.free[1].hi = 65536;
    }
    return px_read(s, &actual) == PX_OK && same_view(&actual, &expected);
}

static int one_ok_one_stale(px_status a, px_status b)
{
    return (a == PX_OK && b == PX_STALE_KEY) || (a == PX_STALE_KEY && b == PX_OK);
}

static void test_threads(void)
{
    int round;
    int ok_same = 0;
    int ok_diff = 0;
    int ok_alloc = 0;
    int ok_read = 0;
    for (round = 0; round < 100; round++) {
        px_session s = make_locked();
        px_reply held = px_at(&s, 40960, 2, 1);
        struct thread_job a;
        struct thread_job b;
        a.session = b.session = &s;
        a.kind = b.kind = 0;
        a.base = b.base = 40960;
        a.pages = b.pages = 2;
        a.key = b.key = 2;
        a.handle = b.handle = held.handle;
        race(&a, &b);
        if (one_ok_one_stale(a.reply.status, b.reply.status) && final_map(&s, 3, 0)) {
            ok_same++;
        }
    }
    expect(ok_same == 100, "thread_double_free_same");

    for (round = 0; round < 100; round++) {
        px_session s = make_locked();
        px_reply left = px_at(&s, 40960, 2, 1);
        px_reply right = px_at(&s, 57344, 1, 2);
        struct thread_job a;
        struct thread_job b;
        a.session = b.session = &s;
        a.kind = b.kind = 0;
        a.base = 40960;
        a.pages = 2;
        a.key = 3;
        a.handle = left.handle;
        b.base = 57344;
        b.pages = 1;
        b.key = 3;
        b.handle = right.handle;
        race(&a, &b);
        if (one_ok_one_stale(a.reply.status, b.reply.status)
            && final_map(&s, 4, a.reply.status == PX_OK ? 57344 : 40960)) {
            ok_diff++;
        }
    }
    expect(ok_diff == 100, "thread_double_free_distinct");

    for (round = 0; round < 100; round++) {
        px_session s = make_locked();
        struct thread_job a;
        struct thread_job b;
        a.session = b.session = &s;
        a.kind = b.kind = 1;
        a.base = b.base = 40960;
        a.pages = b.pages = 2;
        a.key = b.key = 1;
        race(&a, &b);
        if (one_ok_one_stale(a.reply.status, b.reply.status) && final_map(&s, 2, 40960)) {
            ok_alloc++;
        }
    }
    expect(ok_alloc == 100, "thread_double_alloc_same");

    for (round = 0; round < 100; round++) {
        px_session s = make_locked();
        px_reply held = px_at(&s, 40960, 2, 1);
        px_view before;
        px_view after_alloc;
        struct thread_job reader;
        struct thread_job releaser;
        px_read(&s, &after_alloc);
        reader.session = releaser.session = &s;
        reader.kind = 2;
        releaser.kind = 0;
        releaser.base = 40960;
        releaser.pages = 2;
        releaser.key = 2;
        releaser.handle = held.handle;
        race(&reader, &releaser);
        px_read(&s, &before);
        if (releaser.reply.status == PX_OK && reader.reply.status == PX_OK
            && final_map(&s, 3, 0)
            && (same_view(&reader.view, &after_alloc) || same_view(&reader.view, &before))) {
            ok_read++;
        }
    }
    expect(ok_read == 100, "thread_read_during_free");
}
#endif

int main(void)
{
    test_api();
#ifdef PX_TEST_THREADS
    test_threads();
#else
    printf("NOT_RUN thread tests require -DPX_TEST_THREADS\n");
#endif
    if (g_fails) {
        fprintf(stderr, "failed=%d\n", g_fails);
        return 1;
    }
    printf("all api tests passed\n");
    return 0;
}
