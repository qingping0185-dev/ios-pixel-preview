/* Protocol runner, marker host, and fault adapter for the C loader cycle. */
#include "pixel_cycle.h"

#include <stdio.h>
#include <string.h>

#define PC_LINE 1024
#define PC_TOK 40
#define PC_DRIFT_BASE UINT64_C(57344)
#define PC_PAGE_LIMIT (UINT64_C(1) << 52)

typedef enum {
    PC_FAULT_NONE = 0,
    PC_FAULT_DRIFT,
    PC_FAULT_REPLACE,
    PC_FAULT_LOST,
    PC_FAULT_FROZEN
} pc_fault_kind;

typedef enum {
    PC_REL_NONE = 0,
    PC_REL_LOW,
    PC_REL_MAIN,
    PC_REL_ROLLBACK
} pc_rel_phase;

typedef enum {
    MK_OK = 0,
    MK_FAIL,
    MK_ABSENT,
    MK_REENTER,
    MK_DROP,
    MK_REPLACE,
    MK_SWAP
} mk_kind;

typedef struct {
    px_session *session;
    char ops[32];
    size_t op_count;
    size_t held;
    int saw_max;
    int max_failed;
    pc_rel_phase want_phase;
    pc_fault_kind want_kind;
    int fault_armed;
    int fault_hit;
    int bad_release;
    px_handle main_handle;
    px_handle low_handle;
    uint64_t main_base;
    uint64_t main_pages;
    uint64_t low_base;
    uint64_t low_pages;
    int have_main;
    unsigned service_calls;
} pc_host;

typedef struct {
    pc_context *ctx;
    pc_host *host;
    conditions *target;
    uint64_t generation;
    mk_kind marker;
    const char *nested;
    unsigned calls;
    int failed;
} pc_callback;

static pc_callback g_cb;

static void pc_nop(void *arg)
{
    (void)arg;
}

static const char *pc_status_name(pc_status status)
{
    switch (status) {
    case PC_OK: return "ok";
    case PC_INVALID_REQUEST: return "invalid_request";
    case PC_REENTRANT: return "reentrant";
    case PC_QUARANTINED: return "quarantined";
    case PC_UNKNOWN_TARGET: return "unknown_target";
    case PC_NO_ENTRY: return "no_entry";
    case PC_RETURN_UNKNOWN: return "return_unknown";
    case PC_STORAGE_NOT_CLEARED: return "storage_not_cleared";
    case PC_NO_MAP: return "no_map";
    case PC_NO_OUTPUT: return "no_output";
    case PC_WINDOW_MISMATCH: return "window_mismatch";
    case PC_MOCK_MARKER: return "mock_marker";
    case PC_MARKER_FAILED: return "marker_failed";
    case PC_ACQUIRED: return "acquired";
    case PC_REUSED: return "reused";
    case PC_VALID: return "valid";
    case PC_CLOSED: return "closed";
    case PC_HELD: return "held";
    case PC_IDLE: return "idle";
    case PC_INVALID_POLICY: return "invalid_policy";
    case PC_BLOCKED: return "blocked";
    case PC_NO_WINDOW: return "no_window";
    case PC_MAIN_UNAVAILABLE: return "main_unavailable";
    case PC_LOW_UNAVAILABLE: return "low_unavailable";
    case PC_RETRY_LIMIT: return "retry_limit";
    case PC_CLEANUP_FAILED: return "cleanup_failed";
    case PC_ROLLBACK_FAILED: return "rollback_failed";
    case PC_OWNERSHIP_UNKNOWN: return "ownership_unknown";
    case PC_SERVICE_ERROR: return "service_error";
    case PC_FULL: return "full";
    case PC_EXHAUSTED: return "exhausted";
    default: return "invalid_request";
    }
}

static const char *pc_phase_name(pc_phase phase)
{
    switch (phase) {
    case PC_REENTER: return "reenter";
    case PC_QUARANTINE: return "quarantine";
    case PC_PRECHECK: return "precheck";
    case PC_ACQUIRE: return "acquire";
    case PC_REGIONS: return "regions";
    case PC_SIMULATE: return "simulate";
    case PC_CHECK: return "check";
    case PC_OWNERSHIP: return "ownership";
    case PC_RETAIN: return "retain";
    case PC_CLEANUP: return "cleanup";
    default: return "precheck";
    }
}

