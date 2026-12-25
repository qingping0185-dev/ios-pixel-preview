"""End-to-end tests for synthetic memory, map sessions and window policies."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import random
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from uefi_memory import build_map
from uefi_services import PAGE as P
from uefi_session import MapSession
from uefi_window import plan_window, reserve_window

DIGEST = "4942e1e0ce30707a7bbef9ccedc4f5fe70a0e83f2658a64fec2031094f1d31d1"


def make_map(banks=None, pending=0):
    return build_map(dict(translation="identity", reserved_complete=True,
                          ram=banks if banks is not None else [[0, 16*P]],
                          reserved=[], dynamic_pending=pending))


def policy(**overrides):
    return {**dict(align_pages=1, min_pages=1, max_pages=4, ceiling=16*P,
                   low=dict(limit=16*P-1, pages=2), exclude=[]), **overrides}


def release_all(svc, result):
    for allocation in reversed(result["outstanding"]):
        if svc.release(*allocation)["status"] != "ok":
            raise AssertionError("failed to release a recorded allocation")


class SharedTests(unittest.TestCase):
    def test_vectors(self):
        raw = (ROOT / "fixtures/uefi-v2.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), DIGEST)
        doc = json.loads(raw)
        seen = set()
        for kind, size in (("max_cases", 14), ("read_cases", 8), ("window_cases", 18)):
            self.assertEqual(len(doc[kind]), size)
            for row in doc[kind]:
                with self.subTest(case=row["id"]):
                    seen.add(row["id"])
                    saved = deepcopy(row)
                    m = row["mapping"]
                    generated = make_map(m["free"]) if m["status"] == "ok" else make_map(pending=1)
                    self.assertEqual(generated, m)
                    svc = MapSession(generated, row.get("stride", 48))
                    before = svc.read_map(4096)
                    if kind == "max_cases":
                        got = svc.allocate_max(row["limit"], row["pages"], row["key"], row["exclude"])
                        if got["status"] == "ok":
                            self.assertEqual(got["key"], 2)
                            self.assertEqual(svc.release(got["base"], row["pages"])["key"], 3)
                        else:
                            self.assertEqual(svc.read_map(4096), before)
                    elif kind == "read_cases":
                        got = svc.read_map(row["capacity"])
                        if got["status"] != "ok":
                            self.assertEqual((got["key"], got["free"]), (None, []))
                        self.assertEqual(svc.read_map(4096), before)
                    else:
                        got = reserve_window(svc, row["policy"])
                        self.assertEqual(set(got), {"status","attempts","trace","window","low","outstanding"})
                        claims = [pair for pair in (got["window"], got["low"]) if pair is not None]
                        self.assertEqual(got["outstanding"], claims)
                        release_all(svc, got)
                    self.assertEqual({k:got[k] for k in row["expected"]}, row["expected"])
                    self.assertEqual(svc.read_map(4096)["free"], before["free"])
                    self.assertEqual(saved, row)
        self.assertEqual(len(seen), 40)

    def test_external_allocation_survives_retry(self):
        class ChangeOnce(MapSession):
            changed = False

            def allocate_max(self, limit, pages, key, exclude):
                if not self.changed:
                    self.changed = True
                    self.external = self.allocate_at(8*P, 1, key)
                return super().allocate_max(limit, pages, key, exclude)

        svc = ChangeOnce(make_map())
        result = reserve_window(svc, policy())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual([e["key"] for e in result["trace"]], [None,1,2,3,4,None,4,5,6])
        self.assertEqual(svc.external["status"], "ok")
        self.assertEqual(result["outstanding"], [[0,4],[14*P,2]])
        release_all(svc, result)
        self.assertEqual(svc.read_map(1024)["free"], [[0,8*P],[9*P,16*P]])
        self.assertEqual(svc.release(8*P,1)["status"], "ok")

    def test_stale_budget(self):
        class Busy(MapSession):
            def allocate_at(self, base, pages, key):
                super().allocate_at((15-key)*P, 1, key)
                return super().allocate_at(base, pages, key)

        svc = Busy(make_map())
        result = reserve_window(svc, policy())
        self.assertEqual((result["status"],result["attempts"]), ("retry_limit",3))
        self.assertEqual(result["outstanding"], [])
        self.assertEqual(svc.read_map(4096)["free"], [[0,12*P],[15*P,16*P]])
        self.assertEqual([x["op"] for x in result["trace"]], ["read_map","read_map","allocate_at"]*3)

    def test_resize_after_split(self):
        class Split(MapSession):
            def read_map(self, capacity):
                if capacity == 48:
                    self.allocate_at(8*P,1,1)
                return super().read_map(capacity)

        svc = Split(make_map())
        result = reserve_window(svc, policy(low=None))
        self.assertEqual(result["status"], "ok")
        self.assertEqual([e["capacity"] for e in result["trace"] if e["op"]=="read_map"],[0,48,96])
        release_all(svc,result)
        self.assertEqual(svc.read_map(96)["free"],[[0,8*P],[9*P,16*P]])

    def test_rollback_failure_is_visible(self):
        class FailOnce(MapSession):
            failed = False

            def release(self, base, pages):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("injected failure")
                return super().release(base, pages)

        svc = FailOnce(make_map())
        result = reserve_window(svc,policy(low=dict(limit=3*P-1,pages=2)))
        self.assertEqual(result["status"], "rollback_failed")
        self.assertEqual(result["outstanding"], [[0,4]])
        self.assertIsNone(result["window"])
        self.assertEqual(svc.read_map(48)["free"],[[4*P,16*P]])
        release_all(svc,result)
        self.assertEqual(svc.read_map(48)["free"],[[0,16*P]])

    def test_brute_force_joint_placement(self):
        rng = random.Random(20261225)
        for i in range(1000):
            with self.subTest(i=i):
                cut = rng.randrange(1,16)
                banks = [[0,cut*P],[cut*P,16*P]]
                holes = [[x,x+rng.randrange(1,P+1)] for x in
                         (rng.randrange(16*P) for _ in range(rng.randrange(4)))]
                align = rng.choice([1,2,4])
                limit = rng.randrange(16*P)
                low_n = rng.randrange(1,4)
                ceiling = rng.randrange(1,16*P+1)
                cfg = policy(align_pages=align,min_pages=align,max_pages=align*2,
                             ceiling=ceiling,exclude=holes,low=dict(limit=limit,pages=low_n))
                def available(base, n, end, excluded):
                    stop = base+n*P
                    return (stop <= end and any(a <= base and stop <= b for a,b in banks)
                            and not any(a < stop and base < b for a,b in excluded))
                candidates = [(n,-x) for x in range(0,16*P,P*align)
                              for n in (align,align*2) if available(x,n,ceiling,holes)]
                expected = []
                status = "no_window"
                if candidates:
                    n, neg = max(candidates)
                    start = -neg
                    possible = [x for x in range(0,16*P,P)
                                if available(x,low_n,limit+1,holes+[[start,start+n*P]])]
                    status = "low_unavailable"
                    if possible:
                        status = "ok"
                        expected = [[start,n],[max(possible),low_n]]
                svc = MapSession(make_map(banks))
                got = reserve_window(svc,cfg)
                self.assertEqual((got["status"],got["outstanding"]), (status,expected))
                release_all(svc,got)
                final = svc.read_map(96)
                self.assertEqual(final["free"],banks)
                self.assertEqual(final["key"],{"no_window":1,"low_unavailable":3,"ok":5}[status])


class InvalidResponses(unittest.TestCase):
    def test_nonpositive_key(self):
        snap=MapSession(make_map()).read_map(48)
        snap["key"]=0
        self.assertEqual(plan_window(snap,policy())["status"],"invalid_map")

    def test_short_header(self):
        for patch in ({"version":2},{"stride":47},{"key":1},{"needed":47},{"free":[[0,P]]}):
            class BadHeader(MapSession):
                def read_map(self, capacity):
                    value=super().read_map(capacity)
                    return {**value,**patch} if capacity==0 else value
            with self.subTest(patch=patch):
                result=reserve_window(BadHeader(make_map()),policy())
                self.assertEqual(result["status"],"invalid_map")
                self.assertEqual(len(result["trace"]),1)

    def test_stale_success_is_not_ownership(self):
        class FakeReceipt(MapSession):
            def allocate_at(self, base, pages, key):
                return dict(status="ok",key=key,base=base)

            def release(self,*args):
                raise AssertionError("unverified address")
        result=reserve_window(FakeReceipt(make_map()),policy(low=None))
        self.assertEqual(result["status"],"service_error")
        self.assertNotIn("release",[e["op"] for e in result["trace"]])

    def test_invalid_auxiliary_receipt(self):
        for address in (0,1,20*P,6*P,10*P):
            class WrongAux(MapSession):
                def allocate_max(self,limit,pages,key,exclude):
                    return dict(status="ok",key=key+1,base=address)
            with self.subTest(address=address):
                svc=WrongAux(make_map())
                result=reserve_window(svc,policy(exclude=[[6*P,7*P]]))
                self.assertEqual(result["status"],"service_error")
                self.assertEqual(result["outstanding"],[])
                self.assertEqual(svc.read_map(48)["free"],[[0,16*P]])

    def test_false_release(self):
        class BadRelease(MapSession):
            def release(self,base,pages):
                return dict(status="ok",base=base,key=2)
        result=reserve_window(BadRelease(make_map()),policy(low=dict(limit=P-1,pages=1)))
        self.assertEqual((result["status"],result["outstanding"]),("rollback_failed",[[0,4]]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
