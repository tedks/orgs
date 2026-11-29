#!/usr/bin/env python3
"""Contract tests for the shared read-only observation APIs."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).with_name('tmux-message.py')
PANE = f'%{1}'
SOCKET = '/tmp/test-socket'
RULE = '──────────────'


def load_screen(name, source=None):
    spec = importlib.util.spec_from_file_location(name, SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    if source is None:
        spec.loader.exec_module(module)
    else:
        exec(compile(source, str(SOURCE), 'exec'), module.__dict__)
    return module


screen = load_screen('response_frame_screen')


class ResponseFrameTests(unittest.TestCase):
    def test_frame_rows_match_row_reader(self):
        reply = '\x1b[38;5;231m●\x1b[39m visible reply\n'
        prompt = '❯\u00a0unsent draft'
        cases = (
            ('Claude', reply + RULE + '\n' + prompt + '\n' + RULE + '\n',
             2, ['● visible reply', RULE], prompt),
            ('Codex', reply + '› unsent draft\n\n  Any model · branch\n',
             1, ['● visible reply'], None),
            ('Codex with no response rows', '› \n\n  Any model · branch\n',
             0, [], None),
        )
        for name, raw, y, expected_rows, expected_prompt in cases:
            with self.subTest(layout=name), patch.object(screen, 'Tmux') as tmux:
                tmux.return_value.frame.return_value = screen.Frame(
                    raw, 2, y, history='● archived response\n' + raw)
                rows, claude_prompt, styled = screen.read_response_frame(PANE, SOCKET)
                self.assertEqual(rows, screen.read_response_rows(PANE, SOCKET))
                self.assertEqual((rows, claude_prompt, styled), (expected_rows, expected_prompt, raw))
                tmux.return_value.keys.assert_not_called()
                tmux.return_value.paste.assert_not_called()

    def test_claude_prompt_without_upper_rule_and_modal_are_unrecognized(self):
        no_rule = '● visible reply\n  additional output\n❯\u00a0draft\n' + RULE + '\n'
        modal = 'Quick safety check\n❯\u00a0Yes, I trust this folder\n  No, exit\n'
        for name, raw, y in (('no upper rule', no_rule, 2), ('modal', modal, 1)):
            with self.subTest(layout=name), patch.object(screen, 'Tmux') as tmux:
                tmux.return_value.frame.return_value = screen.Frame(raw, 2, y)
                self.assertIsNone(screen.read_response_frame(PANE, SOCKET))
                self.assertIsNone(screen.read_response_rows(PANE, SOCKET))

    def test_frame_and_row_readers_share_validation_and_errors(self):
        for reader in (screen.read_response_frame, screen.read_response_rows):
            with self.subTest(reader=reader.__name__):
                with self.assertRaisesRegex(screen.DeliveryError, 'invalid-observation-target'):
                    reader(PANE, 'relative')
                with self.assertRaisesRegex(screen.DeliveryError, 'invalid-observation-target'):
                    reader('session:window', SOCKET)
                with patch.object(screen, 'Tmux') as tmux:
                    tmux.return_value.frame.side_effect = subprocess.CalledProcessError(1, ['tmux', 'capture-pane'])
                    with self.assertRaisesRegex(screen.DeliveryError, 'observation-read-failed'):
                        reader(PANE, SOCKET)


def mutation_check():
    name = 'response_rows_diverge_from_frame'
    source = SOURCE.read_text()
    original = 'return frame[0] if frame is not None else None'
    assert source.count(original) == 1
    case = ResponseFrameTests('test_frame_rows_match_row_reader')
    baseline = case.run()
    assert baseline.testsRun == 1 and baseline.wasSuccessful(), baseline
    mutated = load_screen(name, source.replace(original, 'return frame[0][1:] if frame is not None else None'))
    with patch.object(sys.modules[__name__], 'screen', mutated):
        result = case.run()
    assert result.testsRun == 1 and result.failures and not result.errors, result
    print('killed:', name)


if __name__ == '__main__':
    if '--mutation-check' in sys.argv:
        mutation_check()
    else:
        unittest.main()