static const char *pc_state_name(pw_state state)
{
    if (state == PW_HELD) {
        return "held";
    }
    if (state == PW_QUARANTINED) {
        return "quarantined";
    }
    return "idle";
}

static const char *pw_close_name(pw_status status)
{
    if (status == PW_CLOSED) {
        return "closed";
    }
    if (status == PW_ISOLATED) {
        return "quarantined";
    }
    if (status == PW_CLEANUP_FAILED) {
        return "cleanup_failed";
    }
    if (status == PW_OWNERSHIP_UNKNOWN) {
        return "ownership_unknown";
    }
    if (status == PW_EMPTY) {
        return "idle";
    }
    return "invalid_request";
}

static int pc_parse_u64(const char *text, uint64_t *out)
{
    uint64_t value = 0;
    size_t i;
    if (text[0] == '\0') {
        return 0;
    }
    if (text[0] == '0' && text[1] != '\0') {
        return 0;
    }
    for (i = 0; text[i] != '\0'; i++) {
        unsigned digit;
        if (text[i] < '0' || text[i] > '9') {
            return 0;
        }
        digit = (unsigned)(text[i] - '0');
        if (value > (UINT64_C(0xFFFFFFFFFFFFFFFF) - digit) / 10u) {
            return 0;
        }
        value = value * 10u + digit;
    }
    *out = value;
    return 1;
}

static int pc_split(char *line, char **tok, int max)
{
    int n = 0;
    char *p = line;
    if (line[0] == '\0' || line[0] == ' ') {
        return -1;
    }
    while (*p != '\0') {
        if ((unsigned char)*p < 32u || (unsigned char)*p > 126u) {
            return -1;
        }
        if (n >= max) {
            return -1;
        }
        tok[n++] = p;
        while (*p != '\0' && *p != ' ') {
            if ((unsigned char)*p < 32u || (unsigned char)*p > 126u) {
                return -1;
            }
            p++;
        }
        if (*p == ' ') {
            *p = '\0';
            p++;
            if (*p == '\0' || *p == ' ') {
                return -1;
            }
        }
    }
    return n;
}

static int pc_parse_fault(const char *text, pc_rel_phase *phase, pc_fault_kind *kind)
{
    *phase = PC_REL_NONE;
    *kind = PC_FAULT_NONE;
    if (strcmp(text, "NONE") == 0) {
        return 1;
    }
    if (strncmp(text, "LOW_", 4) == 0) {
        *phase = PC_REL_LOW;
        text += 4;
    } else if (strncmp(text, "MAIN_", 5) == 0) {
        *phase = PC_REL_MAIN;
        text += 5;
    } else if (strncmp(text, "ROLLBACK_", 9) == 0) {
        *phase = PC_REL_ROLLBACK;
        text += 9;
    } else {
        return 0;
    }
    if (strcmp(text, "DRIFT") == 0) {
        *kind = PC_FAULT_DRIFT;
    } else if (strcmp(text, "REPLACE") == 0) {
        *kind = PC_FAULT_REPLACE;
    } else if (strcmp(text, "LOST") == 0) {
        *kind = PC_FAULT_LOST;
    } else if (strcmp(text, "FROZEN") == 0) {
        *kind = PC_FAULT_FROZEN;
    } else {
        return 0;
    }
    return 1;
}

static void pc_note_op(pc_host *host, char op)
{
    if (host->op_count + 1u < sizeof(host->ops)) {
        host->ops[host->op_count++] = op;
        host->ops[host->op_count] = '\0';
    }
}

static px_status host_read(void *arg, px_view *out)
{
    pc_host *host = (pc_host *)arg;
    host->service_calls++;
    return px_read(host->session, out);
}

static px_reply host_at(void *arg, uint64_t base, uint64_t pages, uint64_t key)
{
    pc_host *host = (pc_host *)arg;
    px_reply reply;
    host->service_calls++;
    pc_note_op(host, 'A');
    host->saw_max = 0;
    host->max_failed = 0;
    reply = px_at(host->session, base, pages, key);
    if (reply.status == PX_OK) {
        host->held = 1;
        host->main_handle = reply.handle;
        host->main_base = reply.base;
        host->main_pages = pages;
        host->have_main = 1;
    }
    return reply;
}

