"""Offline tests for the synthetic memory map and page services together."""
import copy
import hashlib
import json
from pathlib import Path
import random
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from uefi_memory import build_map
from uefi_services import PageServices, boot_gate

PAGE = 4096
U64 = (1 << 64) - 1
DIGEST = "2aecf0e104c68c15434ee7a489212f607e6e24448f73979ee142e382073fd4c8"


def sample(**changes):
    data = dict(translation="identity", reserved_complete=True,
                dynamic_pending=0, ram=[[0, 8 * PAGE]], reserved=[])
    return {**data, **changes}


def runs(owners, occupied):
    """Page-by-page oracle. Never merge across a source bank boundary."""
    free = []
    for bank in owners:
        start = None
        for i in bank:
            if i in occupied:
                if start is not None:
                    free.append([start * PAGE, i * PAGE])
                start = None
            elif start is None:
                start = i
        if start is not None:
            free.append([start * PAGE, bank.stop * PAGE])
    return free


class HostTests(unittest.TestCase):
    def test_shared_scenarios(self):
        raw = (ROOT / "fixtures/uefi-v1.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), DIGEST)
        fixture = json.loads(raw)
        self.assertEqual(fixture["page_size"], PAGE)
        self.assertEqual(len(fixture["cases"]), 12)
        self.assertEqual(len({c["id"] for c in fixture["cases"]}), 12)
        for case in fixture["cases"]:
            with self.subTest(case=case["id"]):
                data = copy.deepcopy(case["input"])
                mapping = build_map(data)
                self.assertEqual(data, case["input"])
                self.assertEqual(mapping, case["map"])
                svc = PageServices(mapping)
                before = svc.get_memory_map()
                key = int(mapping["status"] == "ok")
                self.assertEqual(before, dict(status=mapping["status"],
                                              key=key, free=mapping["free"]))
                base, count = case["request"]
                outcome = svc.allocate_pages(base, count)
                self.assertEqual(outcome, case["expected"])
                if outcome != "ok":
                    self.assertEqual(svc.get_memory_map(), before)
                    if not key:
                        self.assertEqual(svc.free_pages(None, 0), "blocked")
                        self.assertEqual(svc.get_memory_map(), before)
                    continue
                banks = [range(a // PAGE, b // PAGE) for a, b in before["free"]]
                taken = range(base // PAGE, base // PAGE + count)
                changed = dict(status="ok", key=2, free=runs(banks, taken))
                self.assertEqual(svc.get_memory_map(), changed)
                self.assertEqual(svc.allocate_pages(base, count), "unavailable")
                self.assertEqual(svc.get_memory_map(), changed)
                self.assertEqual(svc.free_pages(base, count), "ok")
                self.assertEqual(svc.get_memory_map(), {**before, "key": 3})
                self.assertEqual(svc.free_pages(base, count), "not_allocated")
                self.assertEqual(svc.get_memory_map(), {**before, "key": 3})
                self.assertEqual(mapping, case["map"])

    def test_validation_precedence(self):
        data = sample(translation="unknown", reserved_complete=False,
                      dynamic_pending=1, ram=[[0, 24], [21, 62]])
        for reason, update in [
            ("translation_unknown", dict(translation="identity")),
            ("reserved_incomplete", dict(reserved_complete=True)),
            ("dynamic_unknown", dict(dynamic_pending=0)),
            ("ram_overlap", dict(ram=[[1, PAGE]])),
            ("no_free_pages", {}),
        ]:
            self.assertEqual(build_map(data), dict(status="blocked", reason=reason, free=[]))
            data.update(update)
        bad = [sample(ram=[[0, True]]), sample(ram=[[0, 1.0]]),
               sample(reserved=[[0, U64]]), sample(ram=[[U64-2, U64]]),
               sample(translation="unknown", extra="ignored"), sample(dynamic_pending=False)]
        for field in sample():
            data = sample()
            del data[field]
            bad.append(data)
        for data in bad:
            mapping = build_map(data)
            self.assertEqual(mapping, dict(status="blocked", reason="invalid_input", free=[]))
            self.assertEqual(PageServices(mapping).allocate_pages(0, 1), "blocked")

    def test_forged_maps(self):
        valid = build_map(sample())
        for bad in (None, {}, {**valid, "reason": "no_free_pages"},
                    {**valid, "status": "blocked", "reason": "dynamic_unknown"},
                    {**valid, "extra": 1}, {**valid, "free": []},
                    {**valid, "free": [[PAGE, 2 * PAGE], [0, PAGE]]},
                    {**valid, "free": [[0, 2 * PAGE], [PAGE, 3 * PAGE]]},
                    {**valid, "free": [[False, PAGE]]}, {**valid, "free": [[1, PAGE]]}):
            with self.assertRaises(ValueError):
                PageServices(bad)

    def test_uint64_and_atomic_failure(self):
        top = U64 + 1 - PAGE
        mapping = build_map(sample(ram=[[0, top]]))
        svc = PageServices(mapping)
        self.assertEqual(svc.allocate_pages(top-PAGE, 1), "ok")
        before = svc.get_memory_map()
        for base, count in [(top, 1), (0, 2**52), (False, 1), (0, True),
                            (-PAGE, 1), (0, 0), (0, 1.0), ("0", 1), (1, 1)]:
            for fn in (svc.allocate_pages, svc.free_pages):
                self.assertEqual(fn(base, count), "invalid_request")
                self.assertEqual(svc.get_memory_map(), before)
        self.assertEqual(svc.free_pages(top-PAGE, 1), "ok")
        self.assertEqual(svc.get_memory_map(), dict(status="ok", key=3, free=[[0, top]]))

    def test_exhaustion_ownership_and_isolation(self):
        mapping = build_map(sample(ram=[[0, 2*PAGE], [2*PAGE, 4*PAGE]]))
        original = copy.deepcopy(mapping["free"])
        svc = PageServices(mapping)
        mapping["free"][0][1] = 0
        svc.get_memory_map()["free"][0][1] = 0
        self.assertEqual(svc.get_memory_map()["free"], original)
        self.assertEqual(svc.allocate_pages(PAGE, 2), "unavailable")
        self.assertEqual(svc.allocate_pages(0, 2), "ok")
        self.assertEqual(svc.allocate_pages(2*PAGE, 2), "ok")
        for base, count in [(0, 1), (PAGE, 1), (0, 4)]:
            self.assertEqual(svc.free_pages(base, count), "not_allocated")
            self.assertEqual(svc.get_memory_map(), dict(status="ok", key=3, free=[]))
        self.assertEqual(svc.free_pages(2*PAGE, 2), "ok")
        self.assertEqual(svc.free_pages(0, 2), "ok")
        self.assertEqual(svc.get_memory_map(), dict(status="ok", key=5, free=original))
        self.assertEqual(svc.allocate_pages(PAGE, 2), "unavailable")

    def test_page_oracle(self):
        rng = random.Random(20261225)
        for index in range(100):
            banks = [range(0, 8), range(8, 16)]
            cuts = [[x, x + rng.randrange(1, PAGE)] for x in
                    (rng.randrange(15 * PAGE) for _ in range(rng.randrange(4)))]
            busy = {p for p in range(16) if any(p * PAGE < hi and lo < (p+1) * PAGE
                                                 for lo, hi in cuts)}
            data = sample(ram=[[8*PAGE, 16*PAGE], [0, 8*PAGE]], reserved=cuts)
            svc = PageServices(build_map(data))
            claims = set()
            key = 1
            for step in range(50):
                start, count = rng.randrange(16), rng.randrange(1, 5)
                if rng.random() < 0.42:
                    if claims and rng.random() < 0.65:
                        start, count = rng.choice(sorted(claims))
                    expect = "not_allocated"
                    if (start, count) in claims:
                        claims.remove((start, count))
                        busy.difference_update(range(start, start + count))
                        expect = "ok"
                    got = svc.free_pages(start * PAGE, count)
                else:
                    pages = set(range(start, start + count))
                    expect = "unavailable"
                    if not pages & busy and any(pages.issubset(bank) for bank in banks):
                        claims.add((start, count))
                        busy.update(pages)
                        expect = "ok"
                    got = svc.allocate_pages(start * PAGE, count)
                key += int(expect == "ok")
                self.assertEqual(got, expect, (index, step))
                self.assertEqual(svc.get_memory_map(),
                                 dict(status="ok", key=key, free=runs(banks, busy)),
                                 (index, step))

    def test_board_match_never_authorizes_boot(self):
        for change in ({}, {"entry_el": None}, {"intermediary": None},
                       {"fallback": True}, {"translation": None}, {"psci_method": "hvc"}):
            fields = dict(board_match=True, translation="identity", psci_method="smc",
                          entry_el=1, intermediary=False)
            self.assertEqual(boot_gate(**{**fields, **change})["status"], "blocked")


if __name__ == "__main__":
    unittest.main(verbosity=2)
