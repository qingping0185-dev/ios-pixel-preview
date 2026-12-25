"""Host-only map session over the integrated v1 page services.

This module adds capacity-checked reads, max-address allocation, and key
checks. It does not implement real UEFI ABI, device allocation, or firmware
ownership transfer. Importing it has no I/O.
"""
from uefi_services import PAGE, U64_MAX, PageServices


def _u64(value):
    return type(value) is int and 0 <= value <= U64_MAX


def _positive_pages(value):
    return _u64(value) and value > 0


def _exclude_ok(exclude):
    if type(exclude) is not list:
        return False
    for item in exclude:
        if type(item) is not list or len(item) != 2:
            return False
        lo, hi = item
        if not (_u64(lo) and _u64(hi)) or lo >= hi:
            return False
    return True


def _overlaps(a_lo, a_hi, b_lo, b_hi):
    return a_lo < b_hi and b_lo < a_hi


def _clip_limit(hi, limit):
    if limit == U64_MAX:
        return hi
    limit_end = limit + 1
    return hi if hi < limit_end else limit_end


def _subtract(lo, hi, exclude):
    pieces = [(lo, hi)]
    for elo, ehi in exclude:
        nxt = []
        for plo, phi in pieces:
            if not _overlaps(plo, phi, elo, ehi):
                nxt.append((plo, phi))
                continue
            if plo < elo:
                nxt.append((plo, elo if elo < phi else phi))
            if ehi < phi:
                nxt.append((ehi if ehi > plo else plo, phi))
        pieces = [(a, b) for a, b in nxt if a < b]
    return pieces


def _highest_base(lo, hi, size):
    if hi < lo or hi - lo < size:
        return None
    raw = hi - size
    base = raw - (raw % PAGE)
    if base < lo:
        return None
    if base + size > hi:
        return None
    return base


class MapSession:
    """Single-threaded model. A map key detects changes between calls."""
    def __init__(self, mapping, stride=48):
        if type(stride) is not int or stride < 40 or stride > 256 or stride % 8:
            raise ValueError("stride must be an 8-byte multiple from 40 to 256")
        self._svc = PageServices(mapping)
        self._stride = stride
        self._blocked = mapping["status"] == "blocked"

    def _current_key(self):
        return self._svc.get_memory_map()["key"]

    def _free(self):
        return self._svc.get_memory_map()["free"]

    def _read_result(self, status, needed, key, free):
        return {
            "status": status,
            "needed": needed,
            "stride": self._stride,
            "version": 1,
            "key": key,
            "free": free,
        }

    def _change_result(self, status, base, key):
        return {"status": status, "base": base, "key": key}

    def read_map(self, capacity):
        if self._blocked:
            return self._read_result("blocked", None, None, [])
        if not _u64(capacity):
            return self._read_result("invalid_request", None, None, [])
        snapshot = self._svc.get_memory_map()
        free = snapshot["free"]
        needed = len(free) * self._stride
        key = snapshot["key"]
        if capacity < needed:
            return self._read_result("buffer_too_small", needed, None, [])
        return self._read_result("ok", needed, key, free)

    def _key_ok(self, key):
        return _u64(key) and key > 0

    def _at_request_ok(self, base, pages):
        if not (_u64(base) and _u64(pages)):
            return False
        if pages == 0 or base % PAGE:
            return False
        if pages > (U64_MAX // PAGE):
            return False
        size = pages * PAGE
        if base > U64_MAX - size:
            return False
        return True

    def allocate_at(self, base, pages, key):
        if self._blocked:
            return self._change_result("blocked", None, 0)
        if not self._at_request_ok(base, pages) or not self._key_ok(key):
            return self._change_result("invalid_request", None, self._current_key())
        if key != self._current_key():
            return self._change_result("stale_key", None, self._current_key())
        status = self._svc.allocate_pages(base, pages)
        if status == "ok":
            return self._change_result("ok", base, self._current_key())
        return self._change_result(status, None, self._current_key())

    def _choose_max(self, limit, pages, exclude):
        size = pages * PAGE
        best = None
        for flo, fhi in self._free():
            clipped = _clip_limit(fhi, limit)
            if clipped <= flo:
                continue
            for plo, phi in _subtract(flo, clipped, exclude):
                base = _highest_base(plo, phi, size)
                if base is None:
                    continue
                if best is None or base > best:
                    best = base
        return best

    def allocate_max(self, limit, pages, key, exclude):
        if self._blocked:
            return self._change_result("blocked", None, 0)
        if (not _u64(limit) or not _positive_pages(pages) or not self._key_ok(key)
                or not _exclude_ok(exclude) or pages > (U64_MAX // PAGE)):
            return self._change_result("invalid_request", None, self._current_key())
        if key != self._current_key():
            return self._change_result("stale_key", None, self._current_key())
        chosen = self._choose_max(limit, pages, exclude)
        if chosen is None:
            return self._change_result("unavailable", None, self._current_key())
        status = self._svc.allocate_pages(chosen, pages)
        if status == "ok":
            return self._change_result("ok", chosen, self._current_key())
        return self._change_result(status, None, self._current_key())

    def release(self, base, pages):
        if self._blocked:
            return self._change_result("blocked", None, 0)
        status = self._svc.free_pages(base, pages)
        if status == "ok":
            return self._change_result("ok", base, self._current_key())
        key = self._current_key()
        if status == "invalid_request":
            return self._change_result("invalid_request", None, key)
        return self._change_result("not_allocated", None, key)
