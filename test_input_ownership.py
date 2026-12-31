"""Standalone HTTP regressions; no real driver, viewport, control file or tunnel."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import server


class InputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(server, 'Viewport'), patch.object(server, 'CuaDriver') as driver:
            self.session = server.Session('fixture', 60, 60, str(Path(tmp.name) / 'state'))
            self.driver = driver.return_value
        self.driver.call.return_value = {'ok': True}
        self.driver.desktop_frame.return_value = (b'', 'frame', 100, 100)
        self.session.viewport.screen_w = self.session.viewport.screen_h = 100
        self.http = server.make_server(self.session, '127.0.0.1', 0, False)
        t = threading.Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01})
        t.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(t.join)
        self.addCleanup(self.http.shutdown)
        ticket = json.loads(self.request('/launch?t=fixture', {})[1])['ticket']
        self.cookie = self.request('/redeem', {'ticket': ticket})[2]['Set-Cookie'].split(';')[0]

    def request(self, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.http.server_address, timeout=3)
        try:
            conn.request('POST' if body is not None else 'GET', path,
                         json.dumps(body) if body is not None else None, headers or {})
            r = conn.getresponse()
            return r.status, r.read(), r.headers
        finally:
            conn.close()

    def test_failed_agent_pause_blocks_phone_input(self):
        from unittest.mock import Mock
        lease = Mock()
        lease.pause_agent.return_value = False
        self.session.control.attach_lease(lease)
        self.session.control.set(mode='human')
        self.driver.reset_mock()
        status, _, _ = self.request('/input', {'action':'type','text':'sample'}, {'Cookie': self.cookie})
        self.assertEqual(status, 409)
        self.driver.call.assert_not_called()

    def test_every_input_obeys_authenticated_owner(self):
        for mode in ('agent', 'human', 'awaiting_human', 'invalid'):
            self.session.control.set(mode=mode)
            for panel in (True, False):
                allowed = mode in ('human', 'awaiting_human') if panel else mode == 'agent'
                for action in ('click', 'click_at', 'double_click', 'scroll', 'drag', 'key',
                               'hotkey', 'type', 'type_into_focused'):
                    with self.subTest(mode=mode, panel=panel, action=action):
                        self.driver.reset_mock()
                        body = dict(action=action, actor='agent' if panel else 'human',
                                    x=1, y=1, from_x=1, from_y=1, to_x=2, to_y=2, text='sample')
                        status, _, _ = self.request('/input' if panel else '/input?t=fixture',
                                                    body, {'Cookie': self.cookie} if panel else {})
                        self.assertEqual(status, 200 if allowed else 409)
                        self.assertEqual(self.driver.call.call_count, int(allowed))
                        if not allowed:
                            self.driver.desktop_frame.assert_not_called()

    def test_forwarded_query_input_is_not_local_automation(self):
        for header in ('Forwarded', 'X-Forwarded-For', 'CF-Connecting-IP'):
            self.assertEqual(self.request('/input?t=fixture', {'action': 'key'},
                                          {header: '127.0.0.1'})[0], 401)
        self.driver.call.assert_not_called()

    def test_uncertain_input_delivery_is_not_replayed(self):
        driver = server.CuaDriver()
        with patch.object(driver, 'start'), patch.object(driver, 'stop'), patch.object(
                driver, '_request', side_effect=server.DriverError('lost reply')) as request:
            with self.assertRaises(server.DriverError):
                driver.call('type_text', {'text': 'sample'})
            self.assertEqual(request.call_count, 1)

    def test_mcp_error_flag_survives_unpacking(self):
        driver = server.CuaDriver()
        with patch.object(driver, 'start'), patch.object(driver, '_request',
                return_value={'isError': True, 'content': []}):
            self.assertTrue(driver.call('press_key', {}).get('isError'))

    def test_restart_retains_human_ownership_with_pending_handoff(self):
        self.session.control.request_human('fixture')
        self.session.control.set(mode='human')
        restored = server.ControlState(self.session.control.path)
        restored.load()
        self.assertEqual(restored.get()['mode'], 'human')
        self.assertFalse(restored.get()['resume_token'])

    def test_raw_bearer_is_not_a_panel_cookie(self):
        self.assertNotEqual(self.cookie, 'sess=fixture')
        self.assertEqual(self.request('/input', {'action': 'key'}, {'Cookie': 'sess=fixture'})[0], 401)
        self.session.token = 'rotated'
        self.assertEqual(self.request('/input', {'action': 'key'}, {'Cookie': self.cookie})[0], 401)
        self.driver.call.assert_not_called()

    def test_driver_failures_are_redacted(self):
        self.session.control.set(mode='human')
        for failure in ({'ok': False, 'message': 'private'}, {'code': 'screen_locked'},
                        {'error': 'private'}, {'isError': True}, RuntimeError('private')):
            for action in ('type', 'type_into_focused'):
                with self.subTest(action=action, failure=type(failure)):
                    self.driver.call.side_effect = failure if isinstance(failure, Exception) else None
                    self.driver.call.return_value = failure
                    status, data, _ = self.request('/input', {'action': action, 'text': 'private'},
                                                   {'Cookie': self.cookie})
                    self.assertEqual(status, 502)
                    self.assertNotIn(b'private', data)


if __name__ == '__main__':
    unittest.main()