static px_reply host_max(void *arg, uint64_t limit, uint64_t pages, uint64_t key,
                         const px_range *exclude, size_t count)
{
    pc_host *host = (pc_host *)arg;
    px_reply reply;
    host->service_calls++;
    pc_note_op(host, 'M');
    host->saw_max = 1;
    reply = px_max(host->session, limit, pages, key, exclude, count);
    if (reply.status == PX_OK) {
        host->held = 2;
        host->low_handle = reply.handle;
        host->low_base = reply.base;
        host->low_pages = pages;
        host->max_failed = 0;
    } else {
        host->max_failed = 1;
    }
    return reply;
}

static pc_rel_phase host_release_phase(const pc_host *host)
{
    if (host->held >= 2) {
        return PC_REL_LOW;
    }
    if (host->saw_max && host->max_failed && host->held == 1) {
        return PC_REL_ROLLBACK;
    }
    return PC_REL_MAIN;
}

static int host_inject(pc_host *host, uint64_t base, uint64_t pages, px_handle handle)
{
    px_view view;
    px_reply reply;
    if (px_read(host->session, &view) != PX_OK) {
        return 0;
    }
    if (host->want_kind == PC_FAULT_DRIFT) {
        reply = px_at(host->session, PC_DRIFT_BASE, 1, view.key);
        return reply.status == PX_OK;
    }
    if (host->want_kind == PC_FAULT_REPLACE) {
        reply = px_release(host->session, base, pages, view.key, handle);
        if (reply.status != PX_OK) {
            return 0;
        }
        if (px_read(host->session, &view) != PX_OK) {
            return 0;
        }
        reply = px_at(host->session, base, pages, view.key);
        return reply.status == PX_OK;
    }
    return 1;
}

static px_reply host_release(void *arg, uint64_t base, uint64_t pages, uint64_t key, px_handle handle)
{
    pc_host *host = (pc_host *)arg;
    pc_rel_phase phase = host_release_phase(host);
    px_reply reply;
    int low = phase == PC_REL_LOW;
    px_handle expected = low ? host->low_handle : host->main_handle;
    host->service_calls++;
    if (!host->held || base != (low ? host->low_base : host->main_base)
        || pages != (low ? host->low_pages : host->main_pages)
        || handle.session != expected.session || handle.serial != expected.serial) {
        host->bad_release = 1;
        reply.status = PX_INVALID_REQUEST;
        reply.key = key;
        reply.base = 0;
        reply.handle.session = 0;
        reply.handle.serial = 0;
        return reply;
    }
    pc_note_op(host, 'R');
    if (host->fault_armed && !host->fault_hit && phase == host->want_phase) {
        if (host->want_kind == PC_FAULT_DRIFT || host->want_kind == PC_FAULT_REPLACE) {
            if (!host_inject(host, base, pages, handle)) {
                reply.status = PX_INVALID_REQUEST;
                reply.key = key;
                reply.base = 0;
                reply.handle.session = 0;
                reply.handle.serial = 0;
                return reply;
            }
            host->fault_hit = 1;
            reply = px_release(host->session, base, pages, key, handle);
        } else {
            reply = px_release(host->session, base, pages, key, handle);
            host->fault_hit = reply.status == PX_OK;
            if (reply.status == PX_OK && host->want_kind == PC_FAULT_LOST) {
                reply.status = PX_UNAVAILABLE;
                reply.base = 0;
                reply.handle.session = 0;
                reply.handle.serial = 0;
            } else if (reply.status == PX_OK && host->want_kind == PC_FAULT_FROZEN) {
                reply.key = key;
            }
        }
    } else {
        reply = px_release(host->session, base, pages, key, handle);
    }
    if (reply.status == PX_OK && host->held > 0) {
        host->held -= 1u;
    }
    return reply;
}

static void host_reset_step(pc_host *host)
{
    host->op_count = 0;
    host->ops[0] = '\0';
    host->bad_release = 0;
}

static void host_arm_fault(pc_host *host, pc_rel_phase phase, pc_fault_kind kind)
{
    host->want_phase = phase;
    host->want_kind = kind;
    host->fault_armed = kind != PC_FAULT_NONE;
    host->fault_hit = 0;
    host->saw_max = 0;
    host->max_failed = 0;
}

static span pc_span(page_t start, page_t end)
{
    span item;
    item.start = start;
    item.end = end;
    return item;
}

