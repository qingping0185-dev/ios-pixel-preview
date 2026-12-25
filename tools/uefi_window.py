#!/usr/bin/env python3
"""Conservative boot-memory window planner and two-region reservation flow.

Pure host model using only the four MapSession methods supplied by the caller.
"""
from __future__ import annotations

from typing import Any

PAGE_SIZE = 4096
UINT64_MAX = (1 << 64) - 1
MAX_READS = 4
MAX_ATTEMPTS = 3
MAX_CAPACITY = 1 << 20
POLICY_FIELDS = {"align_pages", "min_pages", "max_pages", "ceiling", "exclude", "low"}
SNAPSHOT_FIELDS = {"status", "needed", "stride", "version", "key", "free"}


def _is_uint(value: Any) -> bool:
    return type(value) is int and 0 <= value <= UINT64_MAX


def _is_positive_uint(value: Any) -> bool:
    return type(value) is int and 0 < value <= UINT64_MAX


def _valid_interval(iv: Any) -> bool:
    if type(iv) is not list or len(iv) != 2:
        return False
    lo, hi = iv
    if not _is_uint(lo) or not _is_uint(hi):
        return False
    return lo < hi


def _valid_free_list(free: Any) -> bool:
    if type(free) is not list:
        return False
    last = -1
    for iv in free:
        if not _valid_interval(iv):
            return False
        lo, hi = iv
        if lo % PAGE_SIZE or hi % PAGE_SIZE or lo < last:
            return False
        last = hi
    return True


def _valid_header(snapshot: Any) -> bool:
    if type(snapshot) is not dict or set(snapshot) != SNAPSHOT_FIELDS:
        return False
    stride = snapshot.get("stride")
    version = snapshot.get("version")
    if type(stride) is not int or stride < 40 or stride > 256 or stride % 8:
        return False
    return type(version) is int and version == 1


def _valid_snapshot(snapshot: Any) -> bool:
    if not _valid_header(snapshot):
        return False
    status = snapshot["status"]
    if status not in ("ok", "blocked"):
        return False
    free = snapshot.get("free")
    if not _valid_free_list(free):
        return False
    if status == "blocked":
        return snapshot.get("needed") is None and snapshot.get("key") is None and free == []
    needed = snapshot.get("needed")
    key = snapshot.get("key")
    if not _is_uint(needed) or not _is_positive_uint(key):
        return False
    return needed == len(free) * snapshot["stride"]


def _valid_policy(policy: Any) -> bool:
    if type(policy) is not dict or set(policy) != POLICY_FIELDS:
        return False
    a = policy.get("align_pages")
    mn = policy.get("min_pages")
    mx = policy.get("max_pages")
    ceiling = policy.get("ceiling")
    exclude = policy.get("exclude")
    low = policy.get("low")
    if not _is_positive_uint(a) or (a & (a - 1)) != 0 or a * PAGE_SIZE > UINT64_MAX:
        return False
    if not _is_positive_uint(mn) or not _is_positive_uint(mx) or mn > mx:
        return False
    if mn % a or mx % a or mx * PAGE_SIZE > UINT64_MAX:
        return False
    if not _is_positive_uint(ceiling):
        return False
    if type(exclude) is not list or not all(_valid_interval(x) for x in exclude):
        return False
    if low is not None:
        if type(low) is not dict or set(low) != {"limit", "pages"}:
            return False
        if not _is_uint(low["limit"]) or not _is_positive_uint(low["pages"]):
            return False
        if low["pages"] * PAGE_SIZE > UINT64_MAX:
            return False
    return True


