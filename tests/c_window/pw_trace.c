/* Protocol runner and fault adapter for the C dual-window lease. Host I/O only. */
#include "pixel_window.h"

#include <stdio.h>
#include <string.h>

#define PW_LINE 1024
#define PW_TOK 40
#define PW_DRIFT_BASE UINT64_C(57344)

typedef enum {
    PW_FAULT_NONE = 0,
    PW_FAULT_DRIFT,
    PW_FAULT_REPLACE,
    PW_FAULT_LOST,
    PW_FAULT_FROZEN
} pw_fault_kind;

typedef enum {
    PW_PHASE_NONE = 0,
    PW_PHASE_LOW,
    PW_PHASE_MAIN,
    PW_PHASE_ROLLBACK
} pw_phase;

typedef struct {
    px_session *session;
    char ops[8];
    size_t op_count;
    size_t held;
    int saw_max;
    int max_failed;
    pw_phase want_phase;
    pw_fault_kind want_kind;
    int fault_armed;
    int fault_hit;
    px_handle main_handle;
    uint64_t main_base;
    uint64_t main_pages;
    int have_main;
    int bad_release;
    px_handle low_handle;
    uint64_t low_base;
    uint64_t low_pages;
} pw_host;

static void pw_nop(void *arg)
{
    (void)arg;
}

static const char *pw_status_name(pw_status status)
{
    switch (status) {
    case PW_READY: return "ready";
    case PW_ACQUIRED: return "acquired";
    case PW_REUSED: return "reused";
    case PW_VALID: return "valid";
    case PW_CLOSED: return "closed";
    case PW_EMPTY: return "idle";
    case PW_INVALID_REQUEST: return "invalid_request";
    case PW_INVALID_POLICY: return "invalid_policy";
    case PW_BLOCKED: return "blocked";
    case PW_NO_WINDOW: return "no_window";
    case PW_MAIN_UNAVAILABLE: return "main_unavailable";
    case PW_LOW_UNAVAILABLE: return "low_unavailable";
    case PW_RETRY_LIMIT: return "retry_limit";
    case PW_CLEANUP_FAILED: return "cleanup_failed";
    case PW_ROLLBACK_FAILED: return "rollback_failed";
    case PW_OWNERSHIP_UNKNOWN: return "ownership_unknown";
    case PW_ISOLATED: return "quarantined";
    case PW_SERVICE_ERROR: return "service_error";
    case PW_FULL: return "full";
    case PW_EXHAUSTED: return "exhausted";
    default: return "invalid_request";
    }
}

static const char *pw_state_name(pw_state state)
{
    if (state == PW_HELD) {
        return "held";
    }
    if (state == PW_QUARANTINED) {
        return "quarantined";
    }
    return "idle";
}

static int pw_parse_u64(const char *text, uint64_t *out)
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

