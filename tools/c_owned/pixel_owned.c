/* Host-only C11 owned page allocator. No heap, I/O, or real addresses. */
#include "pixel_owned.h"

#define PX_U64_MAX UINT64_C(0xFFFFFFFFFFFFFFFF)

static int px_add_ok(uint64_t a, uint64_t b, uint64_t *out)
{
    if (a > PX_U64_MAX - b) {
        return 0;
    }
    *out = a + b;
    return 1;
}

static int px_mul_pages(uint64_t pages, uint64_t *size)
{
    if (pages == 0 || pages > PX_U64_MAX / PX_PAGE) {
        return 0;
    }
    *size = pages * PX_PAGE;
    return 1;
}

static int px_span_ok(uint64_t base, uint64_t pages, uint64_t *end)
{
    uint64_t size;
    if (pages == 0 || (base % PX_PAGE) != 0) {
        return 0;
    }
    if (!px_mul_pages(pages, &size)) {
        return 0;
    }
    return px_add_ok(base, size, end);
}

static int px_overlap(uint64_t a_lo, uint64_t a_hi, uint64_t b_lo, uint64_t b_hi)
{
    return a_lo < b_hi && b_lo < a_hi;
}

static void px_zero_handle(px_handle *handle)
{
    handle->session = 0;
    handle->serial = 0;
}

static px_reply px_fail(px_status status, uint64_t key)
{
    px_reply reply;
    reply.status = status;
    reply.key = key;
    reply.base = 0;
    px_zero_handle(&reply.handle);
    return reply;
}

static px_reply px_ok_reply(uint64_t key, uint64_t base, uint64_t session, uint64_t serial)
{
    px_reply reply;
    reply.status = PX_OK;
    reply.key = key;
    reply.base = base;
    reply.handle.session = session;
    reply.handle.serial = serial;
    return reply;
}

static int px_blocked(const px_session *s)
{
    return s->key == 0;
}

static size_t px_live_count(const px_session *s)
{
    size_t i;
    size_t live = 0;
    for (i = 0; i < PX_SLOTS; i++) {
        if (s->slots[i].serial != 0) {
            live++;
        }
    }
    return live;
}

static int px_find_free_slot(const px_session *s)
{
    size_t i;
    for (i = 0; i < PX_SLOTS; i++) {
        if (s->slots[i].serial == 0) {
            return (int)i;
        }
    }
    return -1;
}

static int px_bank_of(const px_session *s, uint64_t base, uint64_t end)
{
    size_t i;
    for (i = 0; i < s->count; i++) {
        if (base >= s->banks[i].lo && end <= s->banks[i].hi) {
            return (int)i;
        }
    }
    return -1;
}

static int px_range_free(const px_session *s, uint64_t base, uint64_t end)
{
    size_t i;
    for (i = 0; i < PX_SLOTS; i++) {
        uint64_t slot_end;
        if (s->slots[i].serial == 0) {
            continue;
        }
        if (!px_mul_pages(s->slots[i].pages, &slot_end)) {
            return 0;
        }
        if (!px_add_ok(s->slots[i].base, slot_end, &slot_end)) {
            return 0;
        }
        if (px_overlap(base, end, s->slots[i].base, slot_end)) {
            return 0;
        }
    }
    return 1;
}

static void px_sort_bank_slots(const px_session *s, int bank, size_t *idx, size_t *n)
{
    size_t i;
    size_t j;
    *n = 0;
    for (i = 0; i < PX_SLOTS; i++) {
        uint64_t end;
        if (s->slots[i].serial == 0) {
            continue;
        }
        if (!px_mul_pages(s->slots[i].pages, &end)) {
            continue;
        }
        if (!px_add_ok(s->slots[i].base, end, &end)) {
            continue;
        }
        if (s->slots[i].base >= s->banks[bank].lo && end <= s->banks[bank].hi) {
            idx[*n] = i;
            *n += 1;
        }
    }
    for (i = 1; i < *n; i++) {
        size_t cur = idx[i];
        j = i;
        while (j > 0 && s->slots[idx[j - 1]].base > s->slots[cur].base) {
            idx[j] = idx[j - 1];
            j--;
        }
        idx[j] = cur;
    }
}

