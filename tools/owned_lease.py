#!/usr/bin/env python3
"""Owned-handle adapter and compatibility lease over the host WindowLease.

The production adapter turns the four-field OwnedSession allocation receipt
into the three-field v2 receipt expected by the existing WindowLease and
turns its unconditional release call into release_owned with the original
handle and the last confirmed version.  Handles are kept private; snapshots,
trace and diagnostics never expose them.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from typing import Any

from window_lease import WindowLease

PAGE = 4096
UINT64_MAX = (1 << 64) - 1
ALLOC_FIELDS = {"status", "base", "key", "handle"}
RELEASE_FIELDS = {"status", "base", "key"}


def _is_uint(v: Any) -> bool:
    return type(v) is int and 0 <= v <= UINT64_MAX


def _is_pos(v: Any) -> bool:
    return type(v) is int and 0 < v <= UINT64_MAX


def _valid_alloc(resp: Any, base: int, pages: int, request_key: int) -> bool:
    # This session issues bare object() instances, never containers or scalars.
    return (type(resp) is dict and set(resp) == ALLOC_FIELDS
            and type(resp["status"]) is str and resp["status"] == "ok"
            and _is_uint(resp["base"]) and resp["base"] == base and base % PAGE == 0
            and base + pages * PAGE <= UINT64_MAX
            and _is_pos(resp["key"]) and resp["key"] == request_key + 1
            and type(resp["handle"]) is object)


def _confirmed_free(view, base, pages, key):
    """A success receipt alone must not hide an uncommitted release."""
    if type(view) is not dict or set(view) != {"status", "key", "stride", "version", "free", "needed"}:
        return False
    stride, free = view["stride"], view["free"]
    if (type(view["status"]) is not str or view["status"] != "ok"
            or not _is_pos(view["key"]) or view["key"] != key
            or not _is_pos(view["version"]) or view["version"] != 1
            or not _is_pos(stride) or not 40 <= stride <= 256 or stride % 8
            or type(free) is not list or not _is_uint(view["needed"])
            or view["needed"] != len(free) * stride or view["needed"] > 1 << 20):
        return False
    end, previous, found = base + pages * PAGE, 0, False
    for span in free:
        if type(span) is not list or len(span) != 2:
            return False
        lo, hi = span
        if (not _is_uint(lo) or not _is_uint(hi) or lo % PAGE or hi % PAGE
                or not previous <= lo < hi):
            return False
        previous = hi
        found |= lo <= base and end <= hi
    return found


def _valid_release(resp: Any, base: int, expected_key: int) -> bool:
    return (type(resp) is dict and set(resp) == RELEASE_FIELDS
            and resp.get("status") == "ok"
            and _is_uint(resp.get("base")) and resp["base"] == base
            and _is_pos(resp.get("key")) and resp["key"] == expected_key + 1)


class _OwnedAdapter:
    """Private adapter supplied only to the reused WindowLease."""

    def __init__(self, service):
        self._service = service
        self._records: list[dict] = []  # base, pages, handle
        self._key = None                 # last confirmed modification version
        self._rollback = False
        self._diagnostics = deque(maxlen=128)

    def diagnostics(self):
        return deepcopy(list(self._diagnostics))

    def _note(self, op, status, base=None, pages=None, key=None):
        # Never include a handle/object/repr/id in diagnostics.
        self._diagnostics.append({"op": op, "status": status,
                                  "base": base if _is_uint(base) else None,
                                  "pages": pages, "key": key if _is_uint(key) else None})

    def _handle_live(self, handle) -> bool:
        return any(rec["handle"] is handle for rec in self._records)

    def _find(self, base, pages):
        for rec in self._records:
            if rec["base"] == base and rec["pages"] == pages:
                return rec
        return None

    # -- read does not refresh the confirmed release version ------------
    def read_map(self, capacity):
        return self._service.read_map(capacity)

    def _allocation(self, op, request, pages, key, *args):
        self._rollback = op == "allocate_max"
        invalid = {"status": "service_error", "base": None, "key": key}
        try:
            resp = getattr(self._service, op)(request, pages, key, *args)
        except Exception:
            self._note(op, "exception", None, pages, key)
            return invalid
        if type(resp) is not dict or set(resp) != ALLOC_FIELDS or type(resp["status"]) is not str:
            self._note(op, "ownership_unknown", None, pages, key)
            return invalid
        status, base, version = resp["status"], resp["base"], resp["key"]
        if status != "ok":
            consistent = (_is_uint(version) and base is None and resp["handle"] is None
                          and ((status == "blocked" and version == 0)
                               or (status == "stale_key" and version > key)
                               or (status in ("unavailable", "invalid_request") and version == key)))
            if not consistent:
                self._note(op, "ownership_unknown", None, pages, key)
                return invalid
        else:
            expected = request if op == "allocate_at" else base
            if (not _valid_alloc(resp, expected, pages, key)
                    or self._handle_live(resp["handle"])
                    or (op == "allocate_max" and base + pages * PAGE - 1 > request)):
                self._note(op, "ownership_unknown", None, pages, key)
                return invalid
            self._records.append({"base": base, "pages": pages, "handle": resp["handle"]})
            self._key = version
            self._rollback = False
        self._note(op, status, base, pages, version)
        return {"status": status, "base": base, "key": version}

    def allocate_at(self, base, pages, key):
        return self._allocation("allocate_at", base, pages, key)

    def allocate_max(self, limit, pages, key, exclude):
        return self._allocation("allocate_max", limit, pages, key, exclude)

    def release(self, base, pages):
        record = self._find(base, pages)
        if record is None:
            self._note("release_owned", "not_owner", base, pages, self._key)
            return {"status": "not_owner", "base": None, "key": self._key}
        handle = record["handle"]
        try:
            resp = self._service.release_owned(base, pages, self._key, handle)
        except Exception:
            self._note("release_owned", "exception", base, pages, self._key)
            return {"status": "cleanup_failed", "base": None, "key": self._key}

        status = resp.get("status") if type(resp) is dict else None
        if type(status) is not str or status not in (
                "ok", "stale_key", "not_owner", "invalid_request", "blocked"):
            status = "service_error"
        if status != "ok":
            # Non-success leaves the record alive; original status is kept
            # for diagnostics but never a handle.
            self._note("release_owned", status, base, pages, self._key)
            return {"status": status, "base": None, "key": self._key}

        confirmed = False
        if _valid_release(resp, base, self._key):
            try:
                view = self.read_map(1 << 20)
                confirmed = _confirmed_free(view, base, pages, resp["key"])
            except Exception:
                pass  # A lost readback does not authorize a retry.
        if not confirmed:
            self._note("release_owned", "ownership_unknown", base, pages, self._key)
            if self._rollback:
                return {"status": "service_error", "base": None, "key": self._key}
            # Preserve the reported success but withhold the unconfirmed
            # version. WindowLease quarantines a success with no valid key.
            return {"status": "ok", "base": base, "key": None}

        self._records.remove(record)
        self._key = resp["key"]
        if self._rollback:
            self._rollback = False
        self._note("release_owned", "ok", base, pages, self._key)
        return {"status": "ok", "base": base, "key": resp["key"]}


class OwnedLease:
    """WindowLease-compatible facade with handle/version adaptation."""

    def __init__(self, service, policy):
        self._adapter = _OwnedAdapter(service)
        self._inner = WindowLease(self._adapter, policy)

    def snapshot(self):
        return self._inner.snapshot()

    def acquire(self, payload, generation):
        return self._inner.acquire(payload, generation)

    def check(self):
        return self._inner.check()

    def close(self):
        return self._inner.close()

    def diagnostics(self):
        """Test/diagnostic view: no handles, object ids, reprs or credentials."""
        return self._adapter.diagnostics()
