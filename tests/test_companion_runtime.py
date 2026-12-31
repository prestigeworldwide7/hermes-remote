"""Exercise the lifecycle with fixture processes, never the live desktop or runtime directory."""
import importlib.util
import os
import plistlib
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class Runtime(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT/'companion_runtime.py').is_file(), 'companion lifecycle adapter is missing')
        spec = importlib.util.spec_from_file_location('runtime', ROOT/'companion_runtime.py')
        runtime = importlib.util.module_from_spec(spec); spec.loader.exec_module(runtime)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); app = self.root/'Hermes Remote.app'; (app/'Contents/MacOS').mkdir(parents=True)
        (app/'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'com.hermes.remote.companion','CFBundleExecutable':'testbin'}))
        exe = app/'Contents/MacOS/testbin'; exe.write_text('#!/bin/sh\nexec /bin/sleep 60\n'); exe.chmod(0o700)
        self.capability = secrets.token_bytes(32)
        self.app = app; self.cls = runtime.CompanionRuntime
        (self.root/'agent_worker.py').write_text('import time; time.sleep(60)')

    def test_owned_worker_stops_without_terminating_unrelated_processes(self):
        unit = self.cls(self.root, bundle=self.app, opener='/usr/bin/true', socket_path=self.root/'fixture.sock')
        self.addCleanup(unit.close)
        self.assertTrue(unit.start(self.capability))
        child = unit.worker; self.assertIsNone(child.poll())
        ui = unit.ui; self.assertTrue(unit.owns_companion(ui.pid)); self.assertFalse(unit.owns_companion(os.getpid()))
        self.assertTrue(unit.start(self.capability)); self.assertIs(unit.worker,child)
        unit.close(); self.assertIsNotNone(child.poll()); self.assertIsNotNone(ui.poll()); unit.close()

    def test_missing_capability_or_wrong_bundle_does_not_start_children(self):
        unit = self.cls(self.root, bundle=self.app, opener='/usr/bin/false'); self.addCleanup(unit.close)
        self.assertFalse(unit.start(None)); self.assertIsNone(unit.worker); self.assertIsNone(unit.ui)
        (self.app/'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'wrong'}))
        unit = self.cls(self.root, bundle=self.app, opener='/usr/bin/true', socket_path=self.root/'fixture.sock')
        self.assertFalse(unit.start(self.capability)); self.assertIsNone(unit.worker)

    def test_doctor_is_read_only_and_reports_legacy_and_protocol_errors(self):
        import json, socket, threading
        import companion_runtime as mod
        root = self.root/'private'; root.mkdir(mode=0o700)
        path = root/'control.sock'
        def report():
            with patch.object(mod,'BUNDLE',self.app):
                return mod.doctor(path)
        self.assertEqual(report()['supervisor'],'not connected')
        for reply, expected in [({'ok':True,'state':{'phase':'USER_DRIVING','epoch':8,'task':'private fixture'}},'USER_DRIVING'), ({'ok':True,'state':{}},'not connected')]:
            srv=socket.socket(socket.AF_UNIX);srv.bind(str(path));path.chmod(0o600);srv.listen(1); requests=[]
            def serve():
                conn,_=srv.accept()
                with conn:
                    requests.append(json.loads(conn.makefile('rb').readline()))
                    conn.sendall(json.dumps(reply).encode()+b'\n')
            th=threading.Thread(target=serve);th.start()
            try:
                info=report();self.assertEqual(info['supervisor'],expected)
                self.assertNotIn('private fixture',str(info));self.assertEqual(requests,[{'op':'status'}])
            finally:
                srv.close();th.join(2);path.unlink()

    def test_local_model_never_starts_before_an_explicit_driving_task(self):
        import companion_runtime as mod
        engine=mod.TaskEngine()
        for phase in ('PAUSED','USER_DRIVING','WAITING_FOR_USER','DONE','AGENT_DRIVING'):
            self.assertEqual(engine.next(phase, phase!='AGENT_DRIVING', 0), 'idle')
        self.assertEqual(engine.next('AGENT_DRIVING',True,1),'start')
        self.assertEqual(engine.next('WAITING_FOR_USER',True,2),'hold')
        self.assertEqual(engine.next('USER_DRIVING',True,32),'stop')
        self.assertEqual(engine.next('USER_DRIVING',True,33),'idle')
        self.assertEqual(engine.next('AGENT_DRIVING',True,34),'start')
        self.assertEqual(engine.next('DONE',False,35),'stop')

    def test_wait_preserves_in_memory_ticket_past_idle_limit(self):
        import companion_runtime as mod
        engine = mod.TaskEngine()
        self.assertEqual(engine.next('AGENT_DRIVING', True, 1), 'start')
        self.assertEqual(engine.next('WAITING_FOR_USER', True, 91, pending=True), 'hold')
        self.assertEqual(engine.next('AGENT_DRIVING', True, 92, pending=True), 'hold')
        self.assertEqual(engine.next('PAUSED', True, 124), 'stop')

    def test_bundle_identity_matches_supervisor_regular_peer_constraints(self):
        import companion_runtime as mod
        exe = self.app/'Contents/MacOS/testbin'
        exe.chmod(0o777)
        self.assertFalse(mod.valid_bundle(self.app))
        exe.unlink(); exe.symlink_to('/usr/bin/true')
        self.assertFalse(mod.valid_bundle(self.app))

    def test_worker_does_not_inherit_gateway_credentials(self):
        unit = self.cls(self.root, bundle=self.app, opener='/usr/bin/true', socket_path=self.root/'fixture.sock'); self.addCleanup(unit.close)
        with patch.dict(os.environ, {'SYNTHETIC_GATEWAY_SECRET':'fixture','OPENAI_API_KEY':'fixture','REMOTE_AGENT_BASE_URL':'https://fixture.invalid'}):
            env = unit.worker_environment()
            for name in ['SYNTHETIC_GATEWAY_SECRET','OPENAI_API_KEY','REMOTE_AGENT_BASE_URL']:
                self.assertNotIn(name,env)
            self.assertIn('HOME',env)

    def test_child_receives_capability_only_via_consumed_pipe(self):
        import hashlib
        import companion_runtime as mod
        probe = '''import hashlib, os, sys
from agent_worker import read_capability
fd = int(sys.argv[-1]); secret = read_capability(fd)
assert secret.hex() not in repr((sys.argv, dict(os.environ)))
try: os.fstat(fd)
except OSError: pass
else: sys.exit(1)
sys.stdout.write(hashlib.sha256(secret).hexdigest())'''
        child=mod.spawn_authorized([sys.executable,'-B','-E','-S','-c',probe],self.capability,
                                  cwd=ROOT,env={'HOME':str(self.root)},stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        out,err=child.communicate(timeout=3)
        self.assertEqual(child.returncode,0); self.assertEqual(err,b'')
        self.assertEqual(out,hashlib.sha256(self.capability).hexdigest().encode())


if __name__ == '__main__': unittest.main()
