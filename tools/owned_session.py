"""Host-only owned map session with opaque allocation handles.

The service wraps one private MapSession, issues a fresh handle for each
successful allocation, and releases only when version, handle identity and
the whole interval match inside one locked operation. It does not implement
real UEFI ABI, firmware ownership, or cross-process authentication.
Importing this module has no I/O.
"""
import copy
import threading

from uefi_services import PAGE, U64_MAX
from uefi_session import MapSession


def _u64(value):
    return type(value) is int and 0 <= value <= U64_MAX


def _positive_key(value):
    return _u64(value) and value > 0


def _at_request_ok(base, pages):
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


class OwnedSession:
    def __init__(self, mapping, stride=48):
        snapshot = copy.deepcopy(mapping)
        self._map = MapSession(snapshot, stride=stride)
        self._lock = threading.Lock()
        self._blocked = snapshot.get("status") == "blocked"
        self._live = []

    def _read_unlocked(self, capacity):
        return copy.deepcopy(self._map.read_map(capacity))

    def _current_key_unlocked(self):
        probe = self._map.read_map(0)
        if probe.get("status") == "blocked":
            return 0
        needed = probe.get("needed")
        if type(needed) is not int:
            needed = 0
        got = self._map.read_map(needed if needed else 0)
        key = got.get("key")
        return 0 if key is None else key

    def _alloc_result(self, status, base, key, handle):
        return {"status": status, "base": base, "key": key, "handle": handle}

    def _free_result(self, status, base, key):
        return {"status": status, "base": base, "key": key}

    def _find_live(self, handle, base, pages):
        for index, (held, held_base, held_pages) in enumerate(self._live):
            if held is handle and held_base == base and held_pages == pages:
                return index
        return None

    def read_map(self, capacity):
        with self._lock:
            return self._read_unlocked(capacity)

    def allocate_at(self, base, pages, key):
        with self._lock:
            result = self._map.allocate_at(base, pages, key)
            if result.get("status") == "ok":
                handle = object()
                self._live.append((handle, base, pages))
                return self._alloc_result("ok", base, result["key"], handle)
            status = result.get("status")
            fail_key = 0 if status == "blocked" else result.get("key")
            return self._alloc_result(status, None, fail_key, None)

    def allocate_max(self, limit, pages, key, exclude):
        # Detach both list levels before validation. MapSession rejects
        # non-lists and non-integer endpoints without invoking their methods.
        snapshot = ([item.copy() if type(item) is list else item for item in exclude.copy()]
                    if type(exclude) is list else None)
        with self._lock:
            result = self._map.allocate_max(limit, pages, key, snapshot)
            if result.get("status") == "ok":
                handle = object()
                chosen = result["base"]
                self._live.append((handle, chosen, pages))
                return self._alloc_result("ok", chosen, result["key"], handle)
            status = result.get("status")
            fail_key = 0 if status == "blocked" else result.get("key")
            return self._alloc_result(status, None, fail_key, None)

    def release_owned(self, base, pages, key, handle):
        with self._lock:
            if self._blocked:
                return self._free_result("blocked", None, 0)
            if not _at_request_ok(base, pages) or not _positive_key(key):
                return self._free_result("invalid_request", None, self._current_key_unlocked())
            current = self._current_key_unlocked()
            if key != current:
                return self._free_result("stale_key", None, current)
            index = self._find_live(handle, base, pages)
            if index is None:
                return self._free_result("not_owner", None, current)
            released = self._map.release(base, pages)
            if released.get("status") != "ok" or released.get("base") != base:
                return self._free_result("not_owner", None, self._current_key_unlocked())
            del self._live[index]
            return self._free_result("ok", base, released["key"])
