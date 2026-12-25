"""End-to-end checks using the host diagnostic and both reservation layers."""
import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from host_diagnostic import SyntheticTarget, inspect_board
from uefi_memory import build_map
from uefi_session import MapSession
from window_lease import WindowLease
from loader_caller import run_cycle

P = 4096
MAIN, LOW = 10 * P, 16 * P
TARGET = SyntheticTarget()
MOVED = replace(TARGET, requested=(12, 14), payload=(10, 12))
DIGEST = "7154874ea9c862045327908f61b73c2d39815c9f35a570c71f6da82e6f909f6b"


class Monitor:
    """Record calls made by the lease separately from other service users."""

    def __init__(self, memory):
        self.session = MapSession(build_map(memory))
        self.history = []
        self.fail = None

    def read_map(self, capacity):
        self.history.append(("read", capacity))
        return self.session.read_map(capacity)

    def allocate_at(self, base, pages, key):
        self.history.append(("main", base, pages, key))
        return self.session.allocate_at(base, pages, key)

    def allocate_max(self, limit, pages, key, exclude):
        self.history.append(("low", limit, pages, key))
        return self.session.allocate_max(limit, pages, key, exclude)

    def release(self, base, pages):
        self.history.append(("release", base, pages))
        if base == self.fail:
            self.fail = None
            return dict(status="not_allocated", base=None, key=self.key())
        return self.session.release(base, pages)

    def key(self):
        return self.session.read_map(4096)["key"] or 0

    def other(self, base=14 * P, pages=1):
        result = self.session.allocate_at(base, pages, self.key())
        if result["status"] != "ok":
            raise AssertionError(result)

    def replace_main(self):
        if self.session.release(MAIN, 2)["status"] != "ok":
            raise AssertionError("expected main")
        self.other(MAIN, 2)

    def releases(self):
        return [event[1:] for event in self.history if event[0] == "release"]


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = (ROOT / "fixtures/lifecycle-v1.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != DIGEST:
            raise ValueError("unreviewed fixture")
        cls.data = json.loads(raw)

    def fresh(self, profile="standard"):
        memory = deepcopy(self.data["memory"])
        policy = deepcopy(self.data["policy"])
        if profile == "dynamic":
            memory["dynamic_pending"] = 1
        elif profile == "low_unavailable":
            policy["low"]["limit"] = MAIN - 1
        else:
            self.assertEqual(profile, "standard")
        self.service = Monitor(memory)
        self.lease = WindowLease(self.service, policy)
        self.calls = []

    def setUp(self):
        self.fresh()

    def ok(self, value):
        self.calls.append(value)
        return True

    def step(self, op):
        s, lease = self.service, self.lease
        if op == "close":
            return lease.close()["status"]
        if op == "board":
            board = json.loads((ROOT / "fixtures/caiman-mp.json").read_bytes())
            result = inspect_board(board)
            self.assertEqual(len(result.missing), 5)
            self.assertEqual(result.marker_calls, 0)
            self.assertIs(result.allow_pack, False)
            self.assertIs(result.fallback_allowed, False)
            self.assertFalse(s.history)
            return result.status
        if op in ("fail_low", "fail_main"):
            s.fail = LOW if op == "fail_low" else MAIN
            return
        if op == "external":
            return s.other()
        if op == "aba":
            return s.replace_main()
        targets = {
            "identity": replace(TARGET, identity="other"), "dict": {},
            "entry": replace(TARGET, has_entry=False),
            "return": replace(TARGET, return_to_mock=False),
            "writes": replace(TARGET, persistent_writes=None),
            "output": replace(TARGET, output_available=False),
            "overlap": replace(TARGET, requested=(12, 14)),
            "mismatch": replace(TARGET, requested=(14, 16)), "move": MOVED
        }

        def callback(value):
            self.calls.append(value)
            if op == "mutate_output":
                s.other()
            if op == "raise":
                raise RuntimeError("callback detail")
            return {"reject": False, "truthy": 1}.get(op, True)

        count = len(self.calls)
        generation = {"bool_generation": True, "renew": 2}.get(op, 1)
        r = run_cycle(lease, targets.get(op, TARGET), callback, generation=generation,
                      keep=op in ("keep", "renew", "move"))
        self.assertEqual(set(r), {"status", "state", "marker_calls", "returned_to_mock",
                                  "outstanding", "trace", "allow_pack", "fallback_allowed"})
        self.assertIs(r["allow_pack"], False)
        self.assertIs(r["fallback_allowed"], False)
        self.assertEqual(r["marker_calls"], len(self.calls) - count)
        self.assertLessEqual(r["marker_calls"], 1)
        self.assertIs(r["returned_to_mock"], bool(r["marker_calls"]) and op != "raise")
        self.assertEqual(r["outstanding"], lease.snapshot()["outstanding"])
        self.assertEqual(r["state"], lease.snapshot()["state"])
        self.assertTrue(all("op" in e and "status" in e for e in r["trace"]))
        self.assertNotIn("callback detail", str(r["trace"]))
        if op == "raise":
            self.assertIn("output_error", [e["status"] for e in r["trace"]])
        return r["status"]

    def test_contract(self):
        self.assertEqual(self.data["schema"], "ios-pixel.lifecycle.v1")
        self.assertEqual(self.data["page_size"], P)
        self.assertEqual(len(self.data["cases"]), 40)
        self.assertEqual(len({c["id"] for c in self.data["cases"]}), 40)
        for case in self.data["cases"]:
            with self.subTest(case=case["id"]):
                self.fresh(case["profile"])
                status = None
                for op in case["steps"]:
                    status = self.step(op) or status
                snap = self.lease.snapshot()
                self.assertEqual(self.calls, ["OK"] * case["expected"]["calls"])
                self.assertEqual(dict(status=status, state=snap["state"], calls=len(self.calls),
                                      key=self.service.key(), held=len(snap["outstanding"])),
                                 case["expected"])

    def test_reuse_and_release_order(self):
        self.step("keep")
        previous = self.lease.snapshot()
        self.service.history.clear()
        self.step("keep")
        self.assertEqual(self.lease.snapshot(), previous)
        self.assertTrue(self.service.history)
        self.assertTrue(all(e[0] == "read" for e in self.service.history))
        self.step("move")
        self.assertEqual(self.service.releases(), [(LOW, 2), (MAIN, 2)])
        self.assertEqual(self.lease.snapshot()["window"], [12 * P, 2])
        self.step("close")
        self.assertEqual(self.service.releases()[-2:], [(LOW, 2), (12 * P, 2)])

    def test_callback_reentry_and_recovery(self):
        nested = []
        other = WindowLease(Monitor(self.data["memory"]), self.data["policy"])

        def reenter(value):
            nested.append(run_cycle(self.lease, TARGET, self.ok)["status"])
            nested.append(run_cycle(other, TARGET, self.ok)["status"])
            raise RuntimeError

        self.assertEqual(run_cycle(self.lease, TARGET, reenter)["status"], "output_error")
        self.assertEqual(nested, ["reentrant", "mock_marker"])
        self.assertEqual(self.step("once"), "mock_marker")
        self.assertEqual(self.calls, ["OK", "OK"])

    def frozen(self, pending):
        history = self.service.history.copy()
        original = self.lease.snapshot()
        self.assertEqual(original["state"], "quarantined")
        self.assertEqual(original["outstanding"], pending)
        self.assertIsNone(original["window"])
        self.assertIsNone(original["low"])
        self.assertEqual(self.step("keep"), "quarantined")
        self.assertEqual(self.lease.check()["status"], "quarantined")
        self.assertEqual(self.step("close"), "quarantined")
        self.assertEqual(self.service.history, history)
        self.assertEqual(self.lease.snapshot(), original)

    def test_external_or_replaced(self):
        for action in ("external", "aba"):
            with self.subTest(action=action):
                self.fresh()
                self.step("keep")
                self.step(action)
                self.assertEqual(self.step("once"), "ownership_unknown")
                self.frozen([[MAIN, 2], [LOW, 2]])
                self.assertFalse(self.service.releases())
                self.assertEqual(self.calls, ["OK"])

    def test_partial_cleanup(self):
        self.step("keep")
        self.service.fail = MAIN
        self.assertEqual(self.step("close"), "cleanup_failed")
        self.frozen([[MAIN, 2]])
        self.assertEqual(self.service.releases(), [(LOW, 2), (MAIN, 2)])

    def test_first_readback_shows_free_region(self):
        for base in (MAIN, LOW):
            with self.subTest(base=base):
                self.fresh()
                read = self.service.read_map

                def inconsistent(capacity):
                    result = read(capacity)
                    if result["key"] == 3:
                        result["free"] = [[base, base + 2 * P]]
                        result["needed"] = result["stride"]
                    return result

                self.service.read_map = inconsistent
                self.assertEqual(self.step("keep"), "ownership_unknown")
                self.assertFalse(self.calls)
                self.frozen([[MAIN, 2], [LOW, 2]])

    def test_rollback_after_same_address_replacement(self):
        s = self.service
        allocate = s.allocate_max

        def conflict(*args):
            s.replace_main()
            return allocate(*args)

        s.allocate_max = conflict
        status = self.step("once")
        self.assertEqual(s.releases(), [])
        self.assertEqual(status, "rollback_failed")
        self.assertEqual(s.key(), 4)
        self.frozen([[MAIN, 2]])
        self.assertFalse(self.calls)

    def test_malformed_release(self):
        for change in (dict(base=0), dict(key=3), dict(key=True), dict(extra=1)):
            with self.subTest(change=change):
                self.fresh()
                self.step("keep")
                release = self.service.release
                self.service.release = lambda *args: {**release(*args), **change}
                self.assertEqual(self.step("close"), "ownership_unknown")
                self.frozen([[MAIN, 2], [LOW, 2]])
                self.assertEqual(self.service.releases(), [(LOW, 2)])

    def test_callback_replaces_lease(self):
        def replace_lease(value):
            self.lease.acquire(TARGET.payload, 2)
            return True

        result = run_cycle(self.lease, TARGET, replace_lease)
        self.assertEqual(result["status"], "ownership_unknown")
        self.assertEqual(self.lease.snapshot()["key"], 7)
        self.assertEqual(self.lease.snapshot()["state"], "held")
        self.assertEqual(self.step("close"), "closed")

    def test_failed_recheck_cannot_keep(self):
        with patch.object(self.lease, "check", return_value={"status": "idle"}):
            result = run_cycle(self.lease, TARGET, self.ok, keep=True)
        self.assertEqual(result["status"], "ownership_unknown")
        self.assertEqual(self.lease.snapshot()["state"], "idle")

    def test_bad_acquisition_reply(self):
        acquire = self.lease.acquire

        def contradictory(*args):
            result = acquire(*args)
            result["snapshot"]["key"] = 88
            return result

        with patch.object(self.lease, "acquire", contradictory):
            result = run_cycle(self.lease, TARGET, self.ok)
        self.assertEqual(result["status"], "ownership_unknown")
        self.assertFalse(self.calls)
        self.assertEqual(self.lease.snapshot()["state"], "idle")

    def test_duplicate_or_unexpected_marker(self):
        def duplicate(target, emit):
            emit("OK")
            emit("OK")

        with patch("loader_caller.simulate", duplicate):
            self.assertEqual(run_cycle(self.lease, TARGET, self.ok)["status"], "output_error")
        with patch("loader_caller.simulate", lambda target, emit: emit("other")):
            self.assertEqual(run_cycle(self.lease, TARGET, self.ok)["status"], "output_error")
        self.assertEqual(self.calls, ["OK"])
        self.assertEqual(self.lease.snapshot()["state"], "idle")

    def test_retry_before_first_allocation(self):
        s = self.service
        allocate = s.allocate_at

        def stale(*args):
            s.other()
            s.allocate_at = allocate
            return allocate(*args)

        s.allocate_at = stale
        self.assertEqual(self.step("once"), "mock_marker")
        self.assertEqual(s.releases(), [(LOW, 2), (MAIN, 2)])
        self.assertEqual(s.key(), 6)
        self.assertEqual(s.session.allocate_at(14 * P, 1, 6)["status"], "unavailable")

    def test_corrupt_low_receipt(self):
        s = self.service
        allocate = s.allocate_max
        s.allocate_max = lambda *args: {**allocate(*args), "key": True}
        self.assertEqual(self.step("once"), "rollback_failed")
        self.assertFalse(self.calls)
        self.assertFalse(s.releases())
        self.assertEqual(self.lease.snapshot()["key"], 2)
        self.frozen([[MAIN, 2]])

    def test_change_between_releases(self):
        s = self.service
        release = s.release

        def swap(*args):
            reply = release(*args)
            s.replace_main()
            return reply

        self.step("keep")
        s.release = swap
        self.assertEqual(self.step("close"), "ownership_unknown")
        self.assertEqual(s.releases(), [(LOW, 2)])
        self.frozen([[MAIN, 2]])

    def test_rejected_call_preserves_previous_lease(self):
        self.step("keep")
        history = self.service.history.copy()
        snap = self.lease.snapshot()
        for target, arguments in [(TARGET, {"keep": 1}), (TARGET, {"generation": True}),
                                  (replace(TARGET, has_entry=1), {}), ({}, {})]:
            result = run_cycle(self.lease, target, self.ok, **arguments)
            self.assertEqual(result["marker_calls"], 0)
            result["outstanding"].clear()
            self.assertEqual(self.lease.snapshot(), snap)
            self.assertEqual(self.service.history, history)
        self.assertEqual(self.calls, ["OK"])


if __name__ == "__main__":
    unittest.main()
