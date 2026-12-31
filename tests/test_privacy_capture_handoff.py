"""Production session wiring, in memory. No driver, desktop, listener or live files."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import server


class ClickHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Use only enable_supervision and the final send gate from the real Session.
        self.session = object.__new__(server.Session)
        self.session.control = server.ControlState(Path(temp.name) / 'owner')
        self.session.lock = threading.RLock()
        self.session.driver = Mock()
        self.session.expired = lambda: False
        self.capture = Mock(return_value=(b'synthetic frame', 'image/png'))
        with patch.object(server, 'audit'):
            self.model = self.session.enable_supervision(capture=self.capture)
        self.model.clock = lambda: 100.

    def ui(self, op, **fields):
        return self.model.request('companion', dict(op=op, **fields))

    def agent(self, op, epoch, **fields):
        return self.model.request('agent', dict(op=op, epoch=epoch, **fields))

    def test_click_enters_human_handoff_without_review_or_dispatch(self):
        self.ui('monitor', healthy=True)
        epoch = self.ui('hand_back')['state']['epoch']
        frame = self.agent('frame', epoch)['frame_id']
        self.assertTrue(self.agent('plan', epoch, frame_id=frame, summary='Choose an item', step='Select item')['ok'])
        click = dict(kind='click', x=.5, y=.5)
        result = self.agent('propose', epoch, frame_id=frame, action=click, label='Select item')
        state = result['state']
        self.assertFalse(result['ok'])
        self.assertEqual(state['phase'], 'WAITING_FOR_USER')
        self.assertIsNone(state['pending'])
        self.assertIsNone(state['pointer'])
        self.assertIn('target', state['handoff']['reason'].lower())
        self.assertIn('Mac', state['handoff']['user_instruction'])
        self.assertNotEqual(state['epoch'], epoch)
        self.assertFalse(self.ui('approve', id='none')['ok'])
        self.assertFalse(self.agent('frame', state['epoch'])['ok'])
        self.assertFalse(self.agent('execute', epoch, id='none')['ok'])
        resume = self.ui('hand_back')['state']
        self.assertTrue(resume['checking'])
        self.assertFalse(self.agent('propose', resume['epoch'], frame_id=frame, action=click, label='Select item')['ok'])
        self.assertFalse(self.agent('execute', resume['epoch'], id='none')['ok'])
        self.capture.assert_called_once()
        self.assertEqual(self.session.driver.mock_calls, [])

    def test_final_send_gate_refuses_click_without_contacting_driver(self):
        with self.assertRaisesRegex(server.DriverError, 'verified click target unavailable'):
            self.session._send_approved(dict(kind='click', x=.5, y=.5))
        self.assertEqual(self.session.driver.mock_calls, [])

    def test_capture_denial_withholds_even_a_previous_good_frame(self):
        self.ui('monitor', healthy=True)
        epoch = self.ui('hand_back')['state']['epoch']
        self.assertIn('image', self.agent('frame', epoch))
        self.capture.side_effect = RuntimeError('Private capture unavailable')
        result = self.agent('frame', epoch)
        self.assertFalse(result['ok'])
        self.assertNotIn('image', result)
        self.assertNotIn('frame_id', result)
        self.assertEqual(result['state']['phase'], 'WAITING_FOR_USER')
        self.assertIsNone(result['state']['pending'])
        self.assertEqual(self.session.driver.mock_calls, [])

    def test_key_still_requires_review_and_native_refusal_is_final(self):
        def propose(epoch):
            frame = self.agent('frame', epoch)['frame_id']
            self.assertTrue(self.agent('plan', epoch, frame_id=frame, summary='Navigate', step='Move focus')['ok'])
            return self.agent('propose', epoch, frame_id=frame, action={'kind': 'key', 'key': 'Tab'}, label='Move focus')

        self.ui('monitor', healthy=True)
        epoch = self.ui('hand_back')['state']['epoch']
        ticket = propose(epoch)['state']['pending']['id']
        self.assertFalse(self.agent('execute', epoch, id=ticket)['ok'])
        self.assertEqual(self.session.driver.mock_calls, [])
        resumed = self.ui('approve', id=ticket)['state']['epoch']
        self.assertTrue(propose(resumed)['ok'])
        self.session.driver.call.return_value = {'refusal': 'protected target'}
        result = self.agent('execute', resumed, id=ticket)
        self.assertFalse(result['ok'])
        self.assertIsNone(result['state']['pending'])
        self.assertFalse(self.agent('execute', resumed, id=ticket)['ok'])
        self.session.driver.call.assert_called_once_with('press_key', {'scope': 'desktop', 'delivery_mode': 'foreground', 'key': 'Tab'})
