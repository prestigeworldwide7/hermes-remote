"""Synthetic local wire/process tests. No GUI, model weights, credentials or live socket."""
import json
import base64
import os
import plistlib
import secrets
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import agent_worker as worker
import companion_runtime as runtime
from supervisor import LocalAuthority, Supervisor

ROOT = Path(__file__).resolve().parents[1]
# Generated 16x9 test tile, not desktop data.
TILE = 'iVBORw0KGgoAAAANSUhEUgAAABAAAAAJCAAAAAAeQfPuAAAAFklEQVR4nGNQQAMMxAhsAQOSBEi1BQCdXRxppC53DAAAAABJRU5ErkJggg=='
RUNNER = '''import argparse, json, os, subprocess, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
p = argparse.ArgumentParser(); p.add_argument('serve', choices=['serve']); p.add_argument('--port', required=True, type=int); a = p.parse_args()
root = Path(__file__).resolve().parents[1]
with (root/'launches').open('a') as f: print(os.getpid(), file=f)
if (root/'fail-once').exists():
    (root/'fail-once').unlink(); raise SystemExit(3)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *unused): pass
    def answer(self, obj):
        data=json.dumps(obj).encode(); self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        assert self.path == '/health'; self.answer({})
    def do_POST(self):
        assert self.path == '/v1/chat/completions'
        body=json.loads(self.rfile.read(int(self.headers['Content-Length']))); assert body['model']=='desktop-vision'
        if (root/'crash-on-post').exists():
            sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'])
            (root/'sleeper').write_text(str(sleeper.pid))
            (root/'crash-on-post').unlink(); os._exit(4)
        fn={'name':'finish', 'arguments':json.dumps({'summary':'Fixture complete','step':'Finished'})}
        if (root/'propose').exists():
            fn={'name':'propose_action','arguments':json.dumps({'summary':'Fixture', 'step':'Select','action':{'kind':'click','x':0.2,'y':0.5}})}
        self.answer({'choices':[{'finish_reason':'tool_calls','message':{'tool_calls':[{'type':'function','function':fn}]}}]})
HTTPServer(('127.0.0.1', a.port), Handler).serve_forever()
'''


class FixtureAuthority:
    def __init__(self, root):
        self.root = root
        self.state = dict(phase='AGENT_DRIVING', task='fixture', epoch=8, pending=None)
        self.events = []
        self.lock = threading.RLock()

    def new_task(self):
        with self.lock:
            self.state.update(phase='AGENT_DRIVING', epoch=self.state['epoch']+1, task='fixture again')

    def request(self, role, q):
        with self.lock:
            op=q['op']; ok=role=='agent' and (op=='status' or q.get('epoch')==self.state['epoch']); extra={}
            if ok and op=='frame': extra=dict(image=TILE, mime='image/png', frame_id='f')
            elif ok and op=='propose':
                if self.state['pending'] is None:
                    self.state.update(phase='WAITING_FOR_USER',epoch=self.state['epoch']+1,
                                      pending=dict(id='fixture-ticket',approved=False))
            elif ok and op=='execute':
                ok = q['id']=='fixture-ticket' and self.state['pending']['approved'] is True
                if ok:
                    self.state['pending']=None
                    (self.root/'propose').unlink()
            elif ok and op in ('handoff','finish'):
                self.state.update(phase='DONE' if op=='finish' else 'WAITING_FOR_USER', epoch=self.state['epoch']+1)
            elif op not in ('status','plan'): ok=False
            if ok: self.events.append(op)
            return dict(ok=ok, state=dict(self.state), **extra)