static void px_fill_view(const px_session *s, px_view *out)
{
    size_t bank;
    out->key = s->key;
    out->count = 0;
    if (px_blocked(s)) {
        return;
    }
    for (bank = 0; bank < s->count; bank++) {
        size_t idx[PX_SLOTS];
        size_t n = 0;
        size_t i;
        uint64_t cursor = s->banks[bank].lo;
        px_sort_bank_slots(s, (int)bank, idx, &n);
        for (i = 0; i < n; i++) {
            /* Sorting has already validated these whole-page spans. */
            const px_slot *slot = &s->slots[idx[i]];
            uint64_t slot_end = slot->base + slot->pages * PX_PAGE;
            if (cursor < s->slots[idx[i]].base && out->count < PX_RANGES) {
                out->free[out->count].lo = cursor;
                out->free[out->count].hi = s->slots[idx[i]].base;
                out->count++;
            }
            cursor = slot_end;
        }
        if (cursor < s->banks[bank].hi && out->count < PX_RANGES) {
            out->free[out->count].lo = cursor;
            out->free[out->count].hi = s->banks[bank].hi;
            out->count++;
        }
    }
}

static int px_exclude_ok(const px_range *exclude, size_t count)
{
    size_t i;
    if (count == 0) {
        return 1;
    }
    if (exclude == 0 || count > PX_CUTS) {
        return 0;
    }
    for (i = 0; i < count; i++) {
        if (exclude[i].lo >= exclude[i].hi) {
            return 0;
        }
    }
    return 1;
}

static uint64_t px_clip_hi(uint64_t hi, uint64_t limit)
{
    uint64_t limit_end;
    if (limit == PX_U64_MAX) {
        return hi;
    }
    limit_end = limit + 1;
    return hi < limit_end ? hi : limit_end;
}

static int px_highest_in(uint64_t lo, uint64_t hi, uint64_t size, uint64_t *base)
{
    uint64_t raw;
    uint64_t aligned;
    if (hi < lo || hi - lo < size) {
        return 0;
    }
    raw = hi - size;
    aligned = raw - (raw % PX_PAGE);
    if (aligned < lo) {
        return 0;
    }
    if (aligned > PX_U64_MAX - size || aligned + size > hi) {
        return 0;
    }
    *base = aligned;
    return 1;
}

static void px_cut_piece(uint64_t lo, uint64_t hi, const px_range *exclude, size_t count,
                         uint64_t size, uint64_t *best, int *found)
{
    /* Subtracting one interval can add at most one piece. */
    uint64_t starts[PX_CUTS + 1];
    uint64_t ends[PX_CUTS + 1];
    size_t n = 1;
    size_t i;
    size_t c;
    starts[0] = lo;
    ends[0] = hi;
    for (c = 0; c < count; c++) {
        uint64_t next_lo[PX_CUTS + 1];
        uint64_t next_hi[PX_CUTS + 1];
        size_t next_n = 0;
        for (i = 0; i < n; i++) {
            uint64_t plo = starts[i];
            uint64_t phi = ends[i];
            if (!px_overlap(plo, phi, exclude[c].lo, exclude[c].hi)) {
                next_lo[next_n] = plo;
                next_hi[next_n] = phi;
                next_n++;
                continue;
            }
            if (plo < exclude[c].lo) {
                next_lo[next_n] = plo;
                next_hi[next_n] = exclude[c].lo < phi ? exclude[c].lo : phi;
                next_n++;
            }
            if (exclude[c].hi < phi) {
                next_lo[next_n] = exclude[c].hi > plo ? exclude[c].hi : plo;
                next_hi[next_n] = phi;
                next_n++;
            }
        }
        n = 0;
        for (i = 0; i < next_n; i++) {
            if (next_lo[i] < next_hi[i] && n < PX_CUTS + 1) {
                starts[n] = next_lo[i];
                ends[n] = next_hi[i];
                n++;
            }
        }
    }
    for (i = 0; i < n; i++) {
        uint64_t cand;
        if (px_highest_in(starts[i], ends[i], size, &cand)) {
            if (!*found || cand > *best) {
                *best = cand;
                *found = 1;
            }
        }
    }
}

