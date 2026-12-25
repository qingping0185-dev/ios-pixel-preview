#ifndef PIXEL_OWNED_H
#define PIXEL_OWNED_H

#include <stddef.h>
#include <stdint.h>

#define PX_PAGE UINT64_C(4096)
#define PX_BANKS 8u
#define PX_SLOTS 32u
#define PX_CUTS 8u
#define PX_RANGES (PX_BANKS + PX_SLOTS)

/* Host model only. All ranges use byte offsets [lo, hi). */
typedef struct { uint64_t lo, hi; } px_range;
typedef struct { uint64_t session, serial; } px_handle;
typedef enum {
    PX_OK, PX_BLOCKED, PX_INVALID_REQUEST, PX_STALE_KEY,
    PX_UNAVAILABLE, PX_NOT_OWNER, PX_FULL, PX_EXHAUSTED
} px_status;

typedef struct {
    px_status status;
    uint64_t key, base;
    px_handle handle;
} px_reply;

typedef struct {
    uint64_t key;
    size_t count;
    px_range free[PX_RANGES];
} px_view;

typedef struct {
    void *arg;
    void (*enter)(void *);
    void (*leave)(void *);
} px_guard;

/* Caller supplies storage. Only the core modifies initialized fields. */
typedef struct { uint64_t base, pages, serial; } px_slot;
typedef struct {
    px_guard guard;
    uint64_t session, key;
    size_t count;
    px_range banks[PX_BANKS];
    px_slot slots[PX_SLOTS];
} px_session;

/* Nonzero session tags must be unique for the lifetime of retained handles.
 * count == 0 and banks == NULL denotes a valid but blocked map.
 * Both guard functions are required. Initialization is externally serialized.
 */
px_status px_init(px_session *s, uint64_t session, const px_range *banks,
                  size_t count, px_guard guard);
px_status px_read(px_session *s, px_view *out);
px_reply px_at(px_session *s, uint64_t base, uint64_t pages, uint64_t key);
px_reply px_max(px_session *s, uint64_t limit, uint64_t pages, uint64_t key,
                const px_range *exclude, size_t count);
px_reply px_release(px_session *s, uint64_t base, uint64_t pages,
                    uint64_t key, px_handle handle);

#endif