static int pc_fill_profile(const char *name, conditions *target, span *memory)
{
    memory[0] = pc_span(8, 16);
    memory[1] = pc_span(16, 18);
    target->board = SYNTHETIC;
    target->entry = 1;
    target->returns = 1;
    target->writes = 0;
    target->output = 1;
    target->memory = memory;
    target->count = 2;
    target->requested = pc_span(10, 12);
    target->reserved = pc_span(8, 10);
    target->payload = pc_span(12, 14);
    if (strcmp(name, "GOOD") == 0) {
        return 1;
    }
    if (strcmp(name, "BOARD") == 0) {
        target->board = CAIMAN_MP;
        return 1;
    }
    if (strcmp(name, "OTHER") == 0) {
        target->board = UNKNOWN_BOARD;
        return 1;
    }
    if (strcmp(name, "ENTRY") == 0) {
        target->entry = 0;
        return 1;
    }
    if (strcmp(name, "RETURN") == 0) {
        target->returns = 0;
        return 1;
    }
    if (strcmp(name, "WRITE") == 0) {
        target->writes = 1;
        return 1;
    }
    if (strcmp(name, "OUTPUT") == 0) {
        target->output = 0;
        return 1;
    }
    if (strcmp(name, "MAP") == 0) {
        target->memory = 0;
        target->count = 0;
        return 1;
    }
    if (strcmp(name, "OVERLAP") == 0) {
        memory[0] = pc_span(8, 17);
        memory[1] = pc_span(16, 18);
        return 1;
    }
    if (strcmp(name, "RESERVED") == 0) {
        target->reserved = pc_span(10, 11);
        return 1;
    }
    if (strcmp(name, "PAYLOAD") == 0) {
        target->payload = pc_span(11, 14);
        return 1;
    }
    if (strcmp(name, "MOVE") == 0) {
        target->payload = pc_span(13, 15);
        return 1;
    }
    if (strcmp(name, "SHORT") == 0) {
        target->requested = pc_span(10, 11);
        return 1;
    }
    if (strcmp(name, "NOLOW") == 0) {
        target->count = 1;
        return 1;
    }
    if (strcmp(name, "LOWRES") == 0) {
        target->reserved = pc_span(16, 18);
        return 1;
    }
    if (strcmp(name, "LOWPAY") == 0) {
        target->payload = pc_span(16, 18);
        return 1;
    }
    if (strcmp(name, "ZERO") == 0) {
        memory[0] = pc_span(0, 4);
        memory[1] = pc_span(16, 18);
        target->requested = pc_span(0, 2);
        return 1;
    }
    if (strcmp(name, "END") == 0) {
        target->requested = pc_span(10, PC_PAGE_LIMIT);
        return 1;
    }
    if (strcmp(name, "EMPTY") == 0) {
        target->payload = pc_span(12, 12);
        return 1;
    }
    return 0;
}

static int pc_parse_marker(const char *text, mk_kind *kind)
{
    if (strcmp(text, "OK") == 0) {
        *kind = MK_OK;
    } else if (strcmp(text, "FAIL") == 0) {
        *kind = MK_FAIL;
    } else if (strcmp(text, "ABSENT") == 0) {
        *kind = MK_ABSENT;
    } else if (strcmp(text, "REENTER") == 0) {
        *kind = MK_REENTER;
    } else if (strcmp(text, "DROP") == 0) {
        *kind = MK_DROP;
    } else if (strcmp(text, "REPLACE") == 0) {
        *kind = MK_REPLACE;
    } else if (strcmp(text, "SWAP") == 0) {
        *kind = MK_SWAP;
    } else {
        return 0;
    }
    return 1;
}

static int unexpected_marker(void)
{
    g_cb.failed = 1;
    return 0;
}