static int px_choose_max(const px_session *s, uint64_t limit, uint64_t pages,
                         const px_range *exclude, size_t count, uint64_t *chosen)
{
    px_view view;
    uint64_t size;
    uint64_t best = 0;
    int found = 0;
    size_t i;
    if (!px_mul_pages(pages, &size)) {
        return 0;
    }
    px_fill_view(s, &view);
    for (i = 0; i < view.count; i++) {
        uint64_t clipped = px_clip_hi(view.free[i].hi, limit);
        if (clipped <= view.free[i].lo) {
            continue;
        }
        px_cut_piece(view.free[i].lo, clipped, exclude, count, size, &best, &found);
    }
    if (!found) {
        return 0;
    }
    *chosen = best;
    return 1;
}

static int px_commit_alloc(px_session *s, uint64_t base, uint64_t pages, px_reply *reply)
{
    int slot = px_find_free_slot(s);
    uint64_t next;
    if (slot < 0) {
        return 0;
    }
    next = s->key + 1;
    s->slots[slot].base = base;
    s->slots[slot].pages = pages;
    s->slots[slot].serial = next;
    s->key = next;
    *reply = px_ok_reply(s->key, base, s->session, next);
    return 1;
}

px_status px_init(px_session *s, uint64_t session, const px_range *banks,
                  size_t count, px_guard guard)
{
    size_t i;
    if (s == 0 || session == 0 || guard.enter == 0 || guard.leave == 0) {
        return PX_INVALID_REQUEST;
    }
    if (count == 0 && banks == 0) {
        s->guard.arg = guard.arg;
        s->guard.enter = guard.enter;
        s->guard.leave = guard.leave;
        s->session = session;
        s->key = 0;
        s->count = 0;
        for (i = 0; i < PX_SLOTS; i++) {
            s->slots[i].base = 0;
            s->slots[i].pages = 0;
            s->slots[i].serial = 0;
        }
        return PX_BLOCKED;
    }
    if (banks == 0 || count == 0 || count > PX_BANKS) {
        return PX_INVALID_REQUEST;
    }
    for (i = 0; i < count; i++) {
        if (banks[i].lo >= banks[i].hi) {
            return PX_INVALID_REQUEST;
        }
        if ((banks[i].lo % PX_PAGE) != 0 || (banks[i].hi % PX_PAGE) != 0) {
            return PX_INVALID_REQUEST;
        }
        if (i > 0 && banks[i].lo < banks[i - 1].hi) {
            return PX_INVALID_REQUEST;
        }
    }
    s->guard.arg = guard.arg;
    s->guard.enter = guard.enter;
    s->guard.leave = guard.leave;
    s->session = session;
    s->key = 1;
    s->count = count;
    for (i = 0; i < count; i++) {
        s->banks[i].lo = banks[i].lo;
        s->banks[i].hi = banks[i].hi;
    }
    for (i = 0; i < PX_SLOTS; i++) {
        s->slots[i].base = 0;
        s->slots[i].pages = 0;
        s->slots[i].serial = 0;
    }
    return PX_OK;
}

px_status px_read(px_session *s, px_view *out)
{
    if (s == 0 || out == 0) {
        if (out != 0) {
            out->key = 0;
            out->count = 0;
        }
        return PX_INVALID_REQUEST;
    }
    s->guard.enter(s->guard.arg);
    px_fill_view(s, out);
    s->guard.leave(s->guard.arg);
    return out->key == 0 ? PX_BLOCKED : PX_OK;
}

