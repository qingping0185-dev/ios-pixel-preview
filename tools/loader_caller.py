"""Host-only loader caller around the existing diagnostic simulator.

The module decides when a synthetic diagnostic may run, how output failure
and reentry stop the cycle, and when a held window must be cleaned up. It
does not implement window reuse, firmware entry, or device I/O. Importing
it has no I/O.
"""
import copy

from host_diagnostic import SyntheticTarget, map_ok, simulate

PAGE = 4096
U64_MAX = (1 << 64) - 1
PAGE_LIMIT = 1 << 52
_BUSY = set()


def _page_span(value):
    if type(value) is not tuple or len(value) != 2:
        return False
    start, end = value
    return type(start) is int and type(end) is int and 0 <= start < end < PAGE_LIMIT


def _generation_ok(value):
    return type(value) is int and 0 < value <= U64_MAX


def _window_pages(window):
    if type(window) is not list or len(window) != 2:
        return None
    base, pages = window
    if type(base) is not int or type(pages) is not int:
        return None
    if base < 0 or pages <= 0 or base % PAGE:
        return None
    start = base // PAGE
    end = start + pages
    if not (0 <= start < end < PAGE_LIMIT):
        return None
    return (start, end)


def _overlaps(a, b):
    return a[0] < b[1] and b[0] < a[1]


def _in_memory(span, memory):
    if type(memory) is not tuple:
        return False
    return any(
        type(bank) is tuple and len(bank) == 2 and bank[0] <= span[0] and span[1] <= bank[1]
        for bank in memory
    )


def _copy_outstanding(items):
    out = []
    if type(items) is not list:
        return out
    for item in items:
        if type(item) is list and len(item) == 2:
            out.append([item[0], item[1]])
    return out


def _snapshot_view(lease):
    snap = lease.snapshot()
    if type(snap) is not dict:
        return {
            "state": "quarantined",
            "window": None,
            "low": None,
            "outstanding": [],
            "key": None,
        }
    return {
        "state": snap.get("state"),
        "window": copy.deepcopy(snap.get("window")),
        "low": copy.deepcopy(snap.get("low")),
        "outstanding": _copy_outstanding(snap.get("outstanding")),
        "key": snap.get("key"),
    }


def _result(status, snap, marker_calls, returned, trace):
    return {
        "status": status,
        "state": snap.get("state"),
        "marker_calls": marker_calls,
        "returned_to_mock": returned is True,
        "outstanding": _copy_outstanding(snap.get("outstanding")),
        "trace": trace,
        "allow_pack": False,
        "fallback_allowed": False,
    }


def _trace(trace, op, status, **extra):
    event = {"op": op, "status": status}
    event.update(extra)
    trace.append(event)


def _precheck(target, output, generation, keep):
    if type(keep) is not bool:
        return "invalid_request"
    if not _generation_ok(generation):
        return "invalid_request"
    if (type(target) is not SyntheticTarget or type(target.identity) is not str
            or target.identity != "test-board"):
        return "unknown_target"
    if target.has_entry is not True:
        return "no_entry"
    if target.return_to_mock is not True:
        return "return_unknown"
    if target.persistent_writes is not False:
        return "storage_not_cleared"
    if not map_ok(target):
        return "no_map"
    if target.output_available is not True or not callable(output):
        return "no_output"
    if not _page_span(target.payload) or not _page_span(target.requested):
        return "no_map"
    return None


def _regions_ok(target, snap):
    window = _window_pages(snap.get("window"))
    if window is None or window != target.requested:
        return False
    low = snap.get("low")
    if low is None:
        return True
    low_pages = _window_pages(low)
    if low_pages is None:
        return False
    if not _in_memory(low_pages, target.memory):
        return False
    if _overlaps(low_pages, target.requested):
        return False
    if _overlaps(low_pages, target.payload):
        return False
    if type(target.reserved) is tuple and _overlaps(low_pages, target.reserved):
        return False
    return True


def _cleanup_status(close_status, diagnostic_status):
    if close_status in ("cleanup_failed", "ownership_unknown", "quarantined"):
        return close_status
    return diagnostic_status