class GuardIntegration(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.root=Path(tmp.name)
        self.path=self.root/'p'/'s'; self.authority=FixtureAuthority(self.root)
        runner=self.root/'local_vision'/'runner.py'; runner.parent.mkdir(); runner.write_text(RUNNER)
        self.script=self.root/'agent_worker.py'; self.script.symlink_to(ROOT/'agent_worker.py')
        self.stack=ExitStack(); self.addCleanup(self.stack.close)

    def listen(self):
        cap = secrets.token_bytes(32)
        self.stack.enter_context(LocalAuthority(self.authority,self.path,agent_capability=cap))
        return cap

    def start(self, virtual_clock=False):
        # -S also exercises startup with no third-party site packages in the guard.
        if not virtual_clock:
            # Exercise the server's production startup wiring, but with a sleeping UI stub
            # and a synthetic loopback model. No launch services, desktop or default socket.
            bundle=self.root/'Stub.app'; exe=bundle/'Contents/MacOS/stub'; exe.parent.mkdir(parents=True)
            exe.write_text('#!/bin/sh\nexec /bin/sleep 60\n'); exe.chmod(0o700)
            (bundle/'Contents/Info.plist').write_bytes(plistlib.dumps({
                'CFBundleIdentifier':runtime.BID,'CFBundleExecutable':'stub'}))
            with patch.dict(os.environ, {'HOME':str(self.root)}):
                unit=runtime.start_managed_supervision(self.stack,self.root,self.path,lambda:self.authority,bundle=bundle)
            self.guard=unit.worker; self.assertIsNotNone(self.guard); return
        if virtual_clock:
            # Only this fixture process has a virtual monotonic clock. A marker
            # confirms the guard itself polled after advancing the review time.
            command = ['-c', '''import sys,time,types
from pathlib import Path
sys.path.insert(0,sys.argv.pop(1)); import companion_runtime as r
def now():
    if Path('advance').exists():
        Path('advanced').touch(); return time.monotonic()+91
    return time.monotonic()
r.time=types.SimpleNamespace(monotonic=now,sleep=time.sleep)
raise SystemExit(r.guard_main(sys.argv[1:]))''', str(ROOT)]
        self.guard=runtime.spawn_authorized([sys.executable,'-B','-S',*command,'--guard',str(os.getpid()),str(self.script),str(self.path)],self.listen(),
                              cwd=self.root,env={'HOME':str(self.root),'PATH':'/usr/bin:/bin:/usr/sbin:/sbin'},
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(runtime.reap,self.guard)

    def until(self, predicate):
        end=time.monotonic()+8
        while not predicate():
            self.assertIsNone(self.guard.poll(), 'guard exited; later tasks cannot start')
            self.assertLess(time.monotonic(),end, self.authority.events[-12:])
            time.sleep(.02)

    def test_two_tasks_even_if_guard_misses_done_transition(self):
        self.start()
        self.until(lambda: 'finish' in self.authority.events)
        self.authority.new_task()
        self.until(lambda: self.authority.events.count('finish')==2)
        self.assertEqual(self.authority.events.count('frame'),2)

    def test_production_supervisor_guard_and_worker_finish_synthetic_task(self):
        # Use the real state machine, not the scripted authority used for crash/timing tests.
        class Owner:
            mode='agent'
            def get(self): return {'mode':self.mode}
            def set(self, **fields): self.mode=fields['mode']
        capture=Mock(return_value=(base64.b64decode(TILE),'image/png')); send=Mock()
        self.authority=sup=Supervisor(Owner(),threading.RLock(),capture=capture,send=send,audit=Mock(),clock=lambda:0.)
        for msg in ({'op':'set_task','task':'Synthetic test tile'}, {'op':'monitor','healthy':True}, {'op':'hand_back'}):
            self.assertTrue(sup.request('companion',msg)['ok'])
        self.start()
        public=worker.Control(self.path,server_pid=os.getpid())
        deadline=time.monotonic()+8
        while True:
            state=public.status(); self.assertEqual(set(state),{'phase','epoch'})
            if state['phase']=='DONE': break
            self.assertIsNone(self.guard.poll()); self.assertLess(time.monotonic(),deadline)
            time.sleep(.02)
        capture.assert_called_once(); send.assert_not_called()

    def test_approval_after_91_seconds_keeps_review_and_dispatches_once(self):
        (self.root/'propose').touch(); self.start(virtual_clock=True)
        self.until(lambda: self.authority.state['phase']=='WAITING_FOR_USER')
        (self.root/'advance').touch(); self.until(lambda:(self.root/'advanced').exists())
        with self.authority.lock:
            s=self.authority.state; s.update(phase='AGENT_DRIVING',epoch=s['epoch']+1)
            s['pending']['approved']=True
        self.until(lambda:'finish' in self.authority.events)
        self.assertEqual(self.authority.events.count('execute'),1)
        self.assertEqual(len((self.root/'launches').read_text().splitlines()),1)

    def test_model_failures_hand_off_and_leave_guard_available(self):
        for name in ('fail-once','crash-on-post'):
            with self.subTest(name=name):
                (self.root/name).touch()
                count=self.authority.events.count('handoff')
                if name=='fail-once': self.start()
                else: self.authority.new_task()
                self.until(lambda: self.authority.events.count('handoff')>count)
        self.authority.new_task(); self.until(lambda:'finish' in self.authority.events)
        self.assertNotIn('execute', self.authority.events)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root/'sleeper').read_text()), 0)

    def test_different_uid_or_same_uid_wrong_server_pid_sends_nothing(self):
        cap=self.listen()
        with patch.object(worker,'peer_uid', return_value=os.getuid()+1):
            self.assertEqual(runtime._status(self.path),{})
        self.assertEqual(self.authority.events,[])
        c=worker.Control(self.path, server_pid=os.getpid()+1, capability=cap)
        with self.assertRaises(worker.Unsafe): c.status()
        self.assertEqual(self.authority.events,[])
        self.assertEqual(worker.Control(self.path,server_pid=os.getpid(),capability=cap).status()['epoch'],8)

    def test_missing_guard_or_worker_capability_starts_nothing(self):
        self.listen()
        for command in ([ROOT/'companion_runtime.py','--guard',str(os.getpid()),self.script,self.path],
                        [self.script,'--socket',self.path,'--supervisor-pid',str(os.getpid())]):
            proc=subprocess.run([sys.executable,'-B',*command],cwd=self.root,env={'HOME':str(self.root)},
                                stdin=subprocess.DEVNULL,capture_output=True,timeout=3)
            self.assertNotEqual(proc.returncode,0)
        self.assertEqual(self.authority.events,[])
        self.assertFalse((self.root/'launches').exists())


