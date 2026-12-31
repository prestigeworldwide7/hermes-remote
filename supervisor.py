"""Local session authority. No capture or input is performed at import time."""
from __future__ import annotations

import base64
import copy
import hashlib
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import struct
import sys
import threading
import secrets
import time


class Refusal(Exception):
    """A fixed, public-safe reason; never wrap arbitrary exception strings."""


UI = frozenset('take_control hand_back pause stop physical_input monitor approve deny set_task'.split())
AGENT = frozenset('frame plan propose execute handoff finish'.split())
FIELDS = {'monitor': {'healthy'}, 'set_task': {'task'}, 'approve': {'id'}, 'deny': {'id'},
          'plan': {'frame_id','summary','step'}, 'propose': {'frame_id','action','label'},
          'execute': {'id'}, 'handoff': {'reason','user_instruction','resume_plan'}}
AGENT_PHASE = 'AGENT_DRIVING'
USER = 'USER_DRIVING'
WAIT = 'WAITING_FOR_USER'
PAUSED = 'PAUSED'
DONE = 'DONE'


class Supervisor:
    HEARTBEAT = 4.0
    FRAME_TTL = 45.0
    APPROVAL_TTL = 120.0

    def __init__(self, control, lock, *, capture, send, audit, clock=time.monotonic, ended=lambda: False,
                 phone=lambda: False):
        self.control, self.lock = control, lock
        # Whether a phone is attached right now (it has asked for the screen recently).
        self.phone = phone
        self.capture, self.audit = capture, audit
        # The desktop adapter registers only the actions it can actually deliver.
        # A single callable is the generic in-memory transport used by protocol fixtures.
        self._senders = ({kind: send for kind in ('click', 'key', 'type')}
                         if callable(send) else dict(send))
        self.clock, self.ended = clock, ended
        self.until = 0.0
        self.epoch = secrets.randbits(46)
        self.phase = USER if control.get()['mode'] != 'agent' else PAUSED
        self.task = self.summary = self.step = ''
        self.handoff = self.pending = self.pointer = None
        self.frame_id = self.digest = self.plan = None
        self.seq = 0
        self._phase(self.phase)

    def _clear(self):
        self.frame_id = self.digest = self.plan = self.pending = self.pointer = None
        self.binding = self.capture_ticket = None
        self.ready = False
        self.frame_until = self.grant_until = 0.0

    def _phase(self, phase, handoff=None, secure=True):
        # Revoke in memory first, so an unsuccessful persistence write can never arm input.
        self.epoch += 1
        self._clear()
        self.arm_requested = False
        self.arm_deadline = 0.0
        self.phase, self.handoff = PAUSED, None
        # The Hermes agent's desktop lease follows whether the human is actually
        # DRIVING (the only phases that admit phone input), not the legacy mode:
        # after a handback (PAUSED) nobody is driving, so the agent may continue.
        driving = phase in (USER, WAIT)
        if phase == WAIT and handoff:
            self.control.request_human(handoff['user_instruction'], secure=secure)
        else:
            self.control.set(mode='agent' if phase == AGENT_PHASE else 'human', human_driving=driving,
                             completed=phase == AGENT_PHASE, prompt='', resume_token='', secure=False)
        self.phase, self.handoff = phase, handoff
        if phase == DONE:
            self.until = 0.0
            self.task = ''  # A completed/stopped task cannot be resumed.

    def _refresh(self):
        if self.ended() and self.phase != DONE:
            self._phase(DONE)
        elif self.clock() >= self.until and (self.phase == AGENT_PHASE or self.pending):
            self._phase(PAUSED)
        elif self.pending and self.clock() >= self.grant_until:
            self._phase(PAUSED)
        elif self.arm_requested and self.clock() >= self.arm_deadline:
            self._phase(PAUSED)

    def _state(self):
        return dict(phase=self.phase, epoch=self.epoch, step=self.step, checking=self.phase == AGENT_PHASE and not self.plan,
                    summary=self.summary, task=self.task, handoff=copy.deepcopy(self.handoff),
                    pending=copy.deepcopy(self.pending), pointer=copy.deepcopy(self.pointer),
                    monitor_healthy=self.clock() < self.until, arm_requested=self.arm_requested,
                    phone=self._phone_driving())

    def _admits_phone(self):
        return self.phase == USER or (self.phase == WAIT and self.handoff is not None)

    def _phone_driving(self):
        """The owner is driving from the phone: its taps are real pointer input on this Mac.

        The Mac companion's control bar floats above every window and is hidden from
        screen capture, so the phone cannot see it. While this is true the bar must
        take no pointer input: otherwise a tap on whatever the phone shows there is
        swallowed by the bar, or presses one of its buttons unseen.
        """
        try:
            return bool(self._admits_phone() and self.phone())
        except Exception:
            return False

    def request(self, role, data):
        with self.lock:
            op = data.get('op') if isinstance(data, dict) else None
            op = op if type(op) is str and op in UI | AGENT | {'status'} else 'unknown'
            try:
                self._refresh()
                if role not in ('companion', 'agent') or not (op == 'status' or
                        (op in UI if role == 'companion' else op in AGENT)):
                    raise Refusal('operation not permitted')
                if set(data) - {'op','epoch'} - FIELDS.get(op,set()):
                    raise Refusal('unexpected operation fields')
                extra = self._dispatch(op, data) or {}
                result = dict(ok=True, **extra)
            except Refusal as e:
                result = dict(ok=False, error=str(e))
            except Exception:
                result = dict(ok=False, error='operation unavailable')
            if op not in ('status', 'monitor') or not result['ok']:
                self.audit('supervisor', dict(ts=time.time(), op=op, epoch=self.epoch,
                                              result='ok' if result['ok'] else 'denied'))
            return dict(**result, state=self._state())

    def _dispatch(self, op, d):
        if op == 'status':
            return
        if 'epoch' in d and (type(d['epoch']) is not int or d['epoch'] != self.epoch):
            raise Refusal('stale ownership epoch')
        if self.phase == DONE and (self.ended() or not (op == 'take_control' or
                (op == 'set_task' and d.get('epoch') == self.epoch))):
            raise Refusal('session finished')
        if op == 'monitor':
            self.until = self.clock() + self.HEARTBEAT if d.get('healthy') is True else 0
            if self.arm_requested and not self.until:
                self._phase(PAUSED)
            self._refresh()
        elif op == 'hand_back':
            if self.clock() >= self.until or self.pending or (self.arm_requested and d.get('epoch') != self.epoch):
                raise Refusal('explicit approval or healthy monitor required')
            self._phase(AGENT_PHASE)
        elif op in ('pause', 'stop', 'physical_input', 'take_control', 'set_task'):
            if op == 'set_task':
                self.task = self._text(d,'task',4000)
                self.summary = self.step = ''
            if op == 'physical_input' and (self.phase == USER or (self.phase == WAIT and self.handoff)):
                return
            self._phase({'stop': DONE, 'physical_input': USER, 'take_control': USER}.get(op, PAUSED))
        elif op in ('approve','deny'):
            if self.phase != WAIT or not self.pending or self.pending['id'] != d.get('id'):
                raise Refusal('no matching approval')
            if op == 'deny':
                self._phase(PAUSED)
                return
            pending, binding, until = self.pending, self.binding, self.grant_until
            self._phase(AGENT_PHASE)
            self.pending, self.binding, self.grant_until = pending, binding, until
            self.pending['approved'] = True
        elif op in AGENT:
            self._gate(d)
            return self._worker(op,d)

    def _gate(self, d):
        if (self.phase != AGENT_PHASE or self.clock() >= self.until or self.ended() or
                type(d.get('epoch')) is not int or d['epoch'] != self.epoch or
                self.control.get()['mode'] != 'agent'):
            raise Refusal('fresh agent ownership required')

    @staticmethod
    def _text(d,key,limit=512):
        v = d.get(key)
        if not isinstance(v,str) or not v.strip() or len(v) > limit or '\x00' in v:
            raise Refusal('invalid text field')
        return v

    def _action(self, d):
        a = d.get('action')
        if not isinstance(a,dict):
            raise Refusal('invalid action')
        k = a.get('kind')
        if k == 'click' and set(a) == {'kind','x','y'} and all(
                type(a[n]) in (float,int) and 0 <= a[n] <= 1 for n in ('x','y')):
            return dict(kind=k,x=float(a['x']),y=float(a['y']))
        if k in ('key','type'):
            name = 'text' if k == 'type' else 'key'
            if set(a) == {'kind',name}:
                return {'kind':k,name:self._text(a,name,2000 if k == 'type' else 48)}
        raise Refusal('invalid action')

    def _image(self,d):
        # A pixel provider can block. Do not delay takeover or monitor traffic.
        # An in-flight capture is private to this process; discard it if revoked.
        ticket = self.capture_ticket = object()
        self.lock.release()
        try:
            try:
                data, mime = self.capture()
                valid = mime in ('image/png','image/jpeg') and type(data) is bytes and 0 < len(data) <= 12*1024*1024
                digest = hashlib.sha256(data).digest() if valid else None
            except Exception:
                valid = False
        finally:
            self.lock.acquire()
        self._refresh()
        self._gate(d)
        if self.capture_ticket is not ticket:
            raise Refusal('capture superseded')
        if not valid:
            self._phase(WAIT,dict(reason='Screen privacy could not be verified.',
                                   user_instruction='Complete this step directly on the Mac.',
                                   resume_plan='Recheck the screen after handback.'))
            raise Refusal('private capture unavailable')
        if self.binding and digest != self.binding[0]:
            self._phase(PAUSED)
            raise Refusal('screen changed; approval discarded')
        return data, mime, digest

    def _worker(self,op,d):
        if op == 'handoff':
            self._phase(WAIT,{k:self._text(d,k) for k in ('reason','user_instruction','resume_plan')})
        elif op == 'finish':
            self._phase(DONE)
        elif op == 'frame':
            self.frame_id = self.plan = None
            self.ready = False
            image, mime, self.digest = self._image(d)
            self.frame_id = secrets.token_hex(16)
            self.frame_until = self.clock() + self.FRAME_TTL
            return dict(image=base64.b64encode(image).decode('ascii'),mime=mime,frame_id=self.frame_id)
        elif op in ('plan','propose'):
            if not self.frame_id or self.frame_id != d.get('frame_id') or self.clock() >= self.frame_until:
                raise Refusal('fresh frame required')
            if op == 'plan':
                if self.plan is not None:
                    raise Refusal('frame already planned')
                self.plan = self._text(d,'summary'), self._text(d,'step')
                self.summary, self.step = self.plan
                return
            if not self.plan:
                raise Refusal('fresh plan required')
            a, label = self._action(d), self._text(d,'label')
            if a['kind'] not in self._senders:
                if a['kind'] != 'click':
                    raise Refusal('action unavailable')
                self._phase(WAIT, dict(reason='The click target cannot be verified.',
                                       user_instruction='Make the selection directly on the Mac, then hand back.',
                                       resume_plan='Check a fresh frame before continuing.'), secure=False)
                raise Refusal('manual click required')
            binding = (self.digest,self.plan,a,label)
            if self.pending:
                if binding != self.binding:
                    self._phase(PAUSED)
                    raise Refusal('proposal changed; approval discarded')
                self.ready = True
            else:
                self._phase(WAIT)
                self.binding = binding
                self.pending = dict(id=secrets.token_hex(16), label=label, action=a,approved=False)
                self.grant_until = self.clock() + self.APPROVAL_TTL
            if a['kind'] == 'click':
                self._point(a,'preview')
        elif op == 'execute':
            if not (self.pending and self.pending['id'] == d.get('id') and self.pending['approved'] and self.ready):
                raise Refusal('fresh matching approved proposal required')
            if self.clock() >= self.frame_until:
                self._phase(PAUSED)
                raise Refusal('approved plan expired')
            self.ready = False
            a = self.pending['action']
            self._image(d)  # final privacy/target check, including any intervening takeover
            if self.clock() >= self.frame_until:
                self._phase(PAUSED)
                raise Refusal('approved plan expired')
            self._clear()  # Never replay, including on ambiguous delivery.
            try:
                self._senders[a['kind']](a)
            except Exception:
                self._phase(PAUSED)
                raise Refusal('delivery unconfirmed; inspect the Mac')
            if a['kind'] == 'click':
                self._point(a,'click')

    def _point(self,a,stage):
        self.seq += 1
        self.pointer = dict(x=a['x'],y=a['y'],seq=self.seq,stage=stage)

    def phone_control(self):
        with self.lock:
            self._refresh()
            state = self._state()
            public = {k:state[k] for k in ('phase','epoch','step','checking','summary','handoff')}
            return {**self.control.get(),'supervision':{**public,'capabilities':['pause']}}

    def phone_input_allowed(self):
        # Caller holds shared session dispatch lock.
        self._refresh()
        return self._admits_phone()

    def legacy_control(self,actor,action,data):
        # Explicit whitelist: an HTTP caller cannot tunnel socket operations.
        self._refresh()
        if self.phase == DONE and (self.ended() or action != 'take_over' or actor != 'human'):
            raise Refusal('session finished')
        if action == 'hand_back' and actor == 'human':
            token = self.control.get()['resume_token']
            supplied = data.get('resume_token','')
            if token and (not isinstance(supplied,str) or not supplied.isascii() or not secrets.compare_digest(token,supplied)):
                raise Refusal('stale resume token')
            if self.pending or self.phase not in (USER,WAIT):
                raise Refusal('human handback not available')
            self._phase(PAUSED)
            self.until = 0.0  # previous heartbeat may belong to a disarmed helper
            self.arm_requested = True
            self.arm_deadline = self.clock() + self.HEARTBEAT
        elif action == 'pause' and actor == 'human':
            self._phase(PAUSED)
        elif action == 'take_over' or (action == 'set_mode' and actor == 'agent' and data.get('mode') == 'human'):
            if self.phase != WAIT or self.handoff is None:
                self._phase(USER)
        elif action == 'set_mode' and actor == 'agent' and data.get('mode') == 'agent':
            if self.phase != AGENT_PHASE:
                raise Refusal('waiting for human handback')
        elif action == 'request_human' and actor == 'agent':
            self._phase(WAIT,dict(reason='Human assistance requested.',user_instruction=self._text(data,'prompt'),
                                  resume_plan='Check the screen after handback.'),secure=bool(data.get('secure',True)))
        else:
            raise Refusal('operation not permitted')


