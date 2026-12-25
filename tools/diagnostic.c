/* Pure offline model. No firmware interfaces, I/O, addresses or boot path. */
typedef unsigned long long page_t;
typedef struct { page_t start, end; } span;
typedef enum { UNKNOWN_BOARD, CAIMAN_MP, SYNTHETIC } board_kind;
typedef enum { BLOCKED, UNKNOWN_TARGET, NO_ENTRY, RETURN_UNKNOWN,
               STORAGE_NOT_CLEARED, NO_MAP, NO_OUTPUT,
               MOCK_MARKER, MARKER_FAILED } status_code;
typedef struct {
    board_kind board;
    int entry, returns, writes, output;
    const span *memory;
    unsigned count;
    span requested, reserved, payload;
} conditions;
typedef struct {
    status_code status;
    unsigned marker_calls, returned_to_mock, allow_pack;
} diagnostic;

static int valid(span a) {
    return a.start < a.end && a.end < (1ULL << 52);
}
static int separate(span a, span b) {
    return a.end <= b.start || b.end <= a.start;
}
static int map_ok(const conditions *c) {
    span q = c->requested, r = c->reserved, p = c->payload;
    if (!c->memory || !c->count || c->count > 64 ||
        !valid(q) || !valid(r) || !valid(p) ||
        !separate(q, r) || !separate(q, p) || !separate(r, p)) return 0;
    unsigned matches = 0;
    for (unsigned i = 0; i < c->count; ++i) {
        span m = c->memory[i];
        if (!valid(m)) return 0;
        for (unsigned j = 0; j < i; ++j)
            if (!separate(c->memory[j], m)) return 0;
        if (m.start <= q.start && q.end <= m.end) ++matches;
    }
    return matches == 1;
}

/* Only test code supplies a marker. A board match cannot enable callbacks. */
diagnostic ios_pixel_diagnose(const conditions *c, int (*marker)(void)) {
    diagnostic d = { BLOCKED, 0, 0, 0 };
    if (!c || c->board == CAIMAN_MP) return d;
    if (c->board != SYNTHETIC) d.status = UNKNOWN_TARGET;
    else if (c->entry != 1) d.status = NO_ENTRY;
    else if (c->returns != 1) d.status = RETURN_UNKNOWN;
    else if (c->writes != 0) d.status = STORAGE_NOT_CLEARED;
    else if (!map_ok(c)) d.status = NO_MAP;
    else if (c->output != 1 || !marker) d.status = NO_OUTPUT;
    else {
        d.marker_calls = 1;
        d.status = marker() == 1 ? MOCK_MARKER : MARKER_FAILED;
        d.returned_to_mock = 1;
    }
    return d;
}