static int marker_action(void)
{
    pc_callback *cb = &g_cb;
    pc_result nested;
    px_view view;
    px_reply reply;
    if (cb->marker == MK_REENTER) {
        unsigned before = cb->host->service_calls;
        pc_status inner = pc_run(cb->ctx, cb->target, cb->generation, 0, unexpected_marker, &nested);
        if (inner != PC_REENTRANT || nested.status != inner || !cb->ctx->busy
            || nested.count != 1 || nested.events[0].phase != PC_REENTER
            || nested.events[0].status != inner || nested.marker_calls || nested.returned_to_mock
            || nested.allow_pack || nested.fallback_allowed || before != cb->host->service_calls) {
            return 0;
        }
        cb->nested = pc_status_name(inner);
        return 1;
    }
    if (cb->marker == MK_DROP) {
        if (pw_close(&cb->ctx->lease) != PW_CLOSED) {
            return 0;
        }
        return 1;
    }
    if (cb->marker == MK_REPLACE) {
        if (pw_close(&cb->ctx->lease) != PW_CLOSED) {
            return 0;
        }
        if (pw_acquire(&cb->ctx->lease, cb->target->payload.start, cb->target->payload.end,
                       cb->generation) != PW_ACQUIRED) {
            return 0;
        }
        return 1;
    }
    if (cb->marker == MK_SWAP) {
        if (!cb->host->have_main || px_read(cb->host->session, &view) != PX_OK) {
            return 0;
        }
        reply = px_release(cb->host->session, cb->host->main_base, cb->host->main_pages,
                           view.key, cb->host->main_handle);
        if (reply.status != PX_OK || px_read(cb->host->session, &view) != PX_OK) {
            return 0;
        }
        reply = px_at(cb->host->session, cb->host->main_base, cb->host->main_pages, view.key);
        if (reply.status != PX_OK) {
            return 0;
        }
        cb->host->main_handle = reply.handle;
        return 1;
    }
    return 1;
}

static int host_marker(void)
{
    if (++g_cb.calls != 1 || !marker_action()) {
        g_cb.failed = 1;
        return 0;
    }
    return g_cb.marker != MK_FAIL;
}

static int pc_print_tail(pc_host *host, pw_lease *lease, const char *status,
                         unsigned calls, unsigned returned, const char *nested,
                         const pc_result *result)
{
    pw_view snap;
    px_view actual;
    px_status read_status;
    size_t i;
    if (host->bad_release || pw_snapshot(lease, &snap) != PW_READY) {
        return 0;
    }
    if (result != 0) {
        const pw_view *reported = &result->snapshot;
        if (reported->state != snap.state || reported->key != snap.key
            || reported->count != snap.count || result->count > PC_MAX_EVENTS) {
            return 0;
        }
        for (i = 0; i < 2; ++i) {
            if (reported->pending[i].base != snap.pending[i].base
                || reported->pending[i].pages != snap.pending[i].pages) {
                return 0;
            }
        }
    }
    read_status = px_read(host->session, &actual);
    if (read_status != PX_OK && read_status != PX_BLOCKED) {
        return 0;
    }
    printf("%s %s %llu %llu ", status, pc_state_name(snap.state),
           (unsigned long long)snap.key, (unsigned long long)actual.key);
    if (host->op_count == 0) {
        printf("-");
    } else {
        printf("%s", host->ops);
    }
    printf(" %llu", (unsigned long long)snap.count);
    for (i = 0; i < snap.count; i++) {
        printf(" %llu %llu",
               (unsigned long long)snap.pending[i].base,
               (unsigned long long)snap.pending[i].pages);
    }
    printf(" %llu", (unsigned long long)actual.count);
    for (i = 0; i < actual.count; i++) {
        printf(" %llu %llu",
               (unsigned long long)actual.free[i].lo,
               (unsigned long long)actual.free[i].hi);
    }
    printf(" %u %u %s ", calls, returned, nested);
    if (result == 0 || result->count == 0) {
        printf("-");
    } else {
        for (i = 0; i < result->count; i++) {
            if (i > 0) {
                printf(",");
            }
            printf("%s.%s", pc_phase_name(result->events[i].phase),
                   pc_status_name(result->events[i].status));
        }
    }
    printf(" %u %u\n", result ? result->allow_pack : 0u, result ? result->fallback_allowed : 0u);
    return 1;
}

static int pc_fail(unsigned line, const char *kind)
{
    fprintf(stderr, "%u %s\n", line, kind);
    return 2;
}

static int pc_read_line(char *buf, size_t cap, int *truncated, int *too_long)
{
    size_t n = 0;
    int ch;
    *truncated = 0;
    *too_long = 0;
    while ((ch = getchar()) != EOF) {
        if (ch == '\n') {
            if (n > 0 && buf[n - 1] == '\r') {
                n--;
            }
            *too_long = n > PC_LINE;
            buf[n] = '\0';
            return 1;
        }
        if (ch == '\0') {
            return -1;
        }
        if (n + 1u >= cap) {
            *too_long = 1;
            while ((ch = getchar()) != EOF && ch != '\n') {
            }
            buf[0] = '\0';
            return 1;
        }
        buf[n++] = (char)ch;
    }
    if (n > 0) {
        *truncated = 1;
        buf[n] = '\0';
        return 1;
    }
    return 0;
}