class DispatchRecovery(unittest.TestCase):
    def test_wrong_model_owner_receives_no_request_body(self):
        import test_agent_worker as wire
        fixture = wire.Protocol(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        unrelated = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(10)'], env={})
        self.addCleanup(runtime.reap, unrelated)
        self.assertNotEqual(fixture.run_worker(['--model-pid', str(unrelated.pid)]),0)
        self.assertFalse(fixture.posts)
        self.assertEqual([q['op'] for q in fixture.ops if q['op']!='status'], ['frame','handoff'])

    def test_default_worker_and_endpoint_contract_need_no_pillow(self):
        # No site-packages, image libraries, GUI, model, or live coordinator.
        probe = '''import importlib.util
import agent_worker as w
from local_vision.endpoint import prepare
assert importlib.util.find_spec('PIL') is None
frame = dict(image=%r, mime='image/png')
assert w.masked_thumbnail(frame, (.25,.5))['redaction'].startswith('all screen pixels')
parts = [dict(type='text',text='fixture'), dict(type='image_url',image_url={'url':'data:image/png;base64,'+frame['image']})]
funcs, request = prepare(dict(model='desktop-vision',tool_choice='required',tools=w.TOOLS,messages=[dict(role='user',content=parts)]))
assert len(funcs)==3 and request['model']=='desktop-vision'
''' % TILE
        subprocess.run([sys.executable,'-B','-S','-c',probe], cwd=ROOT,
                       env={'PATH':'/usr/bin:/bin'}, check=True, timeout=5)

    def test_dropped_execute_ack_blocks_new_worker_after_handback(self):
        import test_agent_worker as wire
        fixture = wire.Protocol(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        proposal = ('propose_action', dict(step='Select', summary='Select', action=dict(kind='click', x=0, y=0)))
        fixture.calls = [proposal] * 2
        fixture.drop_execute_reply = True
        self.assertNotEqual(fixture.run_worker(), 0)
        self.assertEqual(sum(q['op']=='execute' for q in fixture.ops), 1)
        # Same task, fresh human handback and a completely new worker object. An
        # empty pending slot does NOT establish whether the previous action ran.
        fixture.snapshot.update(epoch=19, phase='AGENT_DRIVING', pending=None)
        fixture.calls = [proposal, proposal, ('finish', dict(step='Done', summary='Done'))]
        fixture.drop_execute_reply = False
        fixture.run_worker(['--epoch','19'])
        self.assertEqual(sum(q['op']=='execute' for q in fixture.ops), 1)
        self.assertEqual(len(fixture.posts), 2)
        self.assertEqual(fixture.snapshot['phase'],'WAITING_FOR_USER')

    def test_orphaned_approved_ticket_hands_off_without_frame(self):
        import test_agent_worker as wire
        fixture = wire.Protocol(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        fixture.snapshot.update(pending=dict(id='old',approved=True))
        # Bound the test if a worker wrongly idles forever in DRIVING.
        def stop(op):
            if len(fixture.ops)>6: fixture.snapshot.update(phase='DONE',epoch=13)
        fixture.after_op = stop
        fixture.run_worker()
        self.assertIn('handoff',[q['op'] for q in fixture.ops]); self.assertFalse(fixture.posts)


if __name__ == '__main__': unittest.main()
