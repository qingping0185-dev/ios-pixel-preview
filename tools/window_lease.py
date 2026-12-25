#!/usr/bin/env python3
"""Window ownership lease over the v2 reserve/allocate interfaces.

The module calls only MapSession's four public methods through v2 reserve_window
and its own read-back.  Importing it has no I/O side effects.  It models a
single-threaded, event-ordered lease; it does not claim thread safety or real
firmware ownership.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from uefi_window import reserve_window

PAGE = 4096
UINT64_MAX = (1 << 64) - 1
MAX_PAGE = 1 << 52
MAX_READS = 4
MAX_CAPACITY = 1 << 20
READ_FIELDS = {"status", "needed", "stride", "version", "key", "free"}


def _is_uint(v: Any) -> bool:
    return type(v) is int and 0 <= v <= UINT64_MAX


def _is_pos_uint(v: Any) -> bool:
    return type(v) is int and 0 < v <= UINT64_MAX


def _valid_page_interval(v: Any) -> bool:
    if type(v) is not tuple or len(v) != 2:
        return False
    a, b = v
    return type(a) is int and type(b) is int and 0 <= a < b < MAX_PAGE


def _valid_generation(v: Any) -> bool:
    return _is_pos_uint(v)


def _valid_interval(v: Any) -> bool:
    if type(v) is not list or len(v) != 2:
        return False
    a, b = v
    return _is_uint(a) and _is_uint(b) and a < b


def _valid_free(free: Any) -> bool:
    if type(free) is not list:
        return False
    last = -1
    for iv in free:
        if not _valid_interval(iv):
            return False
        lo, hi = iv
        if lo % PAGE or hi % PAGE or lo < last:
            return False
        last = hi
    return True


def _valid_header(resp: Any) -> bool:
    if type(resp) is not dict or set(resp) != READ_FIELDS:
        return False
    stride = resp["stride"]
    version = resp["version"]
    if type(stride) is not int or stride < 40 or stride > 256 or stride % 8:
        return False
    return type(version) is int and version == 1


def _valid_read(resp: Any) -> bool:
    if not _valid_header(resp):
        return False
    status = resp["status"]
    free = resp["free"]
    if not _valid_free(free):
        return False
    if status == "blocked":
        return resp["needed"] is None and resp["key"] is None and free == []
    if status != "ok":
        return False
    needed = resp["needed"]
    key = resp["key"]
    if not _is_uint(needed) or not _is_pos_uint(key):
        return False
    return needed == len(free) * resp["stride"]


def _receipt(resp, base, key):
    return (type(resp) is dict and set(resp) == {"status", "base", "key"}
            and resp["status"] == "ok" and _is_uint(resp["base"])
            and resp["base"] == base and _is_pos_uint(resp["key"])
            and resp["key"] == key + 1)


def _occupied(snapshot, regions):
    return all(not (lo < base + pages * PAGE and base < hi)
               for base, pages in regions for lo, hi in snapshot["free"])


class _Reservation:
    """Guard rollback inside reserve_window, before it can issue a release."""

    def __init__(self, service, read_current):
        self.read_map = service.read_map
        self._service = service
        self._read_current = read_current
        self._main = None
        self.main_key = None
        self.uncertain = False

    def allocate_at(self, base, pages, key):
        self.uncertain = True
        reply = self._service.allocate_at(base, pages, key)
        if _receipt(reply, base, key):
            self._main = [base, pages]
            self.main_key = reply["key"]
            self.uncertain = False
        elif type(reply) is dict and reply.get("status") in ("unavailable", "stale_key"):
            self.uncertain = False
        return reply

    def allocate_max(self, limit, pages, key, exclude):
        self.uncertain = True
        reply = self._service.allocate_max(limit, pages, key, exclude)
        if type(reply) is dict:
            self.uncertain = not (reply.get("status") in ("unavailable", "low_unavailable", "stale_key")
                                  or _receipt(reply, reply.get("base"), key))
        return reply

    def release(self, base, pages):
        if self.uncertain or self._main != [base, pages]:
            raise RuntimeError("unconfirmed rollback")
        status, snap = self._read_current()
        if status != "ok" or snap["key"] != self.main_key or not _occupied(snap, [self._main]):
            raise RuntimeError("rollback ownership changed")
        reply = self._service.release(base, pages)
        if type(reply) is dict and reply.get("status") == "ok":
            if not _receipt(reply, base, self.main_key):
                raise RuntimeError("invalid rollback receipt")
            self._main = None
        return reply


class WindowLease:
    """Single-threaded synthetic lease with explicit quarantine on uncertainty."""

    def __init__(self, service, policy):
        self._service = service
        self._policy = deepcopy(policy)
        self._state = "idle"
        self._window = None
        self._low = None
        self._outstanding: list[list[int]] = []
        self._key = None
        self._generation = None
        self._payload = None

    # -- local snapshot / state helpers ----------------------------------
    def snapshot(self) -> dict:
        held = self._state == "held"
        return {
            "state": self._state,
            "window": deepcopy(self._window) if held else None,
            "low": deepcopy(self._low) if held else None,
            "outstanding": deepcopy(self._outstanding),
            "key": self._key,
        }

    def _quarantine(self) -> None:
        self._state = "quarantined"
        self._window = None
        self._low = None

    def _result(self, status: str) -> dict:
        return {"status": status, "snapshot": self.snapshot()}

    def _clear_idle(self) -> None:
        self._state = "idle"
        self._window = None
        self._low = None
        self._outstanding = []
        self._generation = None
        self._payload = None

    def _check_held(self) -> str:
        if self._state != "held" or not self._outstanding or self._key is None:
            self._quarantine()
            return "ownership_unknown"
        status, snap = self._read_current()
        if status != "ok" or snap["key"] != self._key:
            self._quarantine()
            return "ownership_unknown"
        if not _occupied(snap, self._outstanding):
            self._quarantine()
            return "ownership_unknown"
        # Keep the exposed ranges consistent with the tracked allocations.
        expected = [deepcopy(self._window)]
        if self._low is not None:
            expected.append(deepcopy(self._low))
        if expected != self._outstanding:
            self._quarantine()
            return "ownership_unknown"
        return "valid"

    # -- independent read-back -------------------------------------------
    def _read_current(self) -> tuple[str, dict | None]:
        capacity = 0
        for read_index in range(MAX_READS):
            try:
                resp = self._service.read_map(capacity)
            except Exception:
                return "service_error", None
            if type(resp) is not dict or "status" not in resp:
                return "invalid_map", None
            status = resp.get("status")
            if status == "buffer_too_small":
                needed = resp.get("needed")
                if (not _valid_header(resp) or resp["key"] is not None
                        or resp["free"] != [] or not _is_uint(needed)
                        or needed <= capacity):
                    return "invalid_map", None
                if needed > MAX_CAPACITY:
                    return "capacity_limit", None
                if needed % resp["stride"]:
                    return "invalid_map", None
                if read_index == MAX_READS - 1:
                    return "read_limit", None
                capacity = needed
                continue
            if status == "blocked":
                return ("blocked", resp) if _valid_read(resp) else ("invalid_map", None)
            if status == "ok":
                if not _valid_read(resp) or resp["needed"] > capacity:
                    return "invalid_map", None
                return "ok", resp
            return "service_error", None
        return "read_limit", None

    # -- trace/ledger verification --------------------------------------
    @staticmethod
    def _analyze_trace(trace: Any):
        if type(trace) is not list:
            return None, None, False
        ledger: list[list[int]] = []
        last_key = None
        previous = None
        ok = True
        for event in trace:
            if type(event) is not dict:
                return None, None, False
            if event.get("status") != "ok":
                continue
            op = event.get("op")
            if op == "read_map":
                if ledger or not _is_pos_uint(event.get("key")):
                    return ledger, last_key, False
                previous = event["key"]
                continue
            if op not in ("allocate_at", "allocate_max", "release"):
                return ledger, last_key, False
            key = event.get("key")
            if not _is_uint(key):
                ok = False
                break
            if previous is None or key != previous + 1:
                ok = False
                break
            previous = key
            last_key = key
            if op in ("allocate_at", "allocate_max"):
                base = event.get("base")
                pages = event.get("pages")
                if (len(ledger) != (0 if op == "allocate_at" else 1)
                        or not _is_uint(base) or base % PAGE or not _is_pos_uint(pages)
                        or base + pages * PAGE > UINT64_MAX):
                    ok = False
                    break
                ledger.append([base, pages])
            else:
                base = event.get("base")
                pages = event.get("pages")
                if (not _is_uint(base) or not _is_pos_uint(pages)
                        or not ledger or ledger[-1] != [base, pages]):
                    ok = False
                    break
                ledger.pop()
        return ledger, last_key, ok

    def _policy_for_payload(self, payload):
        if type(self._policy) is not dict:
            return None
        try:
            p = deepcopy(self._policy)
        except Exception:
            return None
        exclude = p.get("exclude")
        if type(exclude) is not list:
            return None
        lo, hi = payload
        exclude.append([lo * PAGE, hi * PAGE])
        return p

    def _read_and_confirm(self, final_key) -> tuple[bool, dict | None]:
        status, snap = self._read_current()
        if status != "ok" or snap["key"] != final_key:
            return False, None
        return True, snap

    def _after_reserve(self, result: dict, main_key) -> str:
        if type(result) is not dict or result.get("status") is None:
            self._quarantine()
            return "ownership_unknown"
        status = result["status"]
        outstanding = result.get("outstanding")
        if type(outstanding) is not list:
            self._quarantine()
            return "ownership_unknown"
        ledger, last_key, trace_ok = self._analyze_trace(result.get("trace"))
        # A contradictory auxiliary receipt can leave a reported success in
        # the trace. Only the main receipt was confirmed before rollback.
        if status == "rollback_failed":
            self._quarantine()
            self._outstanding = deepcopy(outstanding)
            if main_key is not None:
                self._key = main_key
            return status
        if ledger is None or not trace_ok or ledger != outstanding:
            self._quarantine()
            self._outstanding = deepcopy(outstanding)
            return "ownership_unknown"

        if status == "ok":
            if (not isinstance(last_key, int) or last_key <= 0
                    or result.get("window") is None):
                self._quarantine()
                self._outstanding = deepcopy(outstanding)
                return "ownership_unknown"
            if result.get("low") is None and len(outstanding) != 1:
                self._quarantine()
                self._outstanding = deepcopy(outstanding)
                return "ownership_unknown"
            if result.get("low") is not None and len(outstanding) != 2:
                self._quarantine()
                self._outstanding = deepcopy(outstanding)
                return "ownership_unknown"
            if (result["window"] != outstanding[0]
                    or (result.get("low") is not None and result["low"] != outstanding[1])):
                self._quarantine()
                self._outstanding = deepcopy(outstanding)
                return "ownership_unknown"
            confirmed, snap = self._read_and_confirm(last_key)
            if not confirmed or not _occupied(snap, ledger):
                self._quarantine()
                self._outstanding = deepcopy(outstanding)
                return "ownership_unknown"
            self._state = "held"
            self._window = deepcopy(result["window"])
            self._low = deepcopy(result.get("low"))
            self._outstanding = deepcopy(outstanding)
            self._key = last_key
            return "acquired"

        if outstanding:
            self._quarantine()
            self._outstanding = deepcopy(outstanding)
            return status

        if last_key is not None:
            confirmed, _ = self._read_and_confirm(last_key)
            if not confirmed:
                self._quarantine()
                return "ownership_unknown"
            self._key = last_key
        self._clear_idle()
        return status

    # -- public operations ----------------------------------------------
    def acquire(self, payload, generation) -> dict:
        if not _valid_page_interval(payload) or not _valid_generation(generation):
            return self._result("invalid_request")
        if self._state == "quarantined":
            return self._result("quarantined")
        if self._state == "held":
            if self._generation == generation and self._payload == payload:
                status = self._check_held()
                return self._result("reused" if status == "valid" else status)
            status = self._check_held()
            if status != "valid":
                return self._result(status)
            status = self._release_all()
            if status != "closed":
                return self._result(status)
        return self._start_acquire(payload, generation)

    def _start_acquire(self, payload, generation) -> dict:
        policy = self._policy_for_payload(payload)
        if policy is None:
            return self._result("invalid_policy")
        guarded = _Reservation(self._service, self._read_current)
        result = reserve_window(guarded, policy)
        status = self._after_reserve(result, guarded.main_key)
        if guarded.uncertain and status != "rollback_failed":
            self._quarantine()
            return self._result("ownership_unknown")
        if status == "acquired":
            self._generation = generation
            self._payload = payload
        return self._result(status)

    def check(self) -> dict:
        if self._state == "idle":
            return self._result("idle")
        if self._state == "quarantined":
            return self._result("quarantined")
        status = self._check_held()
        return self._result("valid" if status == "valid" else status)

    def _release_all(self) -> str:
        while self._outstanding:
            # Release low first, then main.  Each step re-reads the map and
            # requires an exact, incremented service receipt.
            status = self._check_held()
            if status != "valid":
                return "ownership_unknown"
            base, pages = self._outstanding[-1]
            try:
                resp = self._service.release(base, pages)
            except Exception:
                self._quarantine()
                return "cleanup_failed"
            ok = _receipt(resp, base, self._key)
            if not ok:
                if (type(resp) is not dict or resp.get("status") != "ok"):
                    self._quarantine()
                    return "cleanup_failed"
                self._quarantine()
                return "ownership_unknown"
            self._key = resp["key"]
            released = self._outstanding.pop()
            if self._low == released:
                self._low = None
            elif self._window == released:
                self._window = None
        self._window = None
        self._low = None
        self._state = "idle"
        self._generation = None
        self._payload = None
        return "closed"

    def close(self) -> dict:
        if self._state == "idle":
            return self._result("closed")
        if self._state == "quarantined":
            return self._result("quarantined")
        return self._result(self._release_all())