DEFAULT_SOCKET = Path.home()/'Library/Application Support/Hermes Remote/control.sock'


def _peer_role(conn, companion, companion_pid_ok):
    """UID establishes only eligibility for public status, never agent authority."""
    if sys.platform == 'darwin':
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if ctypes.CDLL(None).getpeereid(conn.fileno(),ctypes.byref(uid),ctypes.byref(gid)) or uid.value != os.getuid():
            return None
        pid = conn.getsockopt(0,2)  # SOL_LOCAL, LOCAL_PEERPID (sys/un.h)
        if companion and pid > 0 and companion_pid_ok(pid):
            buf = ctypes.create_string_buffer(4096)
            if ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(pid,buf,len(buf)) > 0:
                p = Path(os.fsdecode(buf.value))
                try:
                    st = companion.lstat()
                    if (stat.S_ISREG(st.st_mode) and st.st_uid in (0,os.getuid()) and
                            not st.st_mode & 0o022 and p.samefile(companion)):
                        return 'companion'
                except OSError:
                    pass
        return 'local'
    if hasattr(socket,'SO_PEERCRED'):
        _, uid, _ = struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        return 'local' if uid == os.getuid() else None
    return None


class _UnixServer(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 32

    def handle_error(self,*unused):
        # Tracebacks from malformed clients can contain raw request text.
        pass


class LocalAuthority:
    """One private JSON line per connection. No operation is mounted on HTTP."""
    def __init__(self,model,path=DEFAULT_SOCKET,companion_executable=None,*,model_factory=None,
                 agent_capability=None, companion_pid_ok=lambda pid: False):
        if agent_capability is not None and (type(agent_capability) is not bytes or len(agent_capability) != 32):
            raise ValueError('invalid session capability')
        self._agent_cap = agent_capability.hex() if agent_capability is not None else None
        self.companion_pid_ok = companion_pid_ok
        self.model, self.path = model, Path(path)
        self.model_factory = model_factory
        self.companion = Path(companion_executable) if companion_executable else None
        self.dirfd = self.server = self.thread = self.inode = None

    def __enter__(self):
        path = self.path
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.dirfd = os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            st = os.fstat(self.dirfd)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
                raise OSError('unsafe socket directory')
            fcntl.flock(self.dirfd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if os.path.lexists(path):
                st = path.lstat()
                if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise OSError('unsafe preexisting socket path')
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.5)
                    if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                        raise OSError('socket already in use')
                path.unlink()  # stale, private, and directory singleton lock held

            owner = self
            class Handler(socketserver.StreamRequestHandler):
                timeout = 2
                def handle(self):
                    try:
                        role = _peer_role(self.connection,owner.companion,owner.companion_pid_ok)
                        if not role:
                            raise ValueError()
                        raw = self.rfile.readline(65537)
                        if len(raw) > 65536 or not raw.endswith(b'\n'):
                            raise ValueError()
                        response = owner._request(role,json.loads(raw))
                    except Exception:
                        response = dict(ok=False,error='invalid local request')
                    self.wfile.write(json.dumps(response,allow_nan=False).encode()+b'\n')
            self.server = _UnixServer(str(path),Handler,bind_and_activate=False)
            self.server.server_bind()
            self.inode = path.lstat()
            path.chmod(0o600)
            if self.model_factory:
                self.model = self.model_factory()
            self.server.server_activate()
            self.thread = threading.Thread(target=self.server.serve_forever,args=(0.05,),daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.close()
            raise

    def _request(self, role, data):
        if type(data) is not dict:
            raise ValueError()
        if role == 'local':
            if data == {'op':'status'}:
                # Last known phase only. No privileged dispatch (including its error snapshots).
                with self.model.lock:
                    return {'ok': True, 'state': {'phase': self.model.phase, 'epoch': self.model.epoch}}
            proof = data.pop('_agent_cap', None)
            if (self._agent_cap is None or type(proof) is not str or len(proof) != 64 or
                    not secrets.compare_digest(self._agent_cap, proof)):
                raise ValueError()
            role = 'agent'
        elif role != 'companion':
            raise ValueError()
        return self.model.request(role, data)

    def close(self):
        if self.thread and self.thread.is_alive():
            self.server.shutdown()
            self.thread.join()
        if self.server:
            self.server.server_close()
        if self.inode:
            try:
                if os.path.samestat(self.path.lstat(),self.inode):
                    self.path.unlink()
            except FileNotFoundError:
                pass
        if self.dirfd is not None:
            os.close(self.dirfd)
        self.dirfd = self.server = self.thread = self.inode = None

    def __exit__(self,*unused):
        self.close()