def _merge_intervals(intervals: list[list[int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted((int(a), int(b)) for a, b in intervals):
        if not merged or lo > merged[-1][1]:
            merged.append((lo, hi))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
    return merged


def _subtract(lo: int, hi: int, cuts: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    cur = lo
    for a, b in cuts:
        if b <= cur:
            continue
        if a >= hi:
            break
        if a > cur:
            out.append((cur, min(a, hi)))
        cur = max(cur, b)
        if cur >= hi:
            break
    if cur < hi:
        out.append((cur, hi))
    return out


def _select(snapshot: dict, policy: dict) -> dict:
    align = policy["align_pages"] * PAGE_SIZE
    ceiling = policy["ceiling"]
    cuts = _merge_intervals(policy["exclude"])
    best: tuple[int, int] | None = None  # (pages, base)
    for lo, hi in snapshot["free"]:
        hi = min(hi, ceiling)
        if lo >= hi:
            continue
        for a, b in _subtract(lo, hi, cuts):
            start = ((a + align - 1) // align) * align
            if start > UINT64_MAX:
                continue
            end = (b // align) * align
            if start >= end:
                continue
            pages = (end - start) // PAGE_SIZE
            if pages > policy["max_pages"]:
                pages = policy["max_pages"]
            if pages < policy["min_pages"]:
                continue
            cand = (pages, start)
            if best is None or cand[0] > best[0] or (cand[0] == best[0] and cand[1] < best[1]):
                best = cand
    if best is None:
        return {"status": "no_window", "window": None}
    return {"status": "ok", "window": [best[1], best[0]]}


def plan_window(snapshot: dict, policy: dict) -> dict:
    """Plan the aligned main window without calling a service."""
    if not _valid_policy(policy):
        return {"status": "invalid_policy", "window": None}
    if not _valid_snapshot(snapshot):
        return {"status": "invalid_map", "window": None}
    if snapshot["status"] == "blocked":
        return {"status": "blocked", "window": None}
    if not snapshot["free"]:
        return {"status": "no_window", "window": None}
    return _select(snapshot, policy)


def _trace(trace: list[dict], attempt: int, op: str, status: str, key, **extra) -> None:
    event = {"attempt": attempt, "op": op, "status": status, "key": key}
    event.update(extra)
    trace.append(event)


def _read_snapshot(service, attempt: int, trace: list[dict]) -> tuple[str, dict | None]:
    capacity = 0
    for read_index in range(MAX_READS):
        try:
            resp = service.read_map(capacity)
        except Exception:
            _trace(trace, attempt, "read_map", "service_error", None,
                   capacity=capacity, needed=None)
            return "service_error", None
        if type(resp) is not dict or "status" not in resp:
            _trace(trace, attempt, "read_map", "invalid_map", None,
                   capacity=capacity, needed=None)
            return "invalid_map", None
        status = resp.get("status")
        _trace(trace, attempt, "read_map", status, resp.get("key"),
               capacity=capacity, needed=resp.get("needed"))
        if status == "buffer_too_small":
            needed = resp.get("needed")
            if (not _valid_header(resp) or resp["key"] is not None or resp["free"] != []
                    or not _is_uint(needed) or needed <= capacity):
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
            if not _valid_snapshot(resp):
                return "invalid_map", None
            return "blocked", resp
        if status == "ok":
            if not _valid_snapshot(resp) or resp.get("needed") > capacity:
                return "invalid_map", None
            return "ok", resp
        return "service_error", None
    return "read_limit", None


def _receipt(resp, previous_key, expected_base):
    return (type(resp) is dict and set(resp) == {"status", "base", "key"}
            and resp["status"] == "ok" and _is_uint(resp["base"])
            and resp["base"] == expected_base and _is_positive_uint(resp["key"])
            and resp["key"] == previous_key + 1)


def _low_candidate(snapshot, policy, main_base, main_pages):
    """Recheck the highest permissible auxiliary address before trusting a receipt."""
    low = policy["low"]
    size = low["pages"] * PAGE_SIZE
    cuts = _merge_intervals(policy["exclude"] + [[main_base, main_base + main_pages * PAGE_SIZE]])
    best = None
    for left, right in snapshot["free"]:
        end = min(right, low["limit"] + 1) if low["limit"] < UINT64_MAX else right
        if end <= left:
            continue
        for lo, hi in _subtract(left, end, cuts):
            base = hi - hi % PAGE_SIZE - size
            if base >= lo and (best is None or base > best):
                best = base
    return best


def reserve_window(service, policy: dict) -> dict:
    """Reserve main and optional low windows; exactly six result fields."""
    if not _valid_policy(policy):
        return {"status": "invalid_policy", "window": None, "low": None,
                "attempts": 0, "trace": [], "outstanding": []}

    trace: list[dict] = []
    attempts = 0
    outstanding: list[list[int]] = []

    def result(status: str, window=None, low=None, held=None) -> dict:
        return {"status": status, "window": window, "low": low,
                "attempts": attempts, "trace": trace,
                "outstanding": [list(x) for x in (outstanding if held is None else held)]}

    def rollback(allocations: list[list[int]], attempt: int) -> tuple[bool, list[list[int]]]:
        remaining = [list(x) for x in allocations]
        while remaining:
            base, pages = remaining[-1]
            try:
                resp = service.release(base, pages)
            except Exception:
                _trace(trace, attempt, "release", "service_error", None,
                       base=base, pages=pages)
                return False, remaining
            status = resp.get("status") if type(resp) is dict else "service_error"
            _trace(trace, attempt, "release", status,
                   resp.get("key") if type(resp) is dict else None,
                   base=base, pages=pages)
            if (status != "ok" or set(resp) != {"status", "base", "key"}
                    or not _is_uint(resp["base"]) or resp["base"] != base
                    or not _is_positive_uint(resp["key"]) or resp["key"] <= main_key):
                return False, remaining
            remaining.pop()
        return True, []

    while attempts < MAX_ATTEMPTS:
        attempts += 1
        outstanding = []
        read_status, snapshot = _read_snapshot(service, attempts, trace)
        if read_status != "ok":
            if read_status == "blocked" and snapshot is not None:
                return result("blocked")
            return result(read_status)

        planned = plan_window(snapshot, policy)
        if planned["status"] != "ok":
            return result(planned["status"])
        main_base, main_pages = planned["window"]
        key = snapshot["key"]

        try:
            resp = service.allocate_at(main_base, main_pages, key)
        except Exception:
            _trace(trace, attempts, "allocate_at", "service_error", key,
                   base=main_base, pages=main_pages)
            return result("service_error")
        status = resp.get("status") if type(resp) is dict else "service_error"
        _trace(trace, attempts, "allocate_at", status,
               resp.get("key") if type(resp) is dict else None,
               base=main_base, pages=main_pages)
        if status == "stale_key":
            if attempts >= MAX_ATTEMPTS:
                return result("retry_limit")
            continue
        if status == "unavailable":
            return result("main_unavailable")
        if status != "ok":
            return result("service_error")
        # A contradictory receipt cannot establish ownership. Never free a guessed address.
        if not _receipt(resp, key, main_base):
            return result("service_error")
        main_key = resp.get("key")
        outstanding = [[main_base, main_pages]]

        low = policy["low"]
        if low is None:
            return result("ok", window=[main_base, main_pages], low=None)

        expected_low = _low_candidate(snapshot, policy, main_base, main_pages)
        try:
            resp = service.allocate_max(low["limit"], low["pages"], main_key,
                                        [list(x) for x in policy["exclude"]])
        except Exception:
            _trace(trace, attempts, "allocate_max", "service_error", main_key,
                   base=None, pages=low["pages"])
            ok, remaining = rollback(outstanding, attempts)
            return result("rollback_failed" if not ok else "service_error", held=remaining)
        status = resp.get("status") if type(resp) is dict else "service_error"
        low_base = resp.get("base") if type(resp) is dict else None
        _trace(trace, attempts, "allocate_max", status,
               resp.get("key") if type(resp) is dict else None,
               base=low_base, pages=low["pages"])
        if status == "ok":
            if not _receipt(resp, main_key, expected_low):
                ok, remaining = rollback(outstanding, attempts)
                outstanding = remaining if not ok else []
                return result("rollback_failed" if not ok else "service_error",
                              held=remaining)
            outstanding.append([low_base, low["pages"]])
            return result("ok", window=[main_base, main_pages],
                          low=[low_base, low["pages"]])

        ok, remaining = rollback(outstanding, attempts)
        if not ok:
            return result("rollback_failed", held=remaining)
        outstanding = []
        if status == "low_unavailable" or status == "unavailable":
            return result("low_unavailable")
        if status == "stale_key":
            if attempts >= MAX_ATTEMPTS:
                return result("retry_limit")
            continue
        return result("service_error")

    return result("retry_limit")
