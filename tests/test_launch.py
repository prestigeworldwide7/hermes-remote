"""Wire-level launch and privacy contract; only fake drivers and transient loopback sockets."""
import concurrent.futures
import json
import unittest
from unittest.mock import patch
import test_input_ownership as harness

EDGE = {'CF-Connecting-IP': '192.0.2.10', 'X-Forwarded-Proto': 'https'}


class Launch(unittest.TestCase):
    setUp = harness.InputTests.setUp
    request = harness.InputTests.request

    def issue(self):
        code, data, _ = self.request('/launch?t=fixture', {})
        self.assertEqual(code, 200)
        item = json.loads(data)
        self.assertGreater(item['expires_in'], 0)
        self.assertLessEqual(item['expires_in'], 90)
        return item['ticket']

    def redeem(self, ticket):
        return self.request('/redeem', {'ticket': ticket}, EDGE)

    def test_exchange(self):
        code, landing, headers = self.request('/open', headers=EDGE)
        self.assertEqual(code, 200)
        self.assertNotIn('Set-Cookie', headers)
        self.assertIn(b'/redeem', landing)
        self.assertEqual(self.request('/', headers=EDGE)[0], 401)
        ticket = self.issue()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(self.redeem, (ticket, ticket)))
        self.assertEqual(sorted(r[0] for r in responses), [200, 401])
        cookie = next(r[2]['Set-Cookie'] for r in responses if r[0] == 200)
        for flag in ('Secure', 'HttpOnly', 'SameSite=Strict'):
            self.assertIn(flag, cookie)
        cookie_headers = dict(EDGE, Cookie=cookie.split(';')[0])
        self.assertEqual(self.request('/', headers=cookie_headers)[0], 200)
        self.assertIn(self.request('/launch', {}, cookie_headers)[0], (401, 403))
        self.session.token = 'replacement'
        self.assertEqual(self.request('/', headers=cookie_headers)[0], 401)

    def test_sleep_does_not_extend_invitation(self):
        import time
        self.session.max_lifetime = self.session.idle_timeout = 1200
        ticket = self.issue()
        # On macOS the monotonic clock may not advance while asleep.
        with patch('server.time.time', return_value=time.time()+91):
            self.assertEqual(self.redeem(ticket)[0], 401)

    def test_old_expired_and_rotated_invitations_denied(self):
        a, b = self.issue(), self.issue()
        self.assertEqual(self.redeem(a)[0], 401)
        with patch('server.time.monotonic', return_value=1e15):
            self.assertEqual(self.redeem(b)[0], 401)
        c = self.issue()
        self.session.token = 'replacement'
        self.assertEqual(self.redeem(c)[0], 401)

    def test_human_handoff_is_private_and_requires_explicit_return(self):
        self.session.control.request_human('Private step')
        for path in ('/frame.jpg', '/view.jpg', '/fields', '/focus', '/consent'):
            self.assertEqual(self.request(path + '?t=fixture')[0], 409, path)
        for body in ({'action': 'hand_back'}, {'action': 'set_mode', 'mode': 'agent'}):
            self.assertIn(self.request('/control?t=fixture', body)[0], (403, 409))
        self.assertEqual(self.request('/control', {'action': 'request_human'}, {'Cookie': self.cookie})[0], 403)
        token = self.session.control.get()['resume_token']
        self.assertEqual(self.request('/control', {'action': 'hand_back', 'resume_token': token}, {'Cookie': self.cookie})[0], 200)
        self.assertFalse(self.session.control.get()['prompt'])

    def test_only_ownership_survives_restart_and_failed_writes_do_not_resume(self):
        control = self.session.control
        state = control.request_human('fixture secret prompt')
        self.assertEqual(json.loads(control.path.read_bytes()), {'mode': 'human'})
        with patch('server.write_private', side_effect=OSError('disk offline')):
            with self.assertRaises(OSError):
                control.complete(state['resume_token'])
        self.assertEqual(control.get()['mode'], 'awaiting_human')

    def test_invalid_persisted_handoff_does_not_enable_agent(self):
        from server import ControlState
        state = ControlState(self.session.control.path)
        state.path.write_text('{')
        state.load()
        self.assertEqual(state.get()['mode'], 'human')

    def test_unverified_or_mismatched_sidecars_are_not_signalled(self):
        import server, os
        record = self.session.control.path
        for identities in ({}, {'tunnel_pid': 'stale'}):
            record.write_text(json.dumps({'pid': os.getpid(), 'port': 8765, 'tunnel_pid': 1111, 'identities': identities}))
            with patch('server.subprocess.run') as ps, patch('server.os.kill') as kill:
                ps.return_value.stdout = 'cloudflared --url http://127.0.0.1:8765'
                server._kill_sidecars(str(record))
                self.assertFalse(any(c.args[1] != 0 for c in kill.call_args_list))

    def test_frame_converter_uses_private_scratch(self):
        import server, stat
        from pathlib import Path
        directories = []
        def convert(argv, **opts):
            dst = Path(argv[-1]); directories.append(dst.parent)
            self.assertEqual(stat.S_IMODE(dst.parent.stat().st_mode), 0o700)
            dst.write_bytes(b'synthetic-image')
        with patch('server.subprocess.run', side_effect=convert):
            for _ in range(2):
                self.assertEqual(server.png_to_jpeg(b'synthetic', 100), b'synthetic-image')
        self.assertNotEqual(*directories)
        self.assertFalse(any(d.exists() for d in directories))

    def test_stalled_driver_is_terminated_without_replaying_input(self):
        import server, threading, time
        from unittest.mock import Mock
        driver = server.CuaDriver(); proc = driver.proc = Mock()
        killed = threading.Event(); proc.kill.side_effect = killed.set
        proc.stdout.readline.side_effect = lambda: (killed.wait(.6) and '') or ''
        with patch.object(driver, 'REQUEST_TIMEOUT', .04, create=True):
            started = time.monotonic()
            with self.assertRaises(server.DriverError):
                driver._request('fixture', {})
            self.assertLess(time.monotonic() - started, .4)
            proc.kill.assert_called_once(); proc.stdin.write.assert_called_once()

    def test_permission_answer_needs_owner_control_and_confirmation(self):
        import consent
        live = {'host': 'UserNotificationCenter', 'text': 'fixture', 'buttons': [{'name': "Don't Allow"}, {'name': 'Allow'}]}
        with patch.object(self.session.consent, 'detect_now', return_value=live), \
             patch.object(consent, '_run_osascript', return_value='CLICKED|UserNotificationCenter|Allow') as press, \
             patch.object(consent.time, 'sleep'):
            # Agent: never, even with a valid local credential.
            self.assertEqual(self.request('/consent?t=fixture', {'button': 'Allow', 'confirm': True})[0], 403)
            # Owner watching (agent in control): must take over first.
            self.assertEqual(self.request('/consent', {'button': 'Allow', 'confirm': True}, {'Cookie': self.cookie})[0], 409)
            self.session.control.set(mode='human')
            self.assertEqual(self.request('/consent', {'button': 'Allow'}, {'Cookie': self.cookie})[0], 428)
            self.assertEqual(self.request('/consent', {'button': 'Quit', 'confirm': True}, {'Cookie': self.cookie})[0], 409)
            press.assert_not_called()
            code, body, _ = self.request('/consent', {'button': 'Allow', 'confirm': True}, {'Cookie': self.cookie})
            self.assertEqual(code, 200)
            self.assertEqual(press.call_args_list[0],
                             unittest.mock.call(consent.CLICK_SCRIPT, 'Allow', 'fixture'))
        with patch.object(self.session.consent, 'detect_now', return_value=None), \
             patch.object(consent, '_run_osascript') as press:
            self.assertEqual(self.request('/consent', {'button': "Don't Allow"}, {'Cookie': self.cookie})[0], 409)
            press.assert_not_called()  # nothing open: nothing pressed

    def test_a_credential_prompt_can_be_refused_from_the_phone(self):
        import consent
        live = {'host': 'SecurityAgent', 'protected': True, 'text': 'Chrome Safe Storage',
                'buttons': [{'name': 'Deny', 'kind': 'deny'}]}
        with patch.object(self.session.consent, 'detect_now', return_value=live), \
             patch.object(consent, '_run_osascript', return_value='CLICKED|SecurityAgent|Deny') as press, \
             patch.object(consent.time, 'sleep'):
            self.session.control.set(mode='human')
            code, body, _ = self.request('/consent', {'button': 'Deny', 'confirm': False},
                                         {'Cookie': self.cookie})
            self.assertEqual(code, 200, body)
            self.assertEqual(press.call_args_list[0],
                             unittest.mock.call(consent.CLICK_SCRIPT, 'Deny', 'Storage'))
            # The prompt's grant is not on offer, so it cannot be pressed.
            code, _, _ = self.request('/consent', {'button': 'Allow', 'confirm': True},
                                      {'Cookie': self.cookie})
            self.assertEqual(code, 409)

    def test_sensitive_typing_response_has_no_driver_echo(self):
        self.session.control.set(mode='human')
        self.driver.call.return_value = {'ok': True, 'details': 'synthetic-echo'}
        for action in ('type', 'type_into_focused'):
            code, body, _ = self.request('/input', {'action': action, 'text': 'sample', 'secure': True}, {'Cookie': self.cookie})
            self.assertEqual(code, 200)
            self.assertNotIn(b'synthetic-echo', body)
            self.assertNotIn(b'typed', body)

    def test_only_shipped_script_is_allowed_to_run(self):
        import hashlib, base64, re
        for target, headers in [('/open', EDGE), ('/', {'Cookie': self.cookie})]:
            _, page, h = self.request(target, headers=headers)
            policy = h['Content-Security-Policy'].split('script-src ')[1].split(';')[0]
            self.assertNotIn('unsafe-inline', policy)
            script, = re.findall(b'<script>(.*?)</script>', page, flags=re.S)
            self.assertIn(base64.b64encode(hashlib.sha256(script).digest()).decode(), policy)

    def test_panel_get_never_refreshes_the_browser_credential(self):
        _, _, headers = self.request('/', headers={'Cookie': self.cookie})
        self.assertNotIn('Set-Cookie', headers)

    def test_agent_refusal_does_not_probe_native_alert(self):
        with patch.object(self.session.consent, 'detect_now', return_value={'text': 'private-app-name'}) as probe, patch('server.Handler._consent_refusal', return_value={}):
            code, body, _ = self.request('/input?t=fixture', {'action': 'key'})
            self.assertEqual(code, 409)
            probe.assert_not_called()
            self.assertNotIn(b'private-app-name', body)

    def test_owner_refusal_carries_the_live_choices_without_probing(self):
        live = {'host': 'SecurityAgent', 'protected': True, 'text': 'Chrome Safe Storage',
                'buttons': [{'name': 'Deny', 'kind': 'deny'}]}
        self.session.control.set(mode='human')
        with patch.object(self.session.consent, 'cached', return_value=live) as cached, \
             patch.object(self.session.consent, 'detect_now') as probe, \
             patch('server.Handler._consent_refusal', return_value={}):
            code, raw, _ = self.request('/input', {'action': 'key'}, {'Cookie': self.cookie})
            self.assertEqual(code, 409)
            cached.assert_called_once()
            probe.assert_not_called()
            body = json.loads(raw)
            self.assertEqual(body['consent']['buttons'], [{'name': 'Deny', 'kind': 'deny'}])
            self.assertTrue(body['consent']['protected'])

    def test_private_actions_require_same_origin_browser_context(self):
        heads = {'Cookie': self.cookie, 'Sec-Fetch-Site': 'cross-site'}
        self.assertEqual(self.request('/control', {'action': 'take_over'}, heads)[0], 403)
        self.assertEqual(self.session.control.get()['mode'], 'agent')

    def test_end_revokes_access_even_if_a_driver_call_has_the_input_lock(self):
        import threading, time
        release = threading.Event()
        def busy():
            with self.session.lock:
                release.wait(1)
        worker = threading.Thread(target=busy); worker.start()
        self.session.on_end = lambda: None
        try:
            started = time.monotonic()
            self.assertEqual(self.request('/control', {'action': 'end_session'}, {'Cookie': self.cookie})[0], 200)
            self.assertLess(time.monotonic() - started, 0.65)
            self.assertEqual(self.request('/control', headers={'Cookie': self.cookie})[0], 410)
        finally:
            release.set(); worker.join()

    def test_master_not_accepted_at_public_origin(self):
        for path in ('/', '/status', '/control'):
            self.assertEqual(self.request(path + '?t=fixture', headers=EDGE)[0], 401)
        self.assertEqual(self.request('/launch?t=fixture', {}, EDGE)[0], 401)


if __name__ == '__main__':
    unittest.main()