static int pw_split(char *line, char **tok, int max)
{
    int n = 0;
    char *p = line;
    if (line[0] == '\0' || line[0] == ' ') {
        return -1;
    }
    while (*p != '\0') {
        if (n >= max) {
            return -1;
        }
        tok[n++] = p;
        while (*p != '\0' && *p != ' ') {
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

static int pw_parse_fault(const char *text, pw_phase *phase, pw_fault_kind *kind)
{
    *phase = PW_PHASE_NONE;
    *kind = PW_FAULT_NONE;
    if (strcmp(text, "NONE") == 0) {
        return 1;
    }
    if (strncmp(text, "LOW_", 4) == 0) {
        *phase = PW_PHASE_LOW;
        text += 4;
    } else if (strncmp(text, "MAIN_", 5) == 0) {
        *phase = PW_PHASE_MAIN;
        text += 5;
    } else if (strncmp(text, "ROLLBACK_", 9) == 0) {
        *phase = PW_PHASE_ROLLBACK;
        text += 9;
    } else {
        return 0;
    }
    if (strcmp(text, "DRIFT") == 0) {
        *kind = PW_FAULT_DRIFT;
    } else if (strcmp(text, "REPLACE") == 0) {
        *kind = PW_FAULT_REPLACE;
    } else if (strcmp(text, "LOST") == 0) {
        *kind = PW_FAULT_LOST;
    } else if (strcmp(text, "FROZEN") == 0) {
        *kind = PW_FAULT_FROZEN;
    } else {
        return 0;
    }
    return 1;
}

static void pw_note_op(pw_host *host, char op)
{
    if (host->op_count + 1u < sizeof(host->ops)) {
        host->ops[host->op_count++] = op;
        host->ops[host->op_count] = '\0';
    }
}

static px_status host_read(void *arg, px_view *out)
{
    pw_host *host = (pw_host *)arg;
    return px_read(host->session, out);
}

static px_reply host_at(void *arg, uint64_t base, uint64_t pages, uint64_t key)
{
    pw_host *host = (pw_host *)arg;
    px_reply reply;
    pw_note_op(host, 'A');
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
    pw_host *host = (pw_host *)arg;
    px_reply reply;
    pw_note_op(host, 'M');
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

static pw_phase host_release_phase(const pw_host *host)
{
    if (host->held >= 2) {
        return PW_PHASE_LOW;
    }
    if (host->saw_max && host->max_failed && host->held == 1) {
        return PW_PHASE_ROLLBACK;
    }
    return PW_PHASE_MAIN;
}

static int host_inject(pw_host *host, uint64_t base, uint64_t pages, px_handle handle)
{
    px_view view;
    px_reply reply;
    if (px_read(host->session, &view) != PX_OK) {
        return 0;
    }
    if (host->want_kind == PW_FAULT_DRIFT) {
        reply = px_at(host->session, PW_DRIFT_BASE, 1, view.key);
        return reply.status == PX_OK;
    }
    if (host->want_kind == PW_FAULT_REPLACE) {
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
    pw_host *host = (pw_host *)arg;
    pw_phase phase = host_release_phase(host);
    px_reply reply;
    int low = phase == PW_PHASE_LOW;
    px_handle expected = low ? host->low_handle : host->main_handle;
    if (!host->held || base != (low ? host->low_base : host->main_base)
        || pages != (low ? host->low_pages : host->main_pages)
        || handle.session != expected.session || handle.serial != expected.serial) {
        host->bad_release = 1;
        return (px_reply){.status = PX_INVALID_REQUEST};
    }
    pw_note_op(host, 'R');
    if (host->fault_armed && !host->fault_hit && phase == host->want_phase) {
        host->fault_hit = 1;
        if (host->want_kind == PW_FAULT_DRIFT || host->want_kind == PW_FAULT_REPLACE) {
            if (!host_inject(host, base, pages, handle)) {
                host->fault_hit = 0;
                reply.status = PX_INVALID_REQUEST;
                reply.key = key;
                reply.base = 0;
                reply.handle.session = 0;
                reply.handle.serial = 0;
                return reply;
            }
            reply = px_release(host->session, base, pages, key, handle);
        } else {
            reply = px_release(host->session, base, pages, key, handle);
            host->fault_hit = reply.status == PX_OK;
            if (reply.status == PX_OK && host->want_kind == PW_FAULT_LOST) {
                reply.status = PX_UNAVAILABLE;
                reply.base = 0;
                reply.handle.session = 0;
                reply.handle.serial = 0;
            } else if (reply.status == PX_OK && host->want_kind == PW_FAULT_FROZEN) {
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

static void host_reset_step(pw_host *host)
{
    host->op_count = 0;
    host->ops[0] = '\0';
}

static void host_arm_fault(pw_host *host, pw_phase phase, pw_fault_kind kind)
{
    host->want_phase = phase;
    host->want_kind = kind;
    host->fault_armed = kind != PW_FAULT_NONE;
    host->fault_hit = 0;
    host->saw_max = 0;
    host->max_failed = 0;
}

static int pw_print_step(const char *status, pw_lease *lease, pw_host *host)
{
    pw_view snap;
    px_view actual;
    px_status read_status;
    size_t i;
    if (host->bad_release || pw_snapshot(lease, &snap) != PW_READY) {
        return 0;
    }
    read_status = px_read(host->session, &actual);
    if (read_status != PX_OK && read_status != PX_BLOCKED) {
        return 0;
    }
    printf("%s %s %llu %llu ", status, pw_state_name(snap.state),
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
    printf("\n");
    return 1;
}

static int pw_fail(unsigned line, const char *kind)
{
    fprintf(stderr, "%u %s\n", line, kind);
    return 2;
}

static int pw_read_line(char *buf, size_t cap, int *truncated, int *too_long)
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
            *too_long = n > PW_LINE;
            buf[n] = '\0';
            return 1;
        }
        if (n + 1u >= cap) {
            *too_long = 1;
            while ((ch = getchar()) != EOF && ch != '\n') {
            }
            buf[0] = '\0';
            return 1;
        }
        if (ch == 0) {
            return -1;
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
    char line[PW_LINE + 2];
    char *tok[PW_TOK];
    unsigned lineno = 0;
    int have_group = 0;
    int saw_input = 0;
    px_session session;
    pw_lease lease;
    pw_host host;
    pw_ops ops;
    px_guard guard;
    px_range banks[PX_BANKS];

    memset(&lease, 0, sizeof(lease));
    memset(&host, 0, sizeof(host));
    guard.arg = 0;
    guard.enter = pw_nop;
    guard.leave = pw_nop;

    for (;;) {
        int truncated = 0;
        int too_long = 0;
        int ntok;
        int got = pw_read_line(line, sizeof(line), &truncated, &too_long);
        if (!got) {
            break;
        }
        lineno++;
        saw_input = 1;
        if (got < 0) {
            return pw_fail(lineno, "syntax");
        }
        if (too_long) {
            return pw_fail(lineno, "long");
        }
        if (truncated) {
            return pw_fail(lineno, "truncated");
        }
        ntok = pw_split(line, tok, PW_TOK);
        if (ntok < 1) {
            return pw_fail(lineno, "syntax");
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
            if (ntok < 2 || !pw_parse_u64(tok[1], &n) || n > 8) {
                return pw_fail(lineno, "init");
            }
            expect = 9 + (int)(2u * n);
            if (ntok < expect || !pw_parse_u64(tok[2 + 2 * (int)n + 6], &k) || k > 7) {
                return pw_fail(lineno, "init");
            }
            expect = 9 + (int)(2u * n) + (int)(2u * k);
            if (ntok != expect) {
                return pw_fail(lineno, "init");
            }
            for (i = 0; i < (size_t)n; i++) {
                if (!pw_parse_u64(tok[2 + 2 * (int)i], &banks[i].lo)
                    || !pw_parse_u64(tok[3 + 2 * (int)i], &banks[i].hi)) {
                    return pw_fail(lineno, "init");
                }
            }
            if (!pw_parse_u64(tok[2 + 2 * (int)n], &align_pages)
                || !pw_parse_u64(tok[3 + 2 * (int)n], &min_pages)
                || !pw_parse_u64(tok[4 + 2 * (int)n], &max_pages)
                || !pw_parse_u64(tok[5 + 2 * (int)n], &ceiling)
                || !pw_parse_u64(tok[6 + 2 * (int)n], &low_pages)
                || !pw_parse_u64(tok[7 + 2 * (int)n], &low_limit)) {
                return pw_fail(lineno, "init");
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
                if (!pw_parse_u64(tok[9 + 2 * (int)n + 2 * (int)i], &policy.exclude[i].lo)
                    || !pw_parse_u64(tok[10 + 2 * (int)n + 2 * (int)i], &policy.exclude[i].hi)) {
                    return pw_fail(lineno, "init");
                }
            }
            if (n == 0) {
                if (px_init(&session, (uint64_t)lineno + 1u, 0, 0, guard) != PX_BLOCKED) {
                    return pw_fail(lineno, "init");
                }
            } else if (px_init(&session, (uint64_t)lineno + 1u, banks, (size_t)n, guard) != PX_OK) {
                return pw_fail(lineno, "init");
            }
            memset(&lease, 0, sizeof(lease));
            memset(&host, 0, sizeof(host));
            host.session = &session;
            ops.arg = &host;
            ops.read = host_read;
            ops.at = host_at;
            ops.max = host_max;
            ops.release = host_release;
            if (pw_init(&lease, &policy, &ops) != PW_READY) {
                return pw_fail(lineno, "init");
            }
            have_group = 1;
            host_reset_step(&host);
            if (!pw_print_step("ready", &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (!have_group) {
            return pw_fail(lineno, "init");
        }
        host_reset_step(&host);
        if (strcmp(tok[0], "GET") == 0) {
            uint64_t first;
            uint64_t end;
            uint64_t generation;
            pw_phase phase;
            pw_fault_kind kind;
            pw_status status;
            if (ntok != 5 || !pw_parse_u64(tok[1], &first) || !pw_parse_u64(tok[2], &end)
                || !pw_parse_u64(tok[3], &generation)) {
                return pw_fail(lineno, "syntax");
            }
            if (!pw_parse_fault(tok[4], &phase, &kind)) {
                return pw_fail(lineno, "fault");
            }
            host_arm_fault(&host, phase, kind);
            status = pw_acquire(&lease, first, end, generation);
            if (host.fault_armed && !host.fault_hit) {
                return 1;
            }
            if (!pw_print_step(pw_status_name(status), &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "CHECK") == 0) {
            pw_status status;
            if (ntok != 1) {
                return pw_fail(lineno, "syntax");
            }
            status = pw_check(&lease);
            if (!pw_print_step(pw_status_name(status), &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "CLOSE") == 0) {
            pw_phase phase;
            pw_fault_kind kind;
            pw_status status;
            if (ntok != 2) {
                return pw_fail(lineno, "syntax");
            }
            if (!pw_parse_fault(tok[1], &phase, &kind)) {
                return pw_fail(lineno, "fault");
            }
            host_arm_fault(&host, phase, kind);
            status = pw_close(&lease);
            if (host.fault_armed && !host.fault_hit) {
                return 1;
            }
            if (!pw_print_step(pw_status_name(status), &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "SNAP") == 0) {
            if (ntok != 1) {
                return pw_fail(lineno, "syntax");
            }
            if (!pw_print_step("snapshot", &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "TAKE") == 0) {
            uint64_t base;
            uint64_t pages;
            px_view view;
            px_reply reply;
            if (ntok != 3 || !pw_parse_u64(tok[1], &base) || !pw_parse_u64(tok[2], &pages)) {
                return pw_fail(lineno, "syntax");
            }
            if (px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_at(&session, base, pages, view.key);
            if (reply.status != PX_OK) {
                return 1;
            }
            if (!pw_print_step("taken", &lease, &host)) {
                return 1;
            }
            continue;
        }
        if (strcmp(tok[0], "SWAP") == 0) {
            px_view view;
            px_reply reply;
            if (ntok != 1) {
                return pw_fail(lineno, "syntax");
            }
            if (!host.have_main) {
                return 1;
            }
            if (px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_release(&session, host.main_base, host.main_pages, view.key, host.main_handle);
            if (reply.status != PX_OK) {
                return 1;
            }
            if (px_read(&session, &view) != PX_OK) {
                return 1;
            }
            reply = px_at(&session, host.main_base, host.main_pages, view.key);
            if (reply.status != PX_OK) {
                return 1;
            }
            host.main_handle = reply.handle;
            if (!pw_print_step("swapped", &lease, &host)) {
                return 1;
            }
            continue;
        }
        return pw_fail(lineno, "command");
    }
    if (ferror(stdin) || fflush(stdout) == EOF) {
        return 1;
    }
    if (!saw_input) {
        return pw_fail(1, "init");
    }
    return 0;
}
