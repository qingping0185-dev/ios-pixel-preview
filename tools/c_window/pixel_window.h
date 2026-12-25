#ifndef PIXEL_WINDOW_H
#define PIXEL_WINDOW_H

#include "pixel_owned.h"

/* One of the eight exclusions is reserved for the current payload. */
#define PW_CUTS (PX_CUTS - 1u)
#define PW_ATTEMPTS 3u

typedef enum { PW_IDLE, PW_HELD, PW_QUARANTINED } pw_state;
typedef enum {
    PW_READY, PW_ACQUIRED, PW_REUSED, PW_VALID, PW_CLOSED, PW_EMPTY,
    PW_INVALID_REQUEST, PW_INVALID_POLICY, PW_BLOCKED, PW_NO_WINDOW,
    PW_MAIN_UNAVAILABLE, PW_LOW_UNAVAILABLE, PW_RETRY_LIMIT,
    PW_CLEANUP_FAILED, PW_ROLLBACK_FAILED, PW_OWNERSHIP_UNKNOWN,
    PW_ISOLATED, PW_SERVICE_ERROR, PW_FULL, PW_EXHAUSTED
} pw_status;

typedef struct {
    uint64_t align_pages, min_pages, max_pages, ceiling;
    uint64_t low_pages, low_limit;
    size_t count;
    px_range exclude[PW_CUTS];
} pw_policy;

/* A host adapter forwards to the prior px_* public functions.
 * Wrapper state and injected faults belong to the harness, never to the core. */
typedef struct {
    void *arg;
    px_status (*read)(void *, px_view *);
    px_reply (*at)(void *, uint64_t, uint64_t, uint64_t);
    px_reply (*max)(void *, uint64_t, uint64_t, uint64_t, const px_range *, size_t);
    px_reply (*release)(void *, uint64_t, uint64_t, uint64_t, px_handle);
} pw_ops;

typedef struct { uint64_t base, pages; } pw_span;
typedef struct {
    pw_state state;
    uint64_t key;  /* Last confirmed change, zero if none. */
    size_t count;
    pw_span pending[2];  /* Main first, auxiliary second. No handles. */
} pw_view;

/* Caller supplies storage and serializes operations on each lease. */
typedef struct {
    pw_policy policy;
    pw_ops ops;
    pw_view view;
    px_handle handles[2];
    uint64_t payload_first, payload_end, generation;
} pw_lease;

pw_status pw_init(pw_lease *lease, const pw_policy *policy, const pw_ops *ops);
pw_status pw_acquire(pw_lease *lease, uint64_t payload_first,
                     uint64_t payload_end, uint64_t generation);
pw_status pw_check(pw_lease *lease);
pw_status pw_close(pw_lease *lease);
pw_status pw_snapshot(const pw_lease *lease, pw_view *out);

#endif
