"""Offline wire tests: only synthetic screens, loopback HTTP and disposable AF_UNIX."""
import base64
import copy
import importlib.util
import json
import os
import secrets
from pathlib import Path
import socket
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

# 16x9 grayscale synthetic screen with one light rectangle.
PNG = 'iVBORw0KGgoAAAANSUhEUgAAABAAAAAJCAAAAAAeQfPuAAAAFklEQVR4nGNQQAMMxAhsAQOSBEi1BQCdXRxppC53DAAAAABJRU5ErkJggg=='


class Protocol(unittest.TestCase):
    def setUp(self):
        # A short socket pathname is needed even if TMPDIR exceeds sun_path.
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sock = self.root / 'c'
        self.capability = secrets.token_bytes(32)
        self.snapshot = dict(phase='AGENT_DRIVING', epoch=12, task='Select the sample.',
                             checking=False, step='Start', summary='', pending=None)
        self.ops, self.posts, self.calls = [], [], []
        self.approve = True
        self.after_post = None
        self.after_op = None
        outer = self
        self.http_status = 200
        self.drop_execute_reply = False
        self.wire_decision = None
        # An endpoint/redirect regression may fail a fixture, never send data off host.
        original = socket.getaddrinfo
        def local_only(host, *args, **kwargs):
            if host != '127.0.0.1':
                raise AssertionError('fixture attempted non-loopback DNS/connection')
            return original(host, *args, **kwargs)
        guard = patch.object(socket, 'getaddrinfo', local_only)
        guard.start()
        self.addCleanup(guard.stop)

        class Control(socketserver.StreamRequestHandler):
            def handle(self):
                q = json.loads(self.rfile.readline())
                if q.pop('_agent_cap', None) != outer.capability.hex():
                    self.wfile.write(b'{"ok":false}\n'); return
                outer.ops.append(q)
                s = outer.snapshot
                op = q['op']
                extra = {}
                ok = True
                if op == 'status':
                    if s['phase'] == 'WAITING_FOR_USER' and s['pending'] and outer.approve:
                        s.update(phase='AGENT_DRIVING', epoch=s['epoch'] + 1, checking=True)
                        s['pending']['approved'] = True
                elif q['epoch'] != s['epoch'] or s['phase'] != 'AGENT_DRIVING':
                    ok = False
                elif op == 'frame':
                    extra = dict(frame_id='sample-' + str(len(outer.ops)), image=PNG, mime='image/png')
                elif op == 'plan':
                    s.update(summary=q['summary'], step=q['step'], checking=False)
                elif op == 'propose':
                    if s['pending'] is None:
                        s.update(epoch=s['epoch'] + 1, phase='WAITING_FOR_USER', checking=False)
                        s['pending'] = dict(id='ticket', approved=False, label=q['label'], action=q['action'])
                elif op == 'execute':
                    ok = q['id'] == 'ticket' and s['pending']['approved'] is True
                    s['pending'] = None
                elif op in ('finish', 'handoff'):
                    s.update(phase='DONE' if op == 'finish' else 'WAITING_FOR_USER', epoch=s['epoch'] + 1)
                else:
                    ok = False
                if outer.after_op:
                    outer.after_op(op)
                if op == 'execute' and outer.drop_execute_reply:
                    return
                self.wfile.write(json.dumps(dict(ok=ok, state=copy.deepcopy(s), **extra)).encode() + b'\n')

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.posts.append((self.path, req, dict(self.headers)))
                name, args = outer.calls.pop(0)
                if outer.after_post:
                    outer.after_post()
                data = json.dumps({'choices': [{'finish_reason': 'tool_calls', 'message': {'tool_calls': [
                    {'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}}]}).encode()
                if outer.wire_decision is not None:
                    data = json.dumps(outer.wire_decision).encode()
                self.send_response(outer.http_status)
                if outer.http_status == 307:
                    self.send_header('Location', 'https://fixture.invalid/v1/chat/completions')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        for server in [socketserver.UnixStreamServer(str(self.sock), Control), HTTPServer(('127.0.0.1', 0), Model)]:
            t = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            t.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.endpoint = 'http://127.0.0.1:%d/v1/chat/completions' % server.server_port
        self.sock.chmod(0o600)

    def run_worker(self, extra=(), managed=False):
        self.assertIsNotNone(importlib.util.find_spec('agent_worker'), 'companion worker is missing')
        import agent_worker as w
        with patch.object(w, 'POLL', 0.001):
            scope = [] if managed else ['--epoch', '12', '--allow-model']
            reader, writer = os.pipe()
            with os.fdopen(writer, 'wb') as pipe:
                pipe.write(self.capability)
            return w.main(['--socket', str(self.sock), '--supervisor-pid', str(os.getpid()),
                           '--capability-fd', str(reader), *scope,
                           '--model', 'fixture', '--endpoint', self.endpoint, '--audit-dir', str(self.root/'audit'), *extra])

    def test_approved_single_action_then_fresh_frame_and_finish(self):
        self.calls = [('propose_action', dict(summary='Select sample', step='Click sample', action=dict(kind='click', x=0.25, y=0.5))),
                      ('finish', dict(summary='Sample selected', step='Done'))]
        self.calls.insert(0, self.calls[0])  # Approval returns in a new epoch; re-observe and re-plan.
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'not-authorized', 'HTTPS_PROXY': 'http://invalid.test'}):
            self.assertEqual(self.run_worker(), 0)
        self.assertEqual([o['op'] for o in self.ops if o['op'] != 'status'],
                         ['frame', 'plan', 'propose', 'frame', 'plan', 'propose', 'execute', 'frame', 'plan', 'finish'])
        self.assertEqual(len(self.posts), 3)
        path, req, headers = self.posts[0]
        self.assertEqual(path, '/v1/chat/completions')
        self.assertNotIn('Authorization', headers)
        self.assertEqual(req['tool_choice'], 'required')
        self.assertIs(req['store'], False)
        self.assertEqual({t['function']['name'] for t in req['tools']}, {'propose_action', 'request_handoff', 'finish'})
        self.assertIn('data:image/png;base64,' + PNG, json.dumps(req['messages']))
        audits = list((self.root/'audit').glob('*.json'))
        self.assertEqual(len(audits), 1)
        record = json.loads(audits[0].read_bytes())
        self.assertEqual(record['result'], 'accepted')
        self.assertNotIn(PNG, audits[0].read_text())
        self.assertEqual(audits[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root/'audit').stat().st_mode & 0o777, 0o700)
        self.assertEqual(record['screenshot']['mime'], 'image/png')
        self.assertNotEqual(record['screenshot']['image'], PNG)
        self.assertTrue(base64.b64decode(record['screenshot']['image']).startswith(b'\x89PNG'))
        self.assertNotIn('Click sample', audits[0].read_text())

    def test_taskless_or_user_mode_never_observes_or_calls_model(self):
        for phase, task in [('AGENT_DRIVING', ' '), ('USER_DRIVING', 'sample'), ('WAITING_FOR_USER', 'sample'), ('PAUSED', 'sample')]:
            with self.subTest(phase=phase):
                self.ops.clear()
                self.snapshot.update(phase=phase, task=task, epoch=12)
                self.after_op = lambda op: self.snapshot.update(phase='DONE') if len(self.ops) == 3 else None
                self.assertEqual(self.run_worker(managed=True), 0)
                self.assertEqual([o['op'] for o in self.ops], ['status'] * 3)
                self.assertFalse(self.posts)
                self.assertFalse((self.root/'audit').exists())

    def test_stale_frame_or_model_or_plan_result_is_never_used(self):
        for where in ('frame', 'model', 'plan'):
            with self.subTest(where=where):
                self.ops.clear(); self.posts.clear()
                self.snapshot.update(phase='AGENT_DRIVING', epoch=12)
                def revoke(): self.snapshot.update(phase='USER_DRIVING', epoch=13)
                self.after_post = revoke if where == 'model' else None
                self.after_op = lambda op: revoke() if op == where else None
                self.calls = [('finish', dict(step='Done', summary='Done'))]
                self.assertEqual(self.run_worker(), 0)
                self.assertEqual(len(self.posts), int(where != 'frame'))
                self.assertFalse(any(q['op'] in ('finish', 'execute', 'propose') for q in self.ops))
                self.assertFalse((self.root/'audit').exists())

    def test_idle_worker_expires_old_audit_without_new_capture(self):
        root = self.root/'audit'
        root.mkdir(mode=0o700)
        old = root/('0000000000000000001-' + 'a'*32 + '.json')
        old.write_text('{}')
        self.snapshot.update(phase='PAUSED', task='')
        self.after_op = lambda op: self.snapshot.update(phase='DONE') if len(self.ops) >= 3 else None
        self.assertEqual(self.run_worker(managed=True), 0)
        self.assertFalse(old.exists())
        self.assertFalse(self.posts)

    def test_ambiguous_multi_tool_result_does_not_reach_control_plane(self):
        call = dict(type='function', function=dict(name='finish', arguments='{"summary":"Done","step":"Done"}'))
        self.wire_decision = {'choices': [{'finish_reason': 'tool_calls', 'message': {'tool_calls': [call, call]}}]}
        self.calls = [('ignored', {})]
        self.assertNotEqual(self.run_worker(), 0)
        self.assertTrue(any(o['op'] == 'handoff' for o in self.ops))
        self.assertFalse(any(o['op'] in ('plan', 'propose', 'execute', 'finish') for o in self.ops))

    def test_revoke_during_model_connect_sends_no_task_or_pixels(self):
        import http.client
        connect = http.client.HTTPConnection.connect
        def takeover(conn):
            connect(conn)
            self.snapshot.update(phase='USER_DRIVING', epoch=13)
        self.calls = [('finish', dict(step='Done', summary='Done'))]
        with patch.object(http.client.HTTPConnection, 'connect', takeover):
            self.assertEqual(self.run_worker(), 0)
        self.assertFalse(self.posts)
        self.assertFalse(any(o['op'] == 'plan' for o in self.ops))

    def test_denied_or_changed_ticket_never_observed_or_executed(self):
        for change in ('denied', 'replaced'):
            with self.subTest(change=change):
                self.ops.clear(); self.posts.clear(); self.approve = False
                self.snapshot.update(phase='AGENT_DRIVING', epoch=12, pending=None)
                self.calls = [('propose_action', dict(step='Click', summary='Select', action=dict(kind='click', x=0, y=0)))]
                def cancel(op):
                    if op == 'status' and self.snapshot['pending']:
                        if change == 'denied': self.snapshot.update(phase='PAUSED', epoch=15, pending=None)
                        else: self.snapshot['pending'].update(id='replaced')
                self.after_op = cancel
                self.assertEqual(self.run_worker(), 0)
                self.assertEqual(len(self.posts), 1)
                self.assertFalse(any(q['op'] == 'execute' for q in self.ops))

    def test_handoff_is_private_then_replans_on_handback(self):
        self.calls = [('request_handoff', dict(reason='Sign in', user_instruction='password PRIVATE-CANARY', resume_plan='Use PRIVATE-CANARY')),
                      ('finish', dict(step='Done', summary='Done'))]
        waited = []
        def resume(op):
            if op == 'status' and self.snapshot['phase'] == 'WAITING_FOR_USER':
                waited.append(op)
                if len(waited) == 3: self.snapshot.update(phase='AGENT_DRIVING', epoch=14, checking=True)
        self.after_op = resume
        self.assertEqual(self.run_worker(managed=True), 0)
        self.assertEqual([q['op'] for q in self.ops if q['op'] != 'status'], ['frame', 'handoff', 'frame', 'plan', 'finish'])
        self.assertEqual(len(waited), 3)
        self.assertNotIn('PRIVATE-CANARY', json.dumps(self.ops))
        self.assertFalse((self.root/'audit').exists())

    def test_different_replan_cannot_consume_old_approval(self):
        self.calls = [('propose_action', dict(summary='Select', step='Click', action=dict(kind='click', x=k, y=0))) for k in [0, 1]]
        self.assertNotEqual(self.run_worker(), 0)
        self.assertFalse(any(q['op'] == 'execute' for q in self.ops))

    def test_unconfirmed_dispatch_is_never_retried_or_claimed(self):
        self.calls = [('propose_action', dict(summary='Enter sample', step='Type', action=dict(kind='type', text='Private fixture')))] * 2
        self.drop_execute_reply = True
        self.assertNotEqual(self.run_worker(), 0)
        self.assertEqual(sum(q['op'] == 'execute' for q in self.ops), 1)
        files = list((self.root/'audit').glob('*.json'))
        self.assertEqual(len(files), 1)
        self.assertNotIn('Private fixture', files[0].read_text())
        self.assertEqual(json.loads(files[0].read_text())['result'], 'unknown')

    def test_untrusted_tool_calls_and_redirect_are_not_followed(self):
        for name, args, status in [('shell', {'cmd': 'fixture'}, 200), ('finish', {}, 200),
                ('propose_action', dict(summary='type', step='type', action={'kind':'type','text':'file:///etc/hosts'}), 200),
                ('propose_action', dict(summary='key', step='key', action={'kind':'key','key':'cmd+space'}), 200),
                ('propose_action', dict(summary='click', step='click', action={'kind':'click','x':True,'y':0}), 200),
                ('finish', dict(step='Done', summary='Done'), 307)]:
            with self.subTest(name=name, status=status):
                self.ops.clear(); self.posts.clear()
                self.http_status = status
                self.snapshot.update(phase='AGENT_DRIVING', epoch=12)
                self.calls = [(name, args)]
                self.assertNotEqual(self.run_worker(), 0)
                self.assertEqual(len(self.posts), 1)
                self.assertEqual([q['op'] for q in self.ops if q['op'] != 'status'], ['frame', 'handoff'])

    def test_remote_requires_task_consent_tls_and_explicit_endpoint(self):
        import agent_worker as w
        from argparse import Namespace
        params = dict(model='fixture', key_env=None, endpoint='https://example.invalid/v1/chat/completions',
                      allow_remote=True, allow_model=True, epoch=12)
        self.assertTrue(w.Model(Namespace(**params)).remote)  # Parsing only, never connects.
        for override in [dict(epoch=None), dict(allow_model=False), dict(allow_remote=False),
                         dict(endpoint='http://example.invalid/v1/chat/completions'),
                         dict(endpoint='https://key@example.invalid/v1/chat/completions'), dict(endpoint='file:///fixture')]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                w.Model(Namespace(**{**params, **override}))

    def test_unsafe_socket_or_directory_is_never_contacted(self):
        self.sock.chmod(0o666)
        self.assertNotEqual(self.run_worker(), 0)
        self.sock.chmod(0o600)
        self.root.chmod(0o755)
        self.assertNotEqual(self.run_worker(), 0)
        self.root.chmod(0o700)
        self.assertFalse(self.ops or self.posts)

    def test_no_handback_frame_or_typed_values_saved(self):
        self.snapshot['checking'] = True
        self.calls = [('propose_action', dict(summary='Do not store PrivateFixture', step='Type', action=dict(kind='type', text='PrivateFixture')))] * 2
        self.calls.append(('finish', dict(step='Done', summary='Done')))
        self.assertEqual(self.run_worker(), 0)
        files = list((self.root/'audit').glob('*.json'))
        self.assertEqual(len(files), 1)
        self.assertIsNone(json.loads(files[0].read_text())['screenshot'])
        self.assertNotIn('PrivateFixture', files[0].read_text())

    def test_audit_count_and_age_are_bounded(self):
        import agent_worker as w
        root = self.root/'audit'
        with patch.object(w, 'AUDIT_LIMIT', 2):
            for i in range(5): w.audit(root, 'key', 'accepted', None)
        self.assertEqual(len(list(root.iterdir())), 2)
        oldest = root/('0000000000000000001-' + 'a'*32 + '.json')
        oldest.touch()
        w.audit(root, 'key', 'unknown', None)
        self.assertFalse(oldest.exists())

    def test_real_coordinator_dispatches_exactly_once_with_synthetic_desktop(self):
        # The wire peer and state machine are production code; only capture,
        # GUI delivery, monotonic clock, and owner button clicks are fixtures.
        from supervisor import LocalAuthority, Supervisor
        from unittest.mock import Mock
        lock = threading.RLock()
        class Owner:
            def get(self): return {'mode': self.mode}
            def set(self, **updates): self.mode = updates['mode']
            mode = 'agent'
        owner, send = Owner(), Mock()
        capture = Mock(return_value=(base64.b64decode(PNG), 'image/png'))
        coordinator = Supervisor(owner, lock, capture=capture, send=send, audit=Mock(), clock=lambda: 0.)
        def ui(op, **fields):
            result = coordinator.request('companion', dict(op=op, **fields))
            self.assertTrue(result['ok'])
        ui('set_task', task='Synthetic sample only.')
        ui('monitor', healthy=True)
        ui('hand_back')
        class FixtureOwner:
            def request(self, role, req):
                if req['op'] == 'status' and coordinator.pending and not coordinator.pending['approved']:
                    ui('approve', id=coordinator.pending['id'])
                return coordinator.request(role, req)
        action = dict(kind='click', x=0.25, y=0.50)
        self.calls = [('propose_action', dict(summary='Select', step='Click', action=action))] * 2
        self.calls.append(('finish', dict(step='Done', summary='Done')))
        path = self.root/'z'/'s'
        with LocalAuthority(FixtureOwner(), path, agent_capability=self.capability):
            self.assertEqual(self.run_worker(['--socket', str(path)], managed=True), 0)
        send.assert_called_once_with(action)
        self.assertEqual(coordinator.phase, 'DONE')
        self.assertEqual(len(self.posts), 3)
        self.assertGreaterEqual(capture.call_count, 4)


