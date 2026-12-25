/* Protocol runner for the C owned allocator. Host I/O only. */
#include "pixel_owned.h"

#include <stdio.h>
#include <string.h>

#define PX_LINE 1024
#define PX_ALIAS 64

static void px_nop(void *arg)
{
    (void)arg;
}

static const char *px_name(px_status status)
{
    switch (status) {
    case PX_OK: return "ok";
    case PX_BLOCKED: return "blocked";
    case PX_INVALID_REQUEST: return "invalid_request";
    case PX_STALE_KEY: return "stale_key";
    case PX_UNAVAILABLE: return "unavailable";
    case PX_NOT_OWNER: return "not_owner";
    case PX_FULL: return "full";
    case PX_EXHAUSTED: return "exhausted";
    default: return "invalid_request";
    }
}

static int px_parse_u64(const char *text, uint64_t *out)
{
    uint64_t value = 0;
    size_t i = 0;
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

static int px_split(char *line, char **tok, int max)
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

static int px_print_view(px_status status, int show_base, uint64_t base, px_session *session,
                         const px_reply *reply)
{
    px_view view;
    px_status read_status;
    size_t i;
    read_status = px_read(session, &view);
    if (read_status != (view.key == 0 ? PX_BLOCKED : PX_OK)
        || (reply && reply->key != view.key)
        || (!reply && status != read_status)) {
        return 0;
    }
    printf("%s %llu ", px_name(status), (unsigned long long)view.key);
    if (show_base) {
        printf("%llu", (unsigned long long)base);
    } else {
        printf("-");
    }
    printf(" %llu", (unsigned long long)view.count);
    for (i = 0; i < view.count; i++) {
        printf(" %llu %llu",
               (unsigned long long)view.free[i].lo,
               (unsigned long long)view.free[i].hi);
    }
    return printf("\n") >= 0;
}

static int px_fail_line(unsigned long line, const char *kind)
{
    fprintf(stderr, "%lu %s\n", line, kind);
    return 2;
}

int main(void)
{
    char raw[PX_LINE + 4];
    char line[PX_LINE + 1];
    char *tok[40];
    unsigned long lineno = 0;
    int started = 0;
    uint64_t session_tag = 1;
    px_session session;
    px_handle aliases[PX_ALIAS + 1];
    int alias_used[PX_ALIAS + 1];
    px_guard guard;
    size_t i;

    guard.arg = 0;
    guard.enter = px_nop;
    guard.leave = px_nop;
    for (i = 0; i <= PX_ALIAS; i++) {
        aliases[i].session = 0;
        aliases[i].serial = 0;
        alias_used[i] = 0;
    }

    while (fgets(raw, (int)sizeof(raw), stdin) != 0) {
        size_t len;
        int ntok;
        lineno++;
        len = strlen(raw);
        if (len == 0 || raw[len - 1] != '\n') {
            if (feof(stdin)) return px_fail_line(lineno, "truncated");
            return px_fail_line(lineno, "long");
        }
        if (len > 0 && raw[len - 1] == '\n') {
            raw[--len] = '\0';
        }
        if (len > 0 && raw[len - 1] == '\r') {
            raw[--len] = '\0';
        }
        if (len > PX_LINE) {
            return px_fail_line(lineno, "long");
        }
        memcpy(line, raw, len + 1);
        ntok = px_split(line, tok, 40);
        if (ntok < 1) {
            return px_fail_line(lineno, "syntax");
        }
        if (!started && strcmp(tok[0], "INIT") != 0) {
            return px_fail_line(lineno, "init");
        }
        if (strcmp(tok[0], "INIT") == 0) {
            uint64_t count;
            px_range banks[PX_BANKS];
            px_status status;
            size_t b;
            if (ntok < 2 || !px_parse_u64(tok[1], &count)) {
                return px_fail_line(lineno, "init");
            }
            if (count == 0) {
                if (ntok != 2) {
                    return px_fail_line(lineno, "init");
                }
                status = px_init(&session, session_tag, 0, 0, guard);
            } else {
                if (count > PX_BANKS || ntok != (int)(2 + count * 2)) {
                    return px_fail_line(lineno, "init");
                }
                for (b = 0; b < (size_t)count; b++) {
                    if (!px_parse_u64(tok[2 + b * 2], &banks[b].lo)
                        || !px_parse_u64(tok[3 + b * 2], &banks[b].hi)) {
                        return px_fail_line(lineno, "init");
                    }
                }
                status = px_init(&session, session_tag, banks, (size_t)count, guard);
            }
            if (status != PX_OK && status != PX_BLOCKED) {
                return px_fail_line(lineno, "init");
            }
            for (i = 0; i <= PX_ALIAS; i++) {
                aliases[i].session = 0;
                aliases[i].serial = 0;
                alias_used[i] = 0;
            }
            started = 1;
            session_tag++;
            if (!px_print_view(status, 0, 0, &session, NULL))
                return px_fail_line(lineno, "snapshot");
            continue;
        }
        if (strcmp(tok[0], "READ") == 0) {
            px_view view;
            px_status status;
            if (ntok != 1) {
                return px_fail_line(lineno, "syntax");
            }
            status = px_read(&session, &view);
            if (!px_print_view(status, 0, 0, &session, NULL))
                return px_fail_line(lineno, "snapshot");
            continue;
        }
        if (strcmp(tok[0], "AT") == 0) {
            uint64_t alias, base, pages, key;
            px_reply reply;
            if (ntok != 5
                || !px_parse_u64(tok[1], &alias)
                || !px_parse_u64(tok[2], &base)
                || !px_parse_u64(tok[3], &pages)
                || !px_parse_u64(tok[4], &key)) {
                return px_fail_line(lineno, "syntax");
            }
            if (alias < 1 || alias > PX_ALIAS) {
                return px_fail_line(lineno, "alias");
            }
            if (alias_used[alias]) {
                return px_fail_line(lineno, "alias");
            }
            reply = px_at(&session, base, pages, key);
            if (reply.status == PX_OK) {
                aliases[alias] = reply.handle;
                alias_used[alias] = 1;
            }
            if (!px_print_view(reply.status, reply.status == PX_OK, reply.base, &session, &reply))
                return px_fail_line(lineno, "receipt");
            continue;
        }
        if (strcmp(tok[0], "MAX") == 0) {
            uint64_t alias, limit, pages, key, cuts;
            px_range exclude[PX_CUTS];
            px_reply reply;
            size_t c;
            if (ntok < 6
                || !px_parse_u64(tok[1], &alias)
                || !px_parse_u64(tok[2], &limit)
                || !px_parse_u64(tok[3], &pages)
                || !px_parse_u64(tok[4], &key)
                || !px_parse_u64(tok[5], &cuts)) {
                return px_fail_line(lineno, "syntax");
            }
            if (alias < 1 || alias > PX_ALIAS || alias_used[alias]) {
                return px_fail_line(lineno, "alias");
            }
            if (cuts > PX_CUTS || ntok != (int)(6 + cuts * 2)) {
                return px_fail_line(lineno, "syntax");
            }
            for (c = 0; c < (size_t)cuts; c++) {
                if (!px_parse_u64(tok[6 + c * 2], &exclude[c].lo)
                    || !px_parse_u64(tok[7 + c * 2], &exclude[c].hi)) {
                    return px_fail_line(lineno, "syntax");
                }
            }
            reply = px_max(&session, limit, pages, key, cuts ? exclude : 0, (size_t)cuts);
            if (reply.status == PX_OK) {
                aliases[alias] = reply.handle;
                alias_used[alias] = 1;
            }
            if (!px_print_view(reply.status, reply.status == PX_OK, reply.base, &session, &reply))
                return px_fail_line(lineno, "receipt");
            continue;
        }
        if (strcmp(tok[0], "REL") == 0) {
            uint64_t alias, base, pages, key;
            px_handle handle;
            px_reply reply;
            if (ntok != 5
                || !px_parse_u64(tok[1], &alias)
                || !px_parse_u64(tok[2], &base)
                || !px_parse_u64(tok[3], &pages)
                || !px_parse_u64(tok[4], &key)) {
                return px_fail_line(lineno, "syntax");
            }
            if (alias == 0) {
                handle.session = 0;
                handle.serial = 0;
            } else if (alias == 65) {
                handle.session = session.session;
                handle.serial = 0;
            } else if (alias == 66) {
                handle.session = session.session + 1;
                handle.serial = 2;
            } else if (alias >= 1 && alias <= PX_ALIAS) {
                if (!alias_used[alias]) {
                    return px_fail_line(lineno, "alias");
                }
                handle = aliases[alias];
            } else {
                return px_fail_line(lineno, "alias");
            }
            reply = px_release(&session, base, pages, key, handle);
            if (!px_print_view(reply.status, reply.status == PX_OK, reply.base, &session, &reply))
                return px_fail_line(lineno, "receipt");
            continue;
        }
        return px_fail_line(lineno, "command");
    }
    if (ferror(stdin) || fflush(stdout) != 0) return px_fail_line(lineno, "io");
    if (!started) {
        return px_fail_line(1, "init");
    }
    return 0;
}