def run_cycle(lease, target, output, *, generation=1, keep=False):
    trace = []
    if id(lease) in _BUSY:
        snap = _snapshot_view(lease)
        _trace(trace, "reenter", "reentrant")
        return _result("reentrant", snap, 0, False, trace)

    _BUSY.add(id(lease))
    try:
        return _cycle(lease, target, output, generation, keep, trace)
    finally:
        _BUSY.remove(id(lease))


def _cleanup(lease, trace, status, calls=0, returned=False):
    try:
        reply = lease.close()
    except Exception:
        reply = None
    snap = _snapshot_view(lease)
    closed = reply.get("status") if type(reply) is dict else None
    if closed == "closed":
        if snap["state"] != "idle" or snap["outstanding"] or reply.get("snapshot") != snap:
            closed = "cleanup_failed"
    elif closed not in ("cleanup_failed", "ownership_unknown", "quarantined"):
        closed = "cleanup_failed"
    _trace(trace, "cleanup", closed)
    return _result(_cleanup_status(closed, status), snap, calls, returned, trace)


def _cycle(lease, target, output, generation, keep, trace):
    marker_calls = 0
    returned = False
    snap = _snapshot_view(lease)
    if snap.get("state") == "quarantined":
        _trace(trace, "quarantine", "quarantined")
        return _result("quarantined", snap, 0, False, trace)

    rejected = _precheck(target, output, generation, keep)
    if rejected:
        _trace(trace, "precheck", rejected)
        return _result(rejected, snap, 0, False, trace)
    _trace(trace, "precheck", "ok")

    try:
        acquired = lease.acquire(target.payload, generation)
    except Exception:
        acquired = None

    before = snap
    acq_status = acquired.get("status") if type(acquired) is dict else None
    if type(acq_status) is not str:
        acq_status = "service_error"
    snap = _snapshot_view(lease)
    _trace(trace, "acquire", acq_status, lease_state=snap.get("state"))
    if acq_status not in ("acquired", "reused"):
        if snap["state"] == "held" and snap != before:
            return _cleanup(lease, trace, "ownership_unknown")
        return _result(acq_status, snap, 0, False, trace)

    expected = [snap["window"]] + ([] if snap["low"] is None else [snap["low"]])
    if (snap["state"] != "held" or not _generation_ok(snap["key"])
            or acquired.get("snapshot") != snap or snap["outstanding"] != expected):
        _trace(trace, "acquire", "ownership_unknown")
        return _cleanup(lease, trace, "ownership_unknown")
    if not _regions_ok(target, snap):
        _trace(trace, "regions", "window_mismatch")
        return _cleanup(lease, trace, "window_mismatch")
    original = snap
    _trace(trace, "regions", "ok")

    def wrapped(message):
        nonlocal marker_calls
        if marker_calls or type(message) is not str or message != "OK":
            raise ValueError("unexpected marker")
        marker_calls += 1
        return output(message)

    diagnostic_status = "output_error"
    try:
        try:
            diag = simulate(target, wrapped)
            diagnostic_status = diag.status
            returned = diag.returned_to_mock is True
            _trace(trace, "simulate", diagnostic_status, marker_calls=marker_calls)
        except Exception:
            diagnostic_status = "output_error"
            returned = False
            _trace(trace, "simulate", "output_error", marker_calls=marker_calls)
        checked = lease.check()
        check_status = checked.get("status") if type(checked) is dict else "ownership_unknown"
    except Exception:
        checked = None
        check_status = "ownership_unknown"
    snap = _snapshot_view(lease)
    _trace(trace, "check", check_status)

    # The callback may have closed or replaced the original lease. Never
    # consume a newer reservation on behalf of the previous caller.
    if snap != original:
        status = "ownership_unknown"
        if snap["state"] == "quarantined" and check_status == "quarantined":
            status = "quarantined"
        _trace(trace, "ownership", status)
        return _result(status, snap, marker_calls, returned, trace)
    if check_status != "valid" or checked.get("snapshot") != original:
        _trace(trace, "ownership", "ownership_unknown")
        return _cleanup(lease, trace, "ownership_unknown", marker_calls, returned)

    keep_window = (
        diagnostic_status == "mock_marker"
        and keep is True
        and check_status == "valid"
    )
    if keep_window:
        _trace(trace, "retain", "held")
        return _result("mock_marker", snap, marker_calls, returned, trace)

    return _cleanup(lease, trace, diagnostic_status, marker_calls, returned)