int main(void)
{
    char line[PC_LINE + 4];
    char *tok[PC_TOK];
    unsigned lineno = 0;
    int have_group = 0;
    int saw_input = 0;
    px_session session;
    pc_context ctx;
    pc_host host;
    pw_ops ops;
    px_guard guard;
    px_range banks[PX_BANKS];
    span memory[2];
    conditions target;

    memset(&ctx, 0, sizeof(ctx));
    memset(&host, 0, sizeof(host));
    guard.arg = 0;
    guard.enter = pc_nop;
    guard.leave = pc_nop;

    for (;;) {
        int truncated = 0;
        int too_long = 0;
        int ntok;
        int got = pc_read_line(line, sizeof(line), &truncated, &too_long);
        if (!got) {
            break;
        }
        lineno++;
        saw_input = 1;
        if (got < 0) {
            return pc_fail(lineno, "syntax");
        }
        if (too_long) {
            return pc_fail(lineno, "long");
        }
        if (truncated) {
            return pc_fail(lineno, "truncated");
        }
        ntok = pc_split(line, tok, PC_TOK);
        if (ntok < 1) {
            return pc_fail(lineno, "syntax");
        }
        if (strcmp(tok[0], "INIT") == 0) {
            uint64_t n;
            uint64_t align_pages;
            uint64_t min_pages;
            uint64_t max_pages;
            uint64_t ceiling;
            uint64_t low_pages;
            uint64_t low_limit;
            uint64_t k;
            size_t i;
            int expect;
            pw_policy policy;
            if (ntok < 2 || !pc_parse_u64(tok[1], &n) || n > 8) {
                return pc_fail(lineno, "init");
            }
            expect = 9 + (int)(2u * n);
            if (ntok < expect || !pc_parse_u64(tok[8 + 2 * (int)n], &k) || k > 7) {
                return pc_fail(lineno, "init");
            }
            expect = 9 + (int)(2u * n) + (int)(2u * k);
            if (ntok != expect) {
                return pc_fail(lineno, "init");
            }
            for (i = 0; i < (size_t)n; i++) {
                if (!pc_parse_u64(tok[2 + 2 * (int)i], &banks[i].lo)
                    || !pc_parse_u64(tok[3 + 2 * (int)i], &banks[i].hi)) {
                    return pc_fail(lineno, "init");
                }
            }
            if (!pc_parse_u64(tok[2 + 2 * (int)n], &align_pages)
                || !pc_parse_u64(tok[3 + 2 * (int)n], &min_pages)
                || !pc_parse_u64(tok[4 + 2 * (int)n], &max_pages)
                || !pc_parse_u64(tok[5 + 2 * (int)n], &ceiling)
                || !pc_parse_u64(tok[6 + 2 * (int)n], &low_pages)
                || !pc_parse_u64(tok[7 + 2 * (int)n], &low_limit)) {
                return pc_fail(lineno, "init");
            }
            memset(&policy, 0, sizeof(policy));
            policy.align_pages = align_pages;
            policy.min_pages = min_pages;
            policy.max_pages = max_pages;
            policy.ceiling = ceiling;
            policy.low_pages = low_pages;
            policy.low_limit = low_limit;
            policy.count = (size_t)k;
            for (i = 0; i < (size_t)k; i++) {
                if (!pc_parse_u64(tok[9 + 2 * (int)n + 2 * (int)i], &policy.exclude[i].lo)
                    || !pc_parse_u64(tok[10 + 2 * (int)n + 2 * (int)i], &policy.exclude[i].hi)) {
                    return pc_fail(lineno, "init");
                }
            }
            if (n == 0) {
                if (px_init(&session, (uint64_t)lineno + 1u, 0, 0, guard) != PX_BLOCKED) {
                    return pc_fail(lineno, "init");
                }
            } else if (px_init(&session, (uint64_t)lineno + 1u, banks, (size_t)n, guard) != PX_OK) {
                return pc_fail(lineno, "init");
            }
            memset(&ctx, 0, sizeof(ctx));
            memset(&host, 0, sizeof(host));
            host.session = &session;
            ops.arg = &host;
            ops.read = host_read;
            ops.at = host_at;
            ops.max = host_max;
            ops.release = host_release;
            if (pw_init(&ctx.lease, &policy, &ops) != PW_READY) {
                return pc_fail(lineno, "init");
            }
            have_group = 1;
            host_reset_step(&host);
            if (!pc_print_tail(&host, &ctx.lease, "ready", 0, 0, "-", 0)) {
                return 1;
            }
            continue;
        }
        if (!have_group) {
            return pc_fail(lineno, "init");
        }
        host_reset_step(&host);
        if (strcmp(tok[0], "RUN") == 0) {
            uint64_t generation;
            uint64_t keep;
            mk_kind marker;
            pc_rel_phase phase;
            pc_fault_kind kind;
            pc_result result;
            int (*fn)(void);
            if (ntok != 6 || !pc_parse_u64(tok[2], &generation) || !pc_parse_u64(tok[3], &keep)) {
                return pc_fail(lineno, "syntax");
            }
            if (keep > 2) {
                return pc_fail(lineno, "syntax");
            }
            if (!pc_fill_profile(tok[1], &target, memory)) {
                return pc_fail(lineno, "profile");
            }
            if (!pc_parse_marker(tok[4], &marker)) {
                return pc_fail(lineno, "marker");
            }
            if (!pc_parse_fault(tok[5], &phase, &kind)) {
                return pc_fail(lineno, "fault");
            }
            host_arm_fault(&host, phase, kind);
            memset(&g_cb, 0, sizeof(g_cb));
            g_cb.ctx = &ctx;
            g_cb.host = &host;
            g_cb.target = &target;
            g_cb.generation = generation;
            g_cb.marker = marker;
            g_cb.nested = "-";
            fn = marker == MK_ABSENT ? 0 : host_marker;
            unsigned before = host.service_calls;
            pc_status rc = pc_run(&ctx, &target, generation, (unsigned)keep, fn, &result);
            if (rc != result.status || ctx.busy || g_cb.failed || g_cb.calls != result.marker_calls
                || (rc == PC_QUARANTINED && before != host.service_calls)) {
                return 1;
            }
            if (host.fault_armed && !host.fault_hit) {
                return 1;
            }
            if (!pc_print_tail(&host, &ctx.lease, pc_status_name(result.status),
                               result.marker_calls, result.returned_to_mock, g_cb.nested, &result)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "SNAP") == 0) {
            if (ntok != 1) {
                return pc_fail(lineno, "syntax");
            }
            if (!pc_print_tail(&host, &ctx.lease, "snapshot", 0, 0, "-", 0)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "TAKE") == 0) {
            uint64_t base;
            uint64_t pages;
            px_view view;
            px_reply reply;
            if (ntok != 3 || !pc_parse_u64(tok[1], &base) || !pc_parse_u64(tok[2], &pages)) {
                return pc_fail(lineno, "syntax");
            }
            if (px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_at(&session, base, pages, view.key);
            if (reply.status != PX_OK) {
                return 1;
            }
            if (!pc_print_tail(&host, &ctx.lease, "taken", 0, 0, "-", 0)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "SWAP") == 0) {
            px_view view;
            px_reply reply;
            if (ntok != 1) {
                return pc_fail(lineno, "syntax");
            }
            if (!host.have_main || px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_release(&session, host.main_base, host.main_pages, view.key, host.main_handle);
            if (reply.status != PX_OK || px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_at(&session, host.main_base, host.main_pages, view.key);
            if (reply.status != PX_OK) {
                return 1;
            }
            host.main_handle = reply.handle;
            if (!pc_print_tail(&host, &ctx.lease, "swapped", 0, 0, "-", 0)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "CLOSE") == 0) {
            pc_rel_phase phase;
            pc_fault_kind kind;
            pw_status status;
            if (ntok != 2) {
                return pc_fail(lineno, "syntax");
            }
            if (!pc_parse_fault(tok[1], &phase, &kind)) {
                return pc_fail(lineno, "fault");
            }
            host_arm_fault(&host, phase, kind);
            status = pw_close(&ctx.lease);
            if (host.fault_armed && !host.fault_hit) {
                return 1;
            }
            if (!pc_print_tail(&host, &ctx.lease, pw_close_name(status), 0, 0, "-", 0)) {
                return 1;
            }
            continue;
        }
        return pc_fail(lineno, "command");
    }
    if (ferror(stdin) || fflush(stdout) == EOF) {
        return 1;
    }
    if (!saw_input) {
        return pc_fail(1, "init");
    }
    return 0;
}
