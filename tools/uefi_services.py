"""Host-only page services over a synthetic free-range map.

This module models 4 KiB allocate/free against a caller-supplied map. It does
not implement real UEFI ABI, device memory, or boot. Importing it has no I/O.
"""
PAGE = 4096
U64_MAX = (1 << 64) - 1
MAP_KEYS = ("status", "reason", "free")
BLOCKED_REASONS = (
    "invalid_input",
    "translation_unknown",
    "reserved_incomplete",
    "dynamic_unknown",
    "ram_overlap",
    "no_free_pages",
)


def _u64(value):
    return type(value) is int and 0 <= value <= U64_MAX


def _range_ok(item):
    if type(item) is not list or len(item) != 2:
        return False
    lo, hi = item
    if not (_u64(lo) and _u64(hi)):
        return False
    if lo >= hi:
        return False
    if lo % PAGE or hi % PAGE:
        return False
    return True


def validate_map(mapping):
    if type(mapping) is not dict:
        raise ValueError("map must be a dict")
    if set(mapping.keys()) != set(MAP_KEYS):
        raise ValueError("map fields must be status, reason, free")
    status = mapping["status"]
    reason = mapping["reason"]
    free = mapping["free"]
    if type(status) is not str or type(reason) is not str:
        raise ValueError("status and reason must be strings")
    if type(free) is not list:
        raise ValueError("free must be a list")
    if status == "ok":
        if reason != "ok":
            raise ValueError("ok map must use reason ok")
        if not free:
            raise ValueError("ok map must contain free ranges")
    elif status == "blocked":
        if reason not in BLOCKED_REASONS:
            raise ValueError("unknown blocked reason")
        if free:
            raise ValueError("blocked map must not list free ranges")
        return
    else:
        raise ValueError("unknown map status")

    prev_hi = None
    for item in free:
        if not _range_ok(item):
            raise ValueError("free range is invalid or unaligned")
        lo, hi = item
        if prev_hi is not None and lo < prev_hi:
            raise ValueError("free ranges must be sorted and non-overlapping")
        prev_hi = hi


def boot_gate(entry_el=None, intermediary=None, translation=None,
              board_match=False, fallback=False, psci_method=None):
    """Describe a blocker for diagnostics only. Never authorize a boot."""
    if fallback is not False:
        return {"status": "blocked", "reason": "fallback_forbidden"}
    if translation != "identity":
        return {"status": "blocked", "reason": "translation_undeclared"}
    if type(entry_el) is not int or entry_el not in (1, 2):
        return {"status": "blocked", "reason": "entry_el_missing"}
    if type(intermediary) is not bool:
        return {"status": "blocked", "reason": "intermediary_unknown"}
    if entry_el == 1 and intermediary:
        return {"status": "blocked", "reason": "intermediary_conflict"}
    if psci_method == "hvc" and not intermediary:
        return {"status": "blocked", "reason": "missing_psci_intermediary"}
    if board_match is not True:
        return {"status": "blocked", "reason": "board_unconfirmed"}
    return {"status": "blocked", "reason": "runtime_unknown"}


class PageServices:
    """Track whole synthetic allocations within their initial free ranges."""
    def __init__(self, mapping):
        validate_map(mapping)
        self._status = mapping["status"]
        self._owners = []
        self._free = []
        self._allocs = {}
        if self._status == "ok":
            for index, item in enumerate(mapping["free"]):
                lo, hi = int(item[0]), int(item[1])
                self._owners.append((lo, hi))
                self._free.append([lo, hi, index])
            self._key = 1
        else:
            self._key = 0

    def _snapshot_free(self):
        return [[lo, hi] for lo, hi, _owner in self._free]

    def get_memory_map(self):
        if self._status == "blocked":
            return {"status": "blocked", "key": 0, "free": []}
        return {
            "status": "ok",
            "key": self._key,
            "free": self._snapshot_free(),
        }

    def _check_request(self, base, pages):
        if not (_u64(base) and _u64(pages)):
            return None, "invalid_request"
        if pages == 0 or base % PAGE:
            return None, "invalid_request"
        if pages > (U64_MAX // PAGE):
            return None, "invalid_request"
        size = pages * PAGE
        if base > U64_MAX - size:
            return None, "invalid_request"
        return (base, base + size), None

    def _owner_of(self, lo, hi):
        found = None
        for index, (olo, ohi) in enumerate(self._owners):
            if lo >= olo and hi <= ohi:
                if found is not None:
                    return None
                found = index
        return found

    def allocate_pages(self, base, pages):
        if self._status == "blocked":
            return "blocked"
        span, err = self._check_request(base, pages)
        if err:
            return err
        lo, hi = span
        owner = self._owner_of(lo, hi)
        if owner is None:
            return "unavailable"
        target = None
        for index, (flo, fhi, fowner) in enumerate(self._free):
            if fowner == owner and lo >= flo and hi <= fhi:
                target = index
                break
        if target is None:
            return "unavailable"
        flo, fhi, fowner = self._free[target]
        replacement = []
        if flo < lo:
            replacement.append([flo, lo, fowner])
        if hi < fhi:
            replacement.append([hi, fhi, fowner])
        self._free[target:target + 1] = replacement
        self._allocs[(lo, pages)] = owner
        self._key += 1
        return "ok"

    def _merge_owner(self, owner):
        pieces = [item for item in self._free if item[2] == owner]
        others = [item for item in self._free if item[2] != owner]
        pieces.sort()
        merged = []
        for lo, hi, own in pieces:
            if merged and merged[-1][1] == lo:
                merged[-1][1] = hi
            else:
                merged.append([lo, hi, own])
        self._free = others + merged
        self._free.sort()

    def free_pages(self, base, pages):
        if self._status == "blocked":
            return "blocked"
        span, err = self._check_request(base, pages)
        if err:
            return err
        lo, hi = span
        owner = self._allocs.get((lo, pages))
        if owner is None:
            return "not_allocated"
        self._free.append([lo, hi, owner])
        self._merge_owner(owner)
        del self._allocs[(lo, pages)]
        self._key += 1
        return "ok"
