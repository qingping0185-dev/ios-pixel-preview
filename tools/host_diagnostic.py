"""Offline entry checks for ios-pixel. This module has no device backends."""
import argparse
import hashlib
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys

from caiman_host_board import (RUNTIME_FIELDS, ValidationError, load_json_strict,
                               validate_description)


@dataclass(frozen=True)
class Result:
    status: str
    board_match: bool = False
    missing: tuple[str, ...] = ()
    marker_calls: int = 0
    returned_to_mock: bool = False
    allow_pack: bool = False
    fallback_allowed: bool = False
    reason_codes: tuple[str, ...] = ()


G4_REVIEW = Path(__file__).resolve().parents[1] / 'fixtures/g4-review.json'
G4_DIGEST = 'ce783f6494b755ea166db749930e50fffe65645ead5b505687832d017687ae5f'


def evaluate_board(description, review):
    """Compare against one reviewed snapshot. No caller-supplied trust flag."""
    validate_description(description)
    canonical = json.dumps(review, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(canonical).hexdigest() != G4_DIGEST:
        raise ValidationError('G4 evidence differs from the reviewed snapshot')
    facts = review['facts']
    for key in ('psci_method', 'timer_clock_frequency', 'gicr_size', 'gicd_size'):
        if facts['google-source'][key] != facts['device-record'][key]:
            raise ValidationError('inconsistent board evidence')
    missing = tuple(k for k in RUNTIME_FIELDS if description['runtime'][k] == 'unknown')
    reasons = tuple('RUNTIME_' + k.upper() + '_UNKNOWN' for k in missing)
    reasons += tuple('MISMATCH_' + r['field'].upper() for r in review['differences'])
    reasons += tuple('UNKNOWN_' + r['field'].upper() for r in review['unknowns'])
    return Result('blocked', board_match=True, missing=missing, reason_codes=reasons)


def inspect_board(description):
    """A public board description can identify a model, never a running device."""
    return evaluate_board(description, load_json_strict(G4_REVIEW))


@dataclass(frozen=True)
class SyntheticTarget:
    """A separate fixture with invented page numbers, never parsed from JSON."""
    identity: str = 'test-board'
    has_entry: bool = True
    memory: tuple[tuple[int, int], ...] | None = ((8, 16), (16, 18))
    requested: tuple[int, int] = (10, 12)
    reserved: tuple[int, int] = (8, 10)
    payload: tuple[int, int] = (12, 14)
    output_available: bool = True
    persistent_writes: bool | None = False
    return_to_mock: bool = True


def map_ok(target):
    # Like tests/mock_map.h, use half-open spans and exactly one descriptor.
    def valid(span):
        return (type(span) is tuple and len(span) == 2
                and all(type(p) is int for p in span)
                and 0 <= span[0] < span[1] < (1 << 52))

    def disjoint(spans):
        return all(valid(s) for s in spans) and all(
            a[1] <= b[0] or b[1] <= a[0]
            for i, a in enumerate(spans) for b in spans[i + 1:])

    memory = target.memory
    if not memory or type(memory) is not tuple or not disjoint(memory):
        return False
    if not disjoint((target.requested, target.reserved, target.payload)):
        return False
    start, end = target.requested
    return sum(lo <= start and end <= hi for lo, hi in memory) == 1


def simulate(target, output):
    """Test-only equivalent of the one-shot marker path in entry_mock.c."""
    if type(target) is not SyntheticTarget or target.identity != 'test-board':
        return Result('unknown_target')
    if target.has_entry is not True:
        return Result('no_entry')
    if target.return_to_mock is not True:
        return Result('return_unknown')
    if target.persistent_writes is not False:
        return Result('storage_not_cleared')
    if not map_ok(target):
        return Result('no_map')
    if target.output_available is not True or not callable(output):
        return Result('no_output')
    success = output('OK') is True
    return Result('mock_marker' if success else 'marker_failed',
                  marker_calls=1, returned_to_mock=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = inspect_board(load_json_strict(args.input))
    except (ValidationError, UnicodeError, RecursionError) as exc:
        print(json.dumps({'status': 'invalid', 'reason': str(exc),
                          'marker_calls': 0, 'allow_pack': False,
                          'fallback_allowed': False}), file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), indent=2))
    return 2  # Expected for every valid public description.


if __name__ == '__main__':
    raise SystemExit(main())
