#ifndef PIXEL_CYCLE_H
#define PIXEL_CYCLE_H
#include "pixel_window.h"

/* Mirrors the public data types of tools/diagnostic.c at 4abcec2.
 * Build diagnostic.c as a separate translation unit. */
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

diagnostic ios_pixel_diagnose(const conditions *c, int (*marker)(void));

#define PC_MAX_EVENTS 8u

typedef enum {
    PC_OK, PC_INVALID_REQUEST, PC_REENTRANT, PC_QUARANTINED,
    PC_UNKNOWN_TARGET, PC_NO_ENTRY, PC_RETURN_UNKNOWN, PC_STORAGE_NOT_CLEARED,
    PC_NO_MAP, PC_NO_OUTPUT, PC_WINDOW_MISMATCH, PC_MOCK_MARKER, PC_MARKER_FAILED,
    PC_ACQUIRED, PC_REUSED, PC_VALID, PC_CLOSED, PC_HELD, PC_IDLE,
    PC_INVALID_POLICY, PC_BLOCKED, PC_NO_WINDOW, PC_MAIN_UNAVAILABLE,
    PC_LOW_UNAVAILABLE, PC_RETRY_LIMIT, PC_CLEANUP_FAILED, PC_ROLLBACK_FAILED,
    PC_OWNERSHIP_UNKNOWN, PC_SERVICE_ERROR, PC_FULL, PC_EXHAUSTED
} pc_status;

typedef enum {
    PC_REENTER, PC_QUARANTINE, PC_PRECHECK, PC_ACQUIRE, PC_REGIONS,
    PC_SIMULATE, PC_CHECK, PC_OWNERSHIP, PC_RETAIN, PC_CLEANUP
} pc_phase;
typedef struct { pc_phase phase; pc_status status; } pc_event;
typedef struct {
    pw_lease lease;
    unsigned busy;
} pc_context;
typedef struct {
    pc_status status;
    unsigned marker_calls, returned_to_mock, allow_pack, fallback_allowed;
    pw_view snapshot;
    size_t count;
    pc_event events[PC_MAX_EVENTS];
} pc_result;

/* Zero-initialize the context and call pw_init on its lease once.
 * Callers serialize a context. Do not alias out to inputs or outer results. */
pc_status pc_run(pc_context *ctx, const conditions *target, uint64_t generation,
                 unsigned keep, int (*marker)(void), pc_result *out);
#endif
