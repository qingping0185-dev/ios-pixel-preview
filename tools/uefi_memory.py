#!/usr/bin/env python3
"""Conservative synthetic memory-map builder for the UEFI host prototype.

Input is the shared contract's `input` object.  Intervals are half-open
`[lo, hi)` byte ranges; RAM is aligned inward, reserved ranges are aligned
outward, and adjacent RAM descriptors are never merged.  This module is pure:
importing it performs no I/O and no test execution.
"""
from __future__ import annotations

from typing import Any

PAGE_SIZE = 4096
UINT64_MAX = (1 << 64) - 1
INPUT_FIELDS = {"translation", "reserved_complete", "dynamic_pending", "ram", "reserved"}


def _blocked(reason: str) -> dict[str, Any]:
    return {"status": "blocked", "reason": reason, "free": []}


def _ok(free: list[list[int]]) -> dict[str, Any]:
    return {"status": "ok", "reason": "ok", "free": free}


def _is_int(value: Any) -> bool:
    # bool is an int subclass; it is not an acceptable byte/page value.
    return type(value) is int


def _align_up(value: int) -> int | None:
    result = ((value + PAGE_SIZE - 1) // PAGE_SIZE) * PAGE_SIZE
    return result if result <= UINT64_MAX else None


def _align_down(value: int) -> int:
    return (value // PAGE_SIZE) * PAGE_SIZE


def _valid_interval(value: Any) -> bool:
    if type(value) is not list or len(value) != 2:
        return False
    lo, hi = value
    if not _is_int(lo) or not _is_int(hi):
        return False
    if lo < 0 or hi < 0 or lo >= hi or hi > UINT64_MAX:
        return False
    return True


def _validate_input(data: Any) -> bool:
    if type(data) is not dict:
        return False
    if set(data) != INPUT_FIELDS:
        return False
    if type(data["translation"]) is not str or data["translation"] not in ("identity", "unknown"):
        return False
    if type(data["reserved_complete"]) is not bool:
        return False
    pending = data["dynamic_pending"]
    if not _is_int(pending) or pending < 0 or pending > UINT64_MAX:
        return False
    ram = data["ram"]
    reserved = data["reserved"]
    if type(ram) is not list or not ram:
        return False
    if type(reserved) is not list:
        return False
    if not all(_valid_interval(x) for x in ram):
        return False
    if not all(_valid_interval(x) for x in reserved):
        return False
    # A RAM start and a reserved end are the values that will be aligned up.
    if any(_align_up(lo) is None for lo, _ in ram):
        return False
    if any(_align_up(hi) is None for _, hi in reserved):
        return False
    return True


def _ram_overlap(intervals: list[tuple[int, int]]) -> bool:
    ordered = sorted(intervals)
    for (lo1, hi1), (lo2, hi2) in zip(ordered, ordered[1:]):
        if lo2 < hi1:
            return True
    return False


def _merge_reserved(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(intervals):
        if not merged or lo > merged[-1][1]:
            merged.append((lo, hi))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
    return merged


def build_map(data: dict) -> dict:
    """Convert validated synthetic RAM/reserved data into free intervals.

    Blocker order: translation_unknown, reserved_incomplete, dynamic_unknown,
    ram_overlap, no_free_pages.  Invalid shape/type/range/overflow is
    invalid_input before any of those checks.
    """
    if not _validate_input(data):
        return _blocked("invalid_input")

    if data["translation"] == "unknown":
        return _blocked("translation_unknown")
    if not data["reserved_complete"]:
        return _blocked("reserved_incomplete")
    if data["dynamic_pending"] > 0:
        return _blocked("dynamic_unknown")

    raw_ram = [(int(lo), int(hi)) for lo, hi in data["ram"]]
    if _ram_overlap(raw_ram):
        return _blocked("ram_overlap")

    # Inward alignment can shrink a descriptor, but never merges boundaries.
    aligned_ram: list[tuple[int, int]] = []
    for lo, hi in raw_ram:
        alo = _align_up(lo)
        ahi = _align_down(hi)
        # _validate_input already proved alo is representable; ahi is always
        # representable for a valid non-negative input hi.
        if alo is None:
            return _blocked("invalid_input")
        if alo < ahi:
            aligned_ram.append((alo, ahi))
    aligned_ram.sort()

    reserved = []
    for lo, hi in data["reserved"]:
        alo = _align_down(int(lo))
        ahi = _align_up(int(hi))
        if ahi is None:
            return _blocked("invalid_input")
        reserved.append((alo, ahi))
    reserved = _merge_reserved(reserved)

    free: list[list[int]] = []
    for rlo, rhi in aligned_ram:
        cursor = rlo
        for lo, hi in reserved:
            if hi <= cursor:
                continue
            if lo >= rhi:
                break
            if lo > cursor:
                free.append([cursor, min(lo, rhi)])
            cursor = max(cursor, hi)
            if cursor >= rhi:
                break
        if cursor < rhi:
            free.append([cursor, rhi])

    if not free:
        return _blocked("no_free_pages")
    return _ok(free)