px_reply px_at(px_session *s, uint64_t base, uint64_t pages, uint64_t key)
{
    px_reply reply;
    uint64_t end;
    if (s == 0) {
        return px_fail(PX_INVALID_REQUEST, 0);
    }
    s->guard.enter(s->guard.arg);
    if (px_blocked(s)) {
        reply = px_fail(PX_BLOCKED, 0);
    } else if (!px_span_ok(base, pages, &end) || key == 0) {
        reply = px_fail(PX_INVALID_REQUEST, s->key);
    } else if (key != s->key) {
        reply = px_fail(PX_STALE_KEY, s->key);
    } else if (s->key == PX_U64_MAX) {
        reply = px_fail(PX_EXHAUSTED, s->key);
    } else if (px_live_count(s) >= PX_SLOTS) {
        reply = px_fail(PX_FULL, s->key);
    } else if (px_bank_of(s, base, end) < 0 || !px_range_free(s, base, end)) {
        reply = px_fail(PX_UNAVAILABLE, s->key);
    } else if (!px_commit_alloc(s, base, pages, &reply)) {
        reply = px_fail(PX_FULL, s->key);
    }
    s->guard.leave(s->guard.arg);
    return reply;
}

px_reply px_max(px_session *s, uint64_t limit, uint64_t pages, uint64_t key,
                const px_range *exclude, size_t count)
{
    px_reply reply;
    uint64_t size;
    uint64_t chosen;
    if (s == 0) {
        return px_fail(PX_INVALID_REQUEST, 0);
    }
    s->guard.enter(s->guard.arg);
    if (px_blocked(s)) {
        reply = px_fail(PX_BLOCKED, 0);
    } else if (!px_mul_pages(pages, &size) || key == 0 || !px_exclude_ok(exclude, count)) {
        reply = px_fail(PX_INVALID_REQUEST, s->key);
    } else if (key != s->key) {
        reply = px_fail(PX_STALE_KEY, s->key);
    } else if (s->key == PX_U64_MAX) {
        reply = px_fail(PX_EXHAUSTED, s->key);
    } else if (px_live_count(s) >= PX_SLOTS) {
        reply = px_fail(PX_FULL, s->key);
    } else if (!px_choose_max(s, limit, pages, exclude, count, &chosen)) {
        reply = px_fail(PX_UNAVAILABLE, s->key);
    } else if (!px_commit_alloc(s, chosen, pages, &reply)) {
        reply = px_fail(PX_FULL, s->key);
    }
    s->guard.leave(s->guard.arg);
    return reply;
}

px_reply px_release(px_session *s, uint64_t base, uint64_t pages,
                    uint64_t key, px_handle handle)
{
    px_reply reply;
    uint64_t end;
    size_t i;
    int found = -1;
    if (s == 0) {
        return px_fail(PX_INVALID_REQUEST, 0);
    }
    s->guard.enter(s->guard.arg);
    if (px_blocked(s)) {
        reply = px_fail(PX_BLOCKED, 0);
    } else if (!px_span_ok(base, pages, &end) || key == 0) {
        reply = px_fail(PX_INVALID_REQUEST, s->key);
    } else if (key != s->key) {
        reply = px_fail(PX_STALE_KEY, s->key);
    } else {
        for (i = 0; i < PX_SLOTS; i++) {
            if (s->slots[i].serial != 0
                && s->slots[i].serial == handle.serial
                && handle.session == s->session
                && s->slots[i].base == base
                && s->slots[i].pages == pages) {
                found = (int)i;
                break;
            }
        }
        if (found < 0) {
            reply = px_fail(PX_NOT_OWNER, s->key);
        } else if (s->key == PX_U64_MAX) {
            reply = px_fail(PX_EXHAUSTED, s->key);
        } else {
            s->slots[found].serial = 0;
            s->slots[found].base = 0;
            s->slots[found].pages = 0;
            s->key += 1;
            reply = px_ok_reply(s->key, base, 0, 0);
        }
    }
    s->guard.leave(s->guard.arg);
    return reply;
}
