"""Host-only integration checks for allocation handles and conditional release."""
import hashlib
import json
import sys
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tests")]
import test_lifecycle as legacy
from host_diagnostic import SyntheticTarget
from loader_caller import run_cycle
from owned_lease import OwnedLease
from owned_session import OwnedSession
from uefi_memory import build_map

P = 4096
MAIN, LOW = 10 * P, 16 * P
REGIONS = {"main": [MAIN, 2], "low": [LOW, 2], "external": [14 * P, 1]}


def session(memory):
    return OwnedSession(build_map(memory))


def free_pages(service):
    return {page for lo, hi in service.read_map(4096)["free"]
            for page in range(lo // P, hi // P)}


def occupied(live):
    return {page for base, pages in live for page in range(base // P, base // P + pages)}


class Probe:
    """Intercept requests at the entry to the owned service, after lease checks."""

    def __init__(self, memory, point=None, fault=None):
        self.raw = session(memory)
        self.history = []
        self.records = {}
        self.point, self.fault = point, fault
        self.fail = None
        self.triggered = False
        self.releases = []

    def key(self):
        return self.raw.read_map(4096)["key"] or 0

    def read_map(self, capacity):
        self.history.append("read")
        return self.raw.read_map(capacity)

    def remember(self, reply, pages, label):
        if reply["status"] == "ok":
            self.records[reply["base"]] = (pages, reply["handle"], label)
        return reply

    def allocate_at(self, base, pages, key):
        self.history.append("main")
        return self.remember(self.raw.allocate_at(base, pages, key), pages, "main")

    def allocate_max(self, limit, pages, key, exclude):
        self.history.append("low")
        return self.remember(self.raw.allocate_max(limit, pages, key, exclude), pages, "low")

    def other(self, base=14 * P, pages=1, label="external"):
        reply = self.raw.allocate_at(base, pages, self.key())
        if reply["status"] != "ok":
            raise AssertionError("external allocation failed")
        self.remember(reply, pages, label)

    def replace_main(self, base=MAIN):
        pages, old, _ = self.records.pop(base)
        reply = self.raw.release_owned(base, pages, self.key(), old)
        if reply["status"] != "ok":
            raise AssertionError("external release failed")
        self.other(base, pages, "replacement")

    def release_owned(self, base, pages, key, handle):
        self.history.append("release")
        length, original, label = self.records[base]
        self.releases.append((base, pages, key, length == pages and handle is original))
        if self.fail == base:
            self.fail = None
            return dict(status="not_owner", base=None, key=self.key())
        inject = not self.triggered and (self.point == label or self.point == "rollback")
        if inject:
            self.triggered = True
            if self.fault == "drift":
                self.other()
            if self.fault == "replace":
                self.replace_main(base)
        reply = self.raw.release_owned(base, pages, key, handle)
        if reply["status"] == "ok":
            del self.records[base]
        if inject and self.fault == "lost":
            raise RuntimeError("lost receipt")
        if inject and self.fault == "frozen":
            return {**reply, "key": key}
        return reply


class Ownership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = (ROOT / "fixtures/ownership-v1.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != "89472d95d6f1f5b776151ed9de16825acd75d3459b533226c82498b1935ac6ea":
            raise ValueError("unreviewed fixture")
        cls.doc = json.loads(raw)
        legacy.Lifecycle.setUpClass()

    def setUp(self):
        self.probe = Probe(self.doc["memory"])
        self.lease = OwnedLease(self.probe, self.doc["policy"])
        self.calls = []

    def emit(self, message):
        self.calls.append(message)
        return True

    def test_service_contract(self):
        self.assertEqual(len(self.doc["service"]), 24)
        for row in self.doc["service"]:
            with self.subTest(case=row["id"]):
                memory = deepcopy(self.doc["memory"])
                if row["profile"] == "dynamic":
                    memory["dynamic_pending"] = 1
                s = session(memory)
                other = session(self.doc["memory"]).allocate_at(MAIN, 2, 1)
                handles = {"fake": object(), "none": None, "other": other["handle"]}
                live, statuses = {}, []
                self.assertFalse(hasattr(s, "release"))
                for op, name, where, n, key in row["steps"]:
                    before = s.read_map(4096)
                    if op == "free":
                        r = s.release_owned(where * P, n, key, handles[name])
                        self.assertEqual(set(r), {"status", "base", "key"})
                        if r["status"] == "ok":
                            self.assertEqual(live.pop(name), (where * P, n))
                            self.assertEqual(r["base"], where * P)
                    else:
                        r = (s.allocate_at(where * P, n, key) if op == "at"
                             else s.allocate_max(where, n, key, []))
                        self.assertEqual(set(r), {"status", "base", "key", "handle"})
                        if r["status"] == "ok":
                            self.assertIs(type(r["handle"]), object)
                            self.assertTrue(all(r["handle"] is not h for h in handles.values()))
                            self.assertEqual(r["base"], (where if op == "at" else 16) * P)
                            handles[name] = r["handle"]
                            live[name] = (r["base"], n)
                        else:
                            self.assertIsNone(r["handle"])
                    statuses.append(r["status"])
                    after = s.read_map(4096)
                    self.assertEqual(r["key"], after["key"] or 0)
                    if r["status"] != "ok":
                        self.assertEqual(before, after)
                        self.assertIsNone(r["base"])
                    else:
                        self.assertEqual(r["key"], before["key"] + 1)
                    if after["status"] == "ok":
                        self.assertEqual(free_pages(s), set(range(10, 18)) - occupied(live.values()))
                self.assertEqual(dict(statuses=statuses, key=after["key"] or 0, live=list(live)),
                                 row["expected"])

    def test_lifecycle_contract(self):
        # Reuse the existing action decoder with both new components.
        self.assertEqual(len(legacy.Lifecycle.data["cases"]), 40)
        for row in legacy.Lifecycle.data["cases"]:
            with self.subTest(case=row["id"]):
                h = legacy.Lifecycle()
                memory, policy = deepcopy(self.doc["memory"]), deepcopy(self.doc["policy"])
                if row["profile"] == "dynamic":
                    memory["dynamic_pending"] = 1
                if row["profile"] == "low_unavailable":
                    policy["low"]["limit"] = MAIN - 1
                h.service, h.calls = Probe(memory), []
                h.lease = OwnedLease(h.service, policy)
                status = None
                for step in row["steps"]:
                    status = h.step(step) or status
                snap = h.lease.snapshot()
                self.assertEqual(h.calls, ["OK"] * row["expected"]["calls"])
                self.assertEqual(dict(status=status, key=h.service.key(), calls=len(h.calls),
                                      state=snap["state"], held=len(snap["outstanding"])),
                                 row["expected"])
                self.assertTrue(all(entry[-1] for entry in h.service.releases))
                json.dumps([snap, h.lease.diagnostics()])

    def test_race_contract(self):
        self.assertEqual(len(self.doc["races"]), 12)
        for row in self.doc["races"]:
            with self.subTest(case=row["id"]):
                s = Probe(self.doc["memory"], row["point"], row["fault"])
                policy = deepcopy(self.doc["policy"])
                if row["point"] == "rollback":
                    policy["low"]["limit"] = MAIN - 1
                lease = OwnedLease(s, policy)
                self.calls.clear()
                result = run_cycle(lease, SyntheticTarget(), self.emit)
                expected = row["expected"]
                self.assertTrue(s.triggered)
                self.assertEqual(result["status"], expected["status"])
                self.assertEqual(result["state"], "quarantined")
                self.assertEqual(self.calls, ["OK"] * expected["calls"])
                self.assertEqual(s.key(), expected["key"])
                self.assertEqual(result["outstanding"], [REGIONS[x] for x in expected["pending"]])
                self.assertEqual([x[2] for x in s.records.values()], expected["live"])
                spans = [(base, data[0]) for base, data in s.records.items()]
                self.assertEqual(free_pages(s.raw), set(range(10, 18)) - occupied(spans))
                requests = {"rollback": [(MAIN, 2, 2, True)], "low": [(LOW, 2, 3, True)],
                            "main": [(LOW, 2, 3, True), (MAIN, 2, 4, True)]}
                self.assertEqual(s.releases, requests[row["point"]])
                history, snap = s.history.copy(), lease.snapshot()
                for response in (lease.acquire((12, 14), 1), lease.check(), lease.close(),
                                 run_cycle(lease, SyntheticTarget(), self.emit)):
                    self.assertEqual(response["status"], "quarantined")
                self.assertEqual(lease.snapshot(), snap)
                self.assertEqual(s.history, history)
                self.assertEqual(self.calls, ["OK"] * expected["calls"])
                json.dumps([result, snap, lease.diagnostics()])

    def test_bad_handle_type(self):
        allocate = self.probe.allocate_at
        with patch.object(self.probe, "allocate_at",
                          lambda *a: {**allocate(*a), "handle": []}):
            r = run_cycle(self.lease, SyntheticTarget(), self.emit, keep=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(r["state"], "quarantined")
        self.assertEqual(self.probe.releases, [])

    def test_failed_allocation_with_base(self):
        allocate = self.probe.allocate_at

        def contradictory(*args):
            self.probe.allocate_at = allocate
            return dict(status="stale_key", base=MAIN, key=1, handle=None)

        self.probe.allocate_at = contradictory
        r = run_cycle(self.lease, SyntheticTarget(), self.emit)
        self.assertFalse(self.calls)
        self.assertEqual(r["state"], "quarantined")
        self.assertEqual(self.probe.key(), 1)

    def test_diagnostics_ignore_untrusted_values(self):
        self.lease.acquire((12, 14), 1)

        def invalid(base, pages, key, handle):
            return dict(status="not_owner", base=None, key=handle)

        self.probe.release_owned = invalid
        response = self.lease.close()
        self.assertEqual(response["status"], "cleanup_failed")
        self.assertTrue(all(e["key"] is None or type(e["key"]) is int
                            for e in self.lease.diagnostics()))
        json.dumps([response, self.lease.diagnostics()])

    def test_uncommitted_last_release(self):
        release = self.probe.release_owned

        def forged(base, pages, key, handle):
            if base == MAIN:
                return dict(status="ok", base=base, key=key + 1)
            return release(base, pages, key, handle)

        self.probe.release_owned = forged
        r = run_cycle(self.lease, SyntheticTarget(), self.emit)
        self.assertEqual(self.probe.key(), 4)
        self.assertEqual(r["state"], "quarantined")
        self.assertEqual(r["outstanding"], [[MAIN, 2]])

    def test_old_handle_with_fresh_version(self):
        s = self.probe.raw
        first = s.allocate_at(MAIN, 2, 1)
        self.assertEqual(s.release_owned(MAIN, 2, 2, first["handle"])["status"], "ok")
        current = s.allocate_at(MAIN, 2, 3)
        for old in [first["handle"], object(), None]:
            self.assertEqual(s.release_owned(MAIN, 2, 4, old)["status"], "not_owner")
            self.assertNotIn(10, free_pages(s))
        self.assertEqual(s.release_owned(MAIN, 2, 4, current["handle"])["status"], "ok")

    def test_replacement_after_commit_before_readback(self):
        release = self.probe.release_owned

        def reallocate(base, pages, key, handle):
            reply = release(base, pages, key, handle)
            self.probe.other(base, pages, "replacement")
            return reply

        self.probe.release_owned = reallocate
        r = run_cycle(self.lease, SyntheticTarget(), self.emit)
        self.assertEqual(r["status"], "ownership_unknown")
        self.assertEqual(r["outstanding"], [[MAIN, 2], [LOW, 2]])
        self.assertEqual(self.probe.releases, [(LOW, 2, 3, True)])
        self.assertEqual(self.probe.records[LOW][-1], "replacement")
        self.assertEqual(self.lease.close()["status"], "quarantined")
        self.assertEqual(self.probe.key(), 5)
        self.assertEqual(free_pages(self.probe.raw), set(range(12, 16)))

    def test_readback_failure_does_not_retry(self):
        release = self.probe.release_owned

        def lose_readback(*args):
            reply = release(*args)
            self.probe.read_map = lambda capacity: None
            return reply

        self.probe.release_owned = lose_readback
        r = run_cycle(self.lease, SyntheticTarget(), self.emit)
        self.assertEqual(r["status"], "ownership_unknown")
        self.assertEqual(r["outstanding"], [[MAIN, 2], [LOW, 2]])
        self.assertEqual(self.lease.close()["status"], "quarantined")
        self.assertEqual(self.probe.releases, [(LOW, 2, 3, True)])
        self.assertEqual(self.probe.key(), 4)
        self.assertEqual(free_pages(self.probe.raw), set(range(12, 18)))

    def test_independent_sessions_and_opaque_identity(self):
        class Impostor:
            def __eq__(self, other):
                raise AssertionError("must compare identities")

            def __hash__(self):
                raise AssertionError("must not hash credentials")

        s, t = self.probe.raw, session(self.doc["memory"])
        first = s.allocate_at(MAIN, 2, 1)["handle"]
        second = t.allocate_at(MAIN, 2, 1)["handle"]
        for invalid in (second, Impostor(), [], {}):
            self.assertEqual(s.release_owned(MAIN, 2, 2, invalid)["status"], "not_owner")
        self.assertEqual(t.release_owned(MAIN, 2, 2, second)["status"], "ok")
        self.assertEqual(s.release_owned(MAIN, 2, 2, first)["status"], "ok")

    def test_simultaneous_release_and_read(self):
        for _ in range(100):
            s = session(self.doc["memory"])
            first = s.allocate_at(MAIN, 2, 1)
            second = s.allocate_at(LOW, 2, 2)
            before = s.read_map(4096)
            barrier = threading.Barrier(3, timeout=4)
            results = [None] * 3

            def worker(index, call):
                try:
                    barrier.wait()
                    results[index] = call()
                except Exception as exc:
                    results[index] = exc

            calls = [lambda: s.release_owned(MAIN, 2, 3, first["handle"]),
                     lambda: s.release_owned(LOW, 2, 3, second["handle"]),
                     lambda: s.read_map(4096)]
            workers = [threading.Thread(target=worker, args=(i, call), daemon=True)
                       for i, call in enumerate(calls)]
            for thread in workers:
                thread.start()
            for thread in workers:
                thread.join(5)
                self.assertFalse(thread.is_alive())
            self.assertTrue(all(type(r) is dict for r in results))
            self.assertCountEqual([r["status"] for r in results[:2]], ["ok", "stale_key"])
            after = s.read_map(4096)
            self.assertIn(results[2], [before, after])
            self.assertEqual(after["key"], 4)
            base, handle = ((MAIN, first["handle"]) if results[0]["status"] == "stale_key"
                            else (LOW, second["handle"]))
            self.assertEqual(free_pages(s), set(range(10, 18)) - occupied([(base, 2)]))
            self.assertEqual(s.release_owned(base, 2, 4, handle)["status"], "ok")
            self.assertEqual(free_pages(s), set(range(10, 18)))


if __name__ == "__main__":
    unittest.main()
