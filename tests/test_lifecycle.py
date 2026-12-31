"""Offline tests; import only copies of the launchers in a disposable directory."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        stack = self.enter = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        for name in ('start.py', 'stop.py', 'hermes-remote.py', 'lifecycle.py'):
            if (SOURCE / name).is_file():
                shutil.copyfile(SOURCE / name, self.root / name)
        stack.enter_context(patch.object(sys, 'path', [str(self.root), *sys.path]))
        stack.enter_context(patch.dict(sys.modules))
        sys.modules.pop('lifecycle', None)
        self.real_run = subprocess.run
        self.real_popen = subprocess.Popen
        self.run_cmd = stack.enter_context(patch.object(subprocess, 'run', side_effect=AssertionError('unexpected process inspection or launch')))
        self.spawn = stack.enter_context(patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected child launch')))
        self.kill = stack.enter_context(patch.object(os, 'kill'))
        stack.enter_context(patch.object(socket, 'socket', side_effect=AssertionError('unexpected socket')))
        stack.enter_context(patch('time.sleep'))
        stack.enter_context(patch.object(sys, 'argv', ['start.py', '--no-tunnel']))
        self.output = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.output))
        stack.enter_context(contextlib.redirect_stderr(self.output))
        self.state = self.root / 'state.json'

    def load(self, name):
        spec = importlib.util.spec_from_file_location(name, self.root / (name + '.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_stop_rejects_invalid_pid_before_signalling_any_role(self):
        for invalid in (-1, 0, 1, True, '42', 2**64):
            with self.subTest(invalid=invalid):
                self.state.write_text(json.dumps({'tunnel_pid': 42, 'pid': invalid}))
                self.state.chmod(0o600)
                self.assertNotEqual(self.load('stop').main(), 0)
                self.kill.assert_not_called()
                self.assertTrue(self.state.exists())

    def test_unverified_live_pid_is_not_signalled_and_record_survives(self):
        self.state.write_text(json.dumps({'pid': 42424}))
        self.state.chmod(0o600)
        self.assertNotEqual(self.load('stop').main(), 0)
        self.assertFalse(any(c.args[1] != 0 for c in self.kill.call_args_list))
        self.assertTrue(self.state.exists())

    def test_reused_pid_does_not_authorize_termination(self):
        self.state.write_text(json.dumps({'pid': 42424, 'identities': {'pid': 'prior-identity'}}))
        self.state.chmod(0o600)
        self.run_cmd.side_effect = None
        self.run_cmd.return_value = subprocess.CompletedProcess([], 0, '42424 501 Wed Sep  2 11:22:33 2026 /fixture/other\n', '')
        self.assertNotEqual(self.load('stop').main(), 0)
        self.assertFalse(any(c.args[1] != 0 for c in self.kill.call_args_list))
        self.assertTrue(self.state.exists())

    def test_stop_does_not_escalate_after_identity_changes(self):
        stop = self.load('stop')
        self.state.write_text(json.dumps({'pid': 42424, 'identities': {'pid': 'original'}}))
        self.state.chmod(0o600)
        current = ['original']
        def on_signal(pid, sig):
            if sig == signal.SIGTERM:
                current[0] = 'different'
        self.kill.side_effect = on_signal
        with patch.object(stop, 'identity', side_effect=lambda pid: current[0]), \
                patch.object(stop, 'terminated', return_value=False):
            self.assertNotEqual(stop.main(), 0)
        self.assertEqual([c.args[1] for c in self.kill.call_args_list if c.args[1]], [signal.SIGTERM])
        self.assertTrue(self.state.exists())

    def fake_start(self):
        from unittest.mock import Mock, MagicMock
        import secrets
        start = self.load('start')
        self.children = []
        def spawn(*args, **kwargs):
            child = Mock(pid=42000 + len(self.children), returncode=None)
            child.poll.return_value = None
            self.children.append(child)
            return child
        self.spawn.side_effect = spawn
        def run(cmd, **kwargs):
            if cmd[0] == '/usr/bin/dig':
                raise FileNotFoundError()  # also exercise the no-dig fallback
            if cmd[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(cmd, 0, f'p{cmd[cmd.index("-p") + 1]}\nn127.0.0.1:8799\n', '')
            if cmd[0] == '/bin/ps':
                if 'stat=' in cmd:
                    # A live process: nothing is a zombie unless a test says so.
                    return subprocess.CompletedProcess(cmd, 0, 'Ss\n', '')
                return subprocess.CompletedProcess(cmd, 0, f'{cmd[cmd.index("-p") + 1]} 501 Tue Dec 1 12:00:00 2026 /fixture/bin', '')
            if cmd[:2] == [sys.executable, '-c']:
                return subprocess.CompletedProcess(cmd, 0, secrets.token_urlsafe(32), '')
            raise AssertionError('unexpected external command')
        self.run_cmd.side_effect = run
        fake_socket = MagicMock()
        fake_socket.__enter__.return_value.connect_ex.return_value = 0
        socket.socket.side_effect = None
        socket.socket.return_value = fake_socket
        self.enter.enter_context(patch.object(start.ts, 'tail_origin', return_value='https://fixture.test.ts.net:8443'))
        self.enter.enter_context(patch.object(start.ts, 'ts_json', return_value={}))
        self.enter.enter_context(patch.object(start.ts, 'tail_verified', return_value=True))
        return start

    def test_restart_probe_matches_http_server_reuse_policy(self):
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        probe = socket.socket.return_value.__enter__.return_value
        probe.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind.assert_called_once_with(('127.0.0.1', 8799))

    def test_replacement_survives_old_publication_worker(self):
        start = self.fake_start()
        sys.argv = ['start.py']
        def replace(*a, **kw):
            start.write_private(self.state, '{"pid": 98765}')
            start.write_private(self.root/'token.txt', 'replacement')
            return True
        with patch.object(start, 'wait_for_dns', side_effect=replace):
            self.assertNotEqual(start.main(), 0)
        self.assertEqual(json.loads(self.state.read_text()), {'pid': 98765})
        self.assertEqual((self.root/'token.txt').read_text(), 'replacement')

    def test_heartbeat_refuses_a_replaced_listener(self):
        start = self.fake_start()
        with patch.object(start, 'owns_listener', return_value=False), patch('http.client.HTTPConnection') as conn:
            start.session_keepalive(8799, 'fixture', 42000)()
            conn.assert_not_called()

    def test_start_output_reports_the_tunnel_that_is_serving(self):
        # `hermes-remote start` prints the session on success and the human
        # reads that output. If the tunnel's own pid is missing from it, the
        # output says "no tunnel" while a tunnel is serving the link - which
        # is exactly the wrong thing to read when a session looks stuck.
        start = self.fake_start()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(sys, 'argv', ['start.py']))
        with patch.object(start, 'wait_for_dns', return_value=True):
            self.assertEqual(start.main(), 0)
        printed = json.loads(self.output.getvalue().strip().splitlines()[-1])
        self.assertEqual(printed['public_url'], 'https://fixture.test.ts.net:8443')
        self.assertEqual(printed['tunnel_pid'], self.children[-1].pid)
        self.assertEqual(printed['pid'], self.children[0].pid)

    def test_identity_taken_after_server_execs_and_owns_listener(self):
        start = self.fake_start(); ready = []
        with patch.object(start, 'owns_listener', side_effect=lambda *a: ready.append(True) or True), patch.object(start, 'identity', side_effect=lambda pid: 'python' if ready else 'shim'):
            self.assertEqual(start.main(), 0)
        self.assertEqual(json.loads(self.state.read_bytes())['identities']['pid'], 'python')

    def test_start_records_each_child_identity_for_later_stop(self):
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        state = json.loads(self.state.read_text())
        expected = {key: sys.modules['lifecycle'].identity(state[key]) for key in ('pid', 'caffeinate_pid')} if 'lifecycle' in sys.modules else {}
        self.assertTrue(state.get('identities'))
        self.assertEqual(state['identities'], expected)

    def test_start_preserves_existing_session_and_credentials(self):
        start = self.fake_start()
        self.state.write_text('{"fixture": true}')
        token = self.root / 'token.txt'
        token.write_text('fixture credential')
        self.assertNotEqual(start.main(), 0)
        self.spawn.assert_not_called()
        self.assertEqual(token.read_text(), 'fixture credential')
        self.assertEqual(self.state.read_text(), '{"fixture": true}')

    def test_lifecycle_mutations_refuse_concurrent_operation(self):
        import fcntl
        start = self.fake_start()
        stop = self.load('stop')
        cli = self.load('hermes-remote')
        with (self.root / '.lifecycle.lock').open('w') as lock:
            lock_path = Path(lock.name)
            lock_path.chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for operation in (start.main, stop.main, lambda: cli.cmd_rotate([])):
                with self.subTest(operation=operation):
                    self.output.seek(0)
                    self.output.truncate()
                    self.assertNotEqual(operation(), 0)
                    self.assertIn('busy', self.output.getvalue())
        self.spawn.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_start_failure_reaps_launched_child_before_discarding_artifacts(self):
        start = self.fake_start()
        spawn = self.spawn.side_effect
        def fail_second(*args, **kwargs):
            if self.children:
                raise OSError('fixture failure')
            return spawn(*args, **kwargs)
        self.spawn.side_effect = fail_second
        self.assertNotEqual(start.main(), 0)
        child, = self.children
        child.terminate.assert_called_once()
        child.wait.assert_called()
        for path in ('state.json', 'token.txt', 'takeover-url.txt'):
            self.assertFalse((self.root / path).exists())

    def test_start_exposes_delivery_metadata_not_a_master_link(self):
        start = self.fake_start()
        legacy = self.root / 'takeover-url.txt'
        legacy.write_text('fixture stale URL')
        self.assertEqual(start.main(), 0)
        state = json.loads(self.state.read_text())
        self.assertFalse(legacy.exists())
        self.assertNotIn('takeover_url', state)
        self.assertNotIn('local_url', state)
        self.assertEqual(state['port'], 8799)
        self.assertIsNone(state['public_url'])
        self.assertEqual(state['token'], (self.root / 'token.txt').read_text())
        self.assertNotIn(state['token'], self.output.getvalue())
        self.assertNotIn('?t=', self.output.getvalue())
        self.assertNotIn('takeover-url.txt', self.output.getvalue())

    def test_cli_never_outputs_a_legacy_master_link(self):
        cli = self.load('hermes-remote')
        marker = 'fixture-private-value'
        link = 'https://fixture.test.ts.net:8443/?other=1&t=' + marker
        st = {'token': marker, 'takeover_url': link, 'public_url': link, 'port': 8799, 'pid': 42}
        self.state.write_text(json.dumps(st))
        self.state.chmod(0o600)
        self.assertNotEqual(cli.cmd_url([]), 0)
        cli.cmd_status([])
        self.run_cmd.side_effect = None
        for out in (json.dumps(st), 'malformed ' + link):
            self.run_cmd.return_value = subprocess.CompletedProcess([], 0, out, link)
            cli.cmd_start([])
        self.assertNotIn(marker, self.output.getvalue())
        self.assertNotIn('takeover-url.txt', self.output.getvalue())

    def test_verified_rotation_retires_legacy_delivery_artifacts(self):
        import urllib.request
        from unittest.mock import MagicMock
        cli = self.load('hermes-remote')
        old = 'fixture-old'
        base = 'https://fixture.test.ts.net:8443'
        st = {'token': old, 'port': 8799, 'public_url': base, 'takeover_url': base + '/?t=' + old, 'local_url': 'old'}
        self.fake_start()
        st.update(pid=42000, identities={'pid': sys.modules['lifecycle'].identity(42000)})
        self.state.write_text(json.dumps(st))
        self.state.chmod(0o600)
        (self.root / 'takeover-url.txt').write_text(st['takeover_url'])
        def response(req, **kwargs):
            r = MagicMock()
            r.__enter__.return_value.status = 401 if req.full_url.endswith('=' + old) else 200
            return r
        with patch.object(urllib.request, 'urlopen', side_effect=response), patch('http.client.HTTPConnection') as direct:
            direct.return_value.getresponse.side_effect = [MagicMock(status=401), MagicMock(status=200)]
            self.assertEqual(cli.cmd_rotate([]), 0)
            self.assertEqual(direct.call_count, 2, 'rotation must bypass proxies and redirects')
            for call in direct.call_args_list:
                self.assertEqual(call.args[:2], ('127.0.0.1', 8799))
        new_state = json.loads(self.state.read_text())
        self.assertNotEqual(new_state['token'], old)
        self.assertEqual(new_state['token'], (self.root / 'token.txt').read_text())
        self.assertEqual(new_state['public_url'], base)
        self.assertFalse((self.root / 'takeover-url.txt').exists())
        self.assertNotIn('takeover_url', new_state)
        self.assertNotIn('local_url', new_state)
        self.assertNotIn('?t=', self.output.getvalue())

    def test_private_start_artifacts_replace_entries_without_following_links(self):
        start = self.fake_start()
        for name in ('token.txt', 'remote.log', 'tunnel.log'):
            other = self.root / (name + '.sentinel')
            other.write_text('unchanged')
            (self.root / name).symlink_to(other)
        self.assertEqual(start.main(), 0)
        for name in ('token.txt', 'remote.log', 'tunnel.log', 'state.json'):
            path = self.root / name
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for other in self.root.glob('*.sentinel'):
            self.assertEqual(other.read_text(), 'unchanged')

    def test_rotation_rejects_untrusted_state_before_touching_token_or_network(self):
        cli = self.load('hermes-remote')
        target = self.root / 'record'
        token_file = self.root / 'token.txt'
        token_file.write_text('unchanged')
        for unsafe in ('symlink', 'permissions', 'port', 'shape'):
            with self.subTest(unsafe=unsafe):
                self.state.unlink(missing_ok=True)
                record = target if unsafe == 'symlink' else self.state
                st = {'token': 'fixture-old', 'port': 'invalid' if unsafe == 'port' else 8799}
                record.write_text(json.dumps([] if unsafe == 'shape' else st))
                record.chmod(0o644 if unsafe == 'permissions' else 0o600)
                if unsafe == 'symlink':
                    self.state.symlink_to(target)
                with patch('time.time', side_effect=[0, 99]):
                    self.assertNotEqual(cli.cmd_rotate([]), 0)
                self.assertEqual(token_file.read_text(), 'unchanged')
        socket.socket.assert_not_called()

    def test_a_stopped_child_that_is_a_zombie_counts_as_gone(self):
        # The launcher stays alive while the provider publishes the name, so it
        # is still the parent of the panel it started. A child it never reaps
        # stays in the process table as a zombie, and ps still lists it. A stop
        # that trusted ps would conclude the shutdown was unconfirmed and
        # refuse to end a session that had in fact ended.
        zombie = self.zombie()
        self.addCleanup(lambda: os.waitpid(zombie, os.WNOHANG))
        # The real ps, not the suite's mock: this test is about what ps says.
        with patch.object(subprocess, 'run', self.real_run), \
                patch.object(subprocess, 'Popen', self.real_popen):
            # lifecycle holds its own reference to subprocess, so it has to be
            # imported while the real run is in place.
            sys.modules.pop('lifecycle', None)
            stop = self.load('stop')
            self.assertTrue(stop.terminated(zombie), 'the child must still be in the table')
            # The identity of a process that has already exited is not an
            # identity any more: it must not be mistaken for a live one.
            with self.assertRaises(ProcessLookupError):
                stop.identity(zombie)
            # matches() reports "gone", so the stop treats it as already ended.
            self.assertFalse(stop.matches(zombie, 'any-fingerprint'))

    def zombie(self):
        """A real exited-but-unreaped child, so ps still lists it."""
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        for _ in range(50):
            if os.waitpid(pid, os.WNOHANG) == (0, 0):
                break
            time.sleep(0.05)
        else:
            self.fail('the child did not exit')
        return pid

    def test_foreground_only_and_stop_available_during_start(self):
        start = self.fake_start()
        sys.argv = ['start.py']
        def check(base, timeout, **kw):
            lock = start.Lifecycle(self.root)
            self.assertTrue(lock.acquire(blocking=False))
            lock.release()
            self.assertTrue(callable(kw['keepalive']))
            return True
        with patch.object(start, 'wait_for_dns', side_effect=check):
            self.assertEqual(start.main(), 0)
        self.assertEqual(self.spawn.call_args.args[0], [start.ts.TAILSCALE, 'serve', '--https=8443', 'http://127.0.0.1:8799'])

    def test_port_collision_or_funnel_never_overwrites_or_falls_back(self):
        for config in [{'TCP': {'8443': {'HTTPS': True}}}, {'AllowFunnel': {'fixture.test.ts.net:8443': True}}]:
            start = self.fake_start()
            sys.argv = ['start.py']
            start.ts.ts_json.return_value = config
            self.assertEqual(start.main(), 55)
            self.assertEqual(len(self.children), 2)
            self.assertFalse(self.state.exists())

    def test_offline_no_public_fallback(self):
        start = self.fake_start()
        sys.argv = ['start.py']
        start.ts.tail_origin.side_effect = ValueError()
        self.assertEqual(start.main(), 57)
        self.assertEqual(len(self.children), 2)
        self.assertFalse(self.state.exists())

    def test_unprovisioned_public_session_is_reaped_not_reported_as_success(self):
        start = self.fake_start()
        tick = [1000.0]
        def sleep(seconds):
            tick[0] += seconds
        with patch.object(sys, 'argv', ['start.py', '--tunnel-timeout', '40']), patch('time.time', side_effect=lambda: tick[0]), patch('time.monotonic', side_effect=lambda: tick[0]), patch('time.sleep', side_effect=sleep):
            self.assertNotEqual(start.main(), 0)
        attempts = self.children[2:]
        self.assertGreaterEqual(len(attempts), 1)
        for attempt in attempts:
            attempt.terminate.assert_called()
            attempt.wait.assert_called()
        for child in self.children[:2]:
            child.terminate.assert_called_once()
        self.assertFalse(self.state.exists())
        self.assertLessEqual(tick[0], 1040.0)

    def test_verified_stop_clears_sidecars_before_server_handler_and_retires_credentials(self):
        self.assertEqual(self.fake_start().main(), 0)
        st = json.loads(self.state.read_text())
        old_link = self.root / 'takeover-url.txt'
        old_link.write_text('fixture legacy link')
        stop = self.load('stop')
        current = {st[k]: st['identities'][k] for k in st['identities']}
        observed = []
        def inspect(pid):
            if pid not in current:
                raise ProcessLookupError()
            return current[pid]
        def signal_child(pid, sig):
            if sig == signal.SIGTERM:
                if pid == st['pid']:
                    observed.append(json.loads(self.state.read_text()).get('caffeinate_pid'))
                del current[pid]
        self.kill.side_effect = signal_child
        with patch.object(stop, 'identity', side_effect=inspect):
            self.assertEqual(stop.main(), 0)
        self.assertEqual(observed, [None])
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root / 'token.txt').exists())
        self.assertFalse(old_link.exists())


    def test_repair_keeps_the_verified_server_and_replaces_only_dead_connector(self):
        import hashlib
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        state = json.loads(self.state.read_text())
        state['public_url'] = 'https://old.test.ts.net:8443'
        state['tunnel_pid'] = 333
        state['identities']['tunnel_pid'] = 'a' * 64
        self.state.write_text(json.dumps(state))
        self.kill.side_effect = lambda pid, sig: None
        digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        original = start.identity
        def missing(pid):
            if pid == 333:
                raise ProcessLookupError()
            return original(pid)
        def replacement(args, spawn, record, alive, keepalive=None, lock=None):
            self.assertTrue(alive())
            child = spawn([start.ts.TAILSCALE]); record(child)
            return 0, child, 'https://new.test.ts.net:8443'
        with patch.object(sys, 'argv', ['start.py', '--repair', digest]), patch.object(start, 'identity', side_effect=missing), patch.object(start, 'provision', side_effect=replacement):
            self.assertEqual(start.main(), 0)
            self.assertNotEqual(start.main(), 0, 'a stale recovery cannot touch a newer session')
        current = json.loads(self.state.read_text())
        for key in ('pid', 'started', 'token', 'caffeinate_pid'):
            self.assertEqual(current[key], state[key])
        self.assertEqual(current['tunnel_pid'], self.children[-1].pid)
        self.assertEqual(current['public_url'], 'https://new.test.ts.net:8443')
        self.assertEqual(len(self.children), 3)
        self.assertFalse(any(c.args[1] != 0 for c in self.kill.call_args_list))

    def test_repair_retires_verified_orphans_only_when_server_definitely_gone(self):
        import hashlib
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        state = json.loads(self.state.read_text())
        state.update(public_url='https://old.test.ts.net:8443', tunnel_pid=333)
        state['identities']['tunnel_pid'] = start.identity(333)
        self.state.write_text(json.dumps(state))
        digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        original = start.identity
        def missing(pid):
            if pid == state['pid']:
                raise ProcessLookupError()
            return original(pid)
        stop = self.load('stop')
        def cleanup():
            self.state.unlink()
            return 0
        with patch.object(sys, 'argv', ['start.py', '--repair', digest]), patch.object(start, 'identity', side_effect=missing), patch.dict(sys.modules, {'stop': stop}), patch.object(stop, 'stop', side_effect=cleanup) as retire, patch.object(start, 'launch', return_value=51) as launch:
            self.assertEqual(start.main(), 51)
            retire.assert_called_once()
            launch.assert_called_once()
        self.assertFalse(self.state.exists())

    def test_status_does_not_call_a_dead_connector_healthy(self):
        cli = self.load('hermes-remote')
        state = {'pid': 24, 'tunnel_pid': 25, 'port': 8799, 'started': 1,
                 'identities': {'pid': 'a', 'tunnel_pid': 'b'},
                 'public_url': 'https://fixture.test.ts.net:8443'}
        with patch.object(cli,'read_state',return_value=state), patch.object(cli,'owns_listener',return_value=True), patch.object(cli,'identity',side_effect=['a',ProcessLookupError()]):
            self.assertNotEqual(cli.cmd_status([]), 0)
            self.assertEqual(json.loads(self.output.getvalue())['health'], 'unverified')

    def test_repair_never_promotes_local_or_signals_recycled_pid(self):
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        st = json.loads(self.state.read_text())
        for mode in ('local', 'reused', 'token'):
            if mode != 'local':
                st.update(public_url='https://old.test.ts.net:8443', tunnel_pid=333)
                st['identities']['tunnel_pid'] = 'a' * 64
            if mode == 'token':
                st['identities']['tunnel_pid'] = start.identity(333)
                st['token'] = 'a' * 43
            self.state.write_text(json.dumps(st))
            with patch.object(sys, 'argv', ['start.py','--repair',start.generation(st)]):
                self.assertNotEqual(start.main(), 0)
            self.assertFalse(any(c.args[1] != 0 for c in self.kill.call_args_list))
            self.assertEqual(json.loads(self.state.read_text()), st)
        self.assertEqual(len(self.children), 2)

    def test_failed_repair_drops_old_url_and_allows_recovery_without_restarting(self):
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        st = json.loads(self.state.read_text())
        st.update(public_url='https://old.test.ts.net:8443', tunnel_pid=333)
        st['identities']['tunnel_pid'] = start.identity(333)
        self.state.write_text(json.dumps(st))
        identity = start.identity
        exited = set()
        def fingerprint(pid):
            if pid in exited:
                raise ProcessLookupError()
            return identity(pid)
        def signal_pid(pid, sig):
            if sig:
                self.assertEqual(pid, 333)
                exited.add(pid)
        self.kill.side_effect = signal_pid
        with patch.object(start,'identity',side_effect=fingerprint), patch.object(start,'provision',return_value=(51,None,None)) as provision:
            for _ in range(2):
                with patch.object(sys,'argv',['start.py','--repair',start.generation(st)]):
                    self.assertEqual(start.main(), 51)
                st = json.loads(self.state.read_text())
                self.assertTrue(st['repair_pending'])
                self.assertIsNone(st['public_url'])
                self.assertIsNone(st['tunnel_pid'])
                self.assertEqual(st['pid'],self.children[0].pid)
            self.assertEqual(provision.call_count,2)
        self.assertEqual(len(self.children), 2)

    def test_provision_rejects_a_connector_lost_before_final_publish(self):
        start = self.fake_start()
        def disconnected(args, spawn, record, alive, keepalive=None, lock=None):
            child = spawn([start.ts.TAILSCALE]); record(child)
            child.poll.return_value = 1
            return 0, child, 'https://fixture.test.ts.net:8443'
        with patch.object(sys,'argv',['start.py']), patch.object(start,'provision',side_effect=disconnected):
            self.assertNotEqual(start.main(), 0)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root/'token.txt').exists())

    def test_start_rejects_a_listener_not_owned_by_its_server(self):
        start = self.fake_start()
        run = self.run_cmd.side_effect
        def inspect(cmd, **kwargs):
            if cmd[0] == '/usr/sbin/lsof':
                return subprocess.CompletedProcess(cmd, 1, '', '')
            return run(cmd, **kwargs)
        self.run_cmd.side_effect = inspect
        tick = [100.0]
        with patch('time.monotonic', side_effect=lambda: tick[0]), patch('time.sleep', side_effect=lambda s: tick.__setitem__(0, tick[0] + s)):
            self.assertNotEqual(start.main(), 0)
        self.assertEqual(len(self.children), 1)
        self.children[0].terminate.assert_called_once()
        self.assertFalse(self.state.exists())


    def test_rotation_never_probes_or_changes_token_for_unverified_origin(self):
        start = self.fake_start()
        self.assertEqual(start.main(), 0)
        cli = self.load('hermes-remote')
        old = (self.root / 'token.txt').read_text()
        run = self.run_cmd.side_effect
        self.run_cmd.side_effect = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, '', '') if cmd[0].endswith('/lsof') else run(cmd, **kw)
        with patch('time.time', side_effect=[0, 99]), patch('urllib.request.urlopen') as http:
            self.assertNotEqual(cli.cmd_rotate([]), 0)
        http.assert_not_called()
        self.assertEqual((self.root / 'token.txt').read_text(), old)


    def test_existing_listener_without_state_preserves_rotation_file(self):
        start = self.fake_start()
        token_file = self.root / 'token.txt'
        token_file.write_text('unchanged')
        sock = socket.socket.return_value.__enter__.return_value
        sock.bind.side_effect = OSError('fixture port occupied')
        self.assertNotEqual(start.main(), 0)
        self.spawn.assert_not_called()
        self.assertEqual(token_file.read_text(), 'unchanged')


    def test_origin_exit_during_start_reaps_sidecars_and_never_publishes(self):
        start = self.fake_start()
        spawn = self.spawn.side_effect
        def lose_origin(*args, **kwargs):
            child = spawn(*args, **kwargs)
            if len(self.children) == 2:
                self.children[0].poll.return_value = 1
            return child
        self.spawn.side_effect = lose_origin
        self.assertNotEqual(start.main(), 0)
        self.children[1].terminate.assert_called_once()
        self.assertFalse(self.state.exists())


    def test_start_replaces_expired_session_only_after_every_recorded_pid_is_absent(self):
        start = self.fake_start()
        record = {'pid': 444, 'caffeinate_pid': 445, 'tunnel_pid': 446,
                  'started': 123, 'port': 8799, 'token': 'old-fixture'}
        for identities in (None, {k: 'a' * 64 for k in ('pid', 'caffeinate_pid', 'tunnel_pid')}):
            if identities:
                record['identities'] = identities
            for situation in ('alive', 'permission', 'all gone'):
                with self.subTest(situation=situation, legacy=identities is None):
                    self.state.write_text(json.dumps(record))
                    self.state.chmod(0o600)
                    self.kill.reset_mock()
                    def probe(pid, sig):
                        self.assertEqual(sig, 0)
                        if pid == 446 and situation == 'alive':
                            return
                        if pid == 446 and situation == 'permission':
                            raise PermissionError()
                        raise ProcessLookupError()
                    self.kill.side_effect = probe
                    if situation == 'all gone':
                        self.assertEqual(start.main(), 0)
                        self.assertEqual({c.args[0] for c in self.kill.call_args_list}, {444, 445, 446})
                        self.assertNotEqual(json.loads(self.state.read_text())['token'], 'old-fixture')
                    else:
                        self.assertNotEqual(start.main(), 0)
                        self.assertEqual(json.loads(self.state.read_text()), record)


    def test_public_probe_identifies_failure_stage_without_redirecting(self):
        import ssl
        start = self.load('start')
        (self.root/'open.html').write_bytes(b'fixture')
        for error, code in [(ssl.SSLCertVerificationError(),54), (socket.timeout(),56),
                            (socket.gaierror(),51), (None,55)]:
            tick = [0.0]
            with patch('http.client.HTTPSConnection') as tls, patch('time.monotonic', side_effect=lambda:tick[0]), patch('time.sleep', side_effect=lambda t:tick.__setitem__(0,tick[0]+t)):
                tls.return_value.request.side_effect = error
                tls.return_value.getresponse.return_value.status = 302
                failure = []
                self.assertFalse(start.wait_for_dns('https://fixture.test.ts.net:8443', 3, failure=failure))
                self.assertEqual(failure, [code])
                self.assertLessEqual(tick[0], 3)

    def test_readiness_requires_real_public_landing_not_just_dns(self):
        start = self.load('start')
        (self.root / 'open.html').write_bytes(b'fixture landing')
        for status, body, ready in [(301,b'',False),(502,b'error',False),(200,b'other page',False),(200,b'fixture landing',True)]:
            tick = [100.0]
            with patch('http.client.HTTPSConnection') as tls, patch('time.monotonic', side_effect=lambda: tick[0]), patch('time.sleep', side_effect=lambda s: tick.__setitem__(0,tick[0]+s)):
                response = tls.return_value.getresponse.return_value
                response.status = status; response.read.return_value = body
                self.assertEqual(start.wait_for_dns('https://fixture.test.ts.net:8443',timeout=3), ready)
                tls.return_value.request.assert_called_with('GET', '/open')
                self.assertEqual(tls.call_args.args[0], 'fixture.test.ts.net:8443')
            self.run_cmd.assert_not_called()

    def test_invalid_port_or_disabled_expiry_fails_before_start(self):
        start = self.fake_start()
        for flag, value in (('--port', '0'), ('--port', '65536'), ('--idle-timeout', '0'),
                            ('--max-lifetime', '-1'), ('--tunnel-timeout', '-1')):
            with self.subTest(flag=flag, value=value), patch.object(sys, 'argv', ['start.py', '--no-tunnel', flag, value]):
                with patch('time.monotonic', side_effect=range(0, 300, 25)):
                    self.assertNotEqual(start.main(), 0)
                self.spawn.assert_not_called()
                socket.socket.assert_not_called()


if __name__ == '__main__':
    unittest.main()