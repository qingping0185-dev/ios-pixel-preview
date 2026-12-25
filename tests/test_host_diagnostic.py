"""Regression tests for board evidence, simulation controls."""
import copy
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
import caiman_host_board as board
import host_diagnostic as host

FIXTURE = ROOT/'fixtures/caiman-mp.json'
DOC = json.loads(FIXTURE.read_bytes())


def sample_document():
    """Minimal generated syntax fixture, not an upstream DTS file."""
    b = DOC['board']
    values = ', '.join(json.dumps(s) for s in b['compatible'])
    return f"""
    / {{
        board_id = <{b['board_id']}>;
        board_rev = <{b['board_rev']}>;
        fragment@boardbase {{
            target-path = "/";
            __overlay__ {{
                model = {json.dumps(b['model'])};
                compatible = {values};
            }};
        }};
    }};
    """


class InputTests(unittest.TestCase):
    def test_cli_blocks_with_no_callbacks(self):
        proc = subprocess.run([sys.executable, '-B', ROOT/'tools/host_diagnostic.py',
                               '--input', FIXTURE], capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data['board_match'])
        self.assertEqual(data['missing'], list(board.RUNTIME_FIELDS))
        self.assertEqual(data['marker_calls'], 0)
        self.assertFalse(data['allow_pack'] or data['returned_to_mock'])

    def test_real_description_cannot_become_mock_target(self):
        callback = Mock()
        self.assertEqual(host.simulate(DOC, callback).status, 'unknown_target')
        self.assertEqual(host.simulate(host.SyntheticTarget(identity='caiman'), callback).status,
                         'unknown_target')
        callback.assert_not_called()

    def test_no_promotion(self):
        for k in board.RUNTIME_FIELDS:
            bad = copy.deepcopy(DOC)
            bad['runtime'][k] = 'verified'
            with self.assertRaises(board.ValidationError):
                host.inspect_board(bad)
        for k, v in [('allow_pack', True), ('allow_pack', 0), ('host_only', 'true'),
                     ('target', 'unknown'), ('simulate', True), ('variant', 'OTHER')]:
            with self.assertRaises(board.ValidationError):
                host.inspect_board(dict(DOC, **{k: v}))

    def test_duplicate_json(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)/'input.json'
            data.write_text('{"target":"unknown","target":"caiman"}', encoding='utf8')
            with self.assertRaises(board.ValidationError):
                board.load_json_strict(data)

    def test_parser_boundaries(self):
        text = sample_document()
        self.assertEqual(board.parse_subset(text), DOC)
        self.assertEqual(board.parse_subset('/* ignored */\n'+text), DOC)
        for bad in (text.rstrip()[:-1], text.replace('board_id', 'board_/**/id'),
                    text.replace('0x60906', '0x60907'), text.replace('"/"', '"/soc"'),
                    text.replace('};', '}', 1), text.replace('0x010000', '0x010001')):
            with self.assertRaises((board.ParseError, board.ValidationError)):
                board.parse_subset(bad)

    def test_unpinned_source_cannot_claim_locked_revision(self):
        with tempfile.TemporaryDirectory(prefix='board check ') as folder:
            src, out = Path(folder)/'a.dts', Path(folder)/'b.json'
            src.write_text(sample_document(), encoding='utf8')
            out.write_bytes(b'unchanged')
            with patch('sys.stderr'):
                self.assertEqual(board.cmd_extract(src,out), 1)
                self.assertEqual(board.cmd_extract(src,src), 1)
            self.assertEqual(out.read_bytes(), b'unchanged')


COMMON_CASES = [
    (3, {'identity': 'unknown'}, 'unknown_target'),
    (6, {'memory': None}, 'no_map'),
    (7, {'return_to_mock': False}, 'return_unknown'),
    (8, {'output_available': False}, 'no_output'),
    (10, {}, 'marker_failed'), (11, {}, 'mock_marker'),
    (25, {'memory': ((8,16),(15,17))}, 'no_map'),
    (28, {'requested': (9,12)}, 'no_map'),
    (29, {'requested': (10,13)}, 'no_map'),
    (30, {'reserved': (0,0)}, 'no_map'),
    (32, {'requested': (15,17)}, 'no_map'),
    (37, {'requested': (20,21)}, 'no_map'),
    (39, {'requested': (10,10)}, 'no_map'),
    (40, {'requested': (14,16)}, 'mock_marker'),
    (41, {}, 'mock_marker'), (42, {'output_available': False}, 'no_output'),
    (43, {}, 'marker_failed'),
]


class MockTests(unittest.TestCase):
    def test_entry_mock_common_cases(self):
        # Match the expected outcomes of the named C fixture indices.
        cases = COMMON_CASES
        for index, settings, expected in cases:
            with self.subTest(c_case=index):
                callback = Mock(return_value=index not in (10,43))
                outcome = host.simulate(host.SyntheticTarget(**settings), callback)
                self.assertEqual(outcome.status, expected)
                self.assertEqual(callback.call_count, int(expected in ('mock_marker','marker_failed')))

    def test_marker_once(self):
        output = Mock(return_value=True)
        result = host.simulate(host.SyntheticTarget(), output)
        self.assertEqual(result.status, 'mock_marker')
        self.assertTrue(result.returned_to_mock)
        self.assertFalse(result.allow_pack)
        output.assert_called_once_with('OK')

    def test_output_failure(self):
        output = Mock(return_value=False)
        self.assertEqual(host.simulate(host.SyntheticTarget(), output).status, 'marker_failed')
        output.assert_called_once_with('OK')

    def test_stop_before_callback(self):
        output = Mock()
        for field, value, status in [
            ('identity', 'unknown', 'unknown_target'), ('has_entry', False, 'no_entry'),
            ('return_to_mock', None, 'return_unknown'), ('persistent_writes', None, 'storage_not_cleared'),
            ('persistent_writes', True, 'storage_not_cleared'), ('memory', None, 'no_map'),
            ('memory', ((8,11),(11,16)), 'no_map'), ('memory', ((8,16),(15,17)), 'no_map'),
            ('memory', ((8,1 << 52),), 'no_map'), ('reserved', (9,11), 'no_map'),
            ('requested', (10,13), 'no_map'), ('output_available', False, 'no_output')]:
            with self.subTest(field=field, value=value):
                res = host.simulate(replace(host.SyntheticTarget(), **{field:value}), output)
                self.assertEqual(res.status, status)
                self.assertEqual(res.marker_calls, 0)
        output.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
