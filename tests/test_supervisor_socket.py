"""Disposable Unix listener, no current socket or session records read."""
import json
import ctypes
import os
import secrets
import socket
import stat
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import server
import supervisor as sv


@pytest.fixture
def location():
    # Darwin sun_path is short; do not use the long pytest worker path.
    scratch = Path.home()/'.hermes/cache/scratch'
    with tempfile.TemporaryDirectory(prefix='hr',dir=scratch if scratch.is_dir() else None) as d:
        yield Path(d)/'private'/'control.sock'


def query(path, wire):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect(str(path))
        s.sendall(wire)
        if not wire.endswith(b'\n'):
            s.shutdown(socket.SHUT_WR)  # finish the deliberately truncated fixture only
        return json.loads(s.makefile('rb').readline())


def test_wire_roles_socket_modes_and_one_command(location):
    m = sv.Supervisor(server.ControlState(location.parent.parent/'owner'),threading.RLock(),
                      capture=Mock(),send=Mock(),audit=Mock())
    with sv.LocalAuthority(m,location,companion_executable=location.parent/'missing'):
        assert stat.S_IMODE(location.lstat().st_mode) == 0o600
        assert stat.S_IMODE(location.parent.lstat().st_mode) == 0o700
        # A private socket and matching UID are not agent credentials.
        m.task = 'private synthetic task'
        assert query(location,b'{"op":"status"}\n') == {
            'ok': True, 'state': {'phase': m.phase, 'epoch': m.epoch}}
        for request in ({'op':'frame','epoch':m.epoch}, {'op':'status','role':'agent'},
                        {'op':'status','_agent_cap':'wrong'}, {'op':'finish','epoch':m.epoch}):
            reply = query(location, json.dumps(request).encode()+b'\n')
            assert reply.get('ok') is False and 'state' not in reply and 'image' not in reply
        m.capture.assert_not_called()
        assert not query(location,b'{"op":"monitor","role":"companion","healthy":true}\n')['ok']
        assert not query(location,b'not json\n')['ok']
        assert not query(location,b'[]\n')['ok']
        assert not query(location,b'{"op":"status"}')['ok']
        assert not query(location,b'x'*65537+b'\n')['ok']
        factory=Mock(return_value=m)
        with pytest.raises(OSError):
            with sv.LocalAuthority(None,location,model_factory=factory): pass
        factory.assert_not_called()  # losing listener owner must not mutate shared handoff state
    assert not location.exists()


def test_reject_unsafe_runtime_and_never_unlink_files(location):
    location.parent.mkdir(mode=0o755)
    location.parent.chmod(0o755)
    with pytest.raises(OSError):
        with sv.LocalAuthority(Mock(),location): pass
    location.parent.chmod(0o700)
    location.write_text('untouched')
    with pytest.raises(OSError):
        with sv.LocalAuthority(Mock(),location): pass
    assert location.read_text() == 'untouched'


def test_agent_capability_is_session_scoped_even_during_active_task(location):
    send = Mock()
    m = sv.Supervisor(server.ControlState(location.parent.parent/'owner'),threading.RLock(),
                      capture=Mock(return_value=(b'synthetic','image/png')),send=send,audit=Mock())
    for message in ({'op':'set_task','task':'synthetic private task'}, {'op':'monitor','healthy':True}, {'op':'hand_back'}):
        assert m.request('companion',message)['ok']
    assert m.phase == 'AGENT_DRIVING'
    old, current = secrets.token_bytes(32), secrets.token_bytes(32)
    def request(op, capability=None):
        q={'op':op,'epoch':m.epoch}
        if capability is not None: q['_agent_cap']=capability.hex()
        return query(location,json.dumps(q).encode()+b'\n')
    with sv.LocalAuthority(m,location,agent_capability=old):
        assert request('status',old)['state']['task'] == m.task
    with sv.LocalAuthority(m,location,agent_capability=current):
        for missing_or_stale in (None,old):
            for op in ('frame','plan','propose','execute','finish','handoff'):
                assert request(op,missing_or_stale) == {'ok':False,'error':'invalid local request'}
        m.capture.assert_not_called(); send.assert_not_called()
        assert request('frame',current)['ok']; m.capture.assert_called_once()


@pytest.mark.skipif(sys.platform != 'darwin',reason='Darwin peer executable identification')
def test_kernel_peer_identity_for_fixture_companion(location):
    # Explicitly trust the test interpreter in this isolated listener, never in production.
    m = sv.Supervisor(server.ControlState(location.parent.parent/'owner'),threading.RLock(),
                      capture=Mock(),send=Mock(),audit=Mock())
    # Apple's python3 launcher can exec Python.app; trust only this test process's actual image.
    buf = ctypes.create_string_buffer(4096)
    assert ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(os.getpid(),buf,len(buf)) > 0
    executable = Path(os.fsdecode(buf.value))
    with sv.LocalAuthority(m,location,companion_executable=executable,companion_pid_ok=lambda pid: False):
        # Even the right executable cannot authorize an independent instance.
        assert not query(location,b'{"op":"monitor","healthy":true}\n')['ok']
        assert 'task' not in query(location,b'{"op":"status"}\n')['state']
    with sv.LocalAuthority(m,location,companion_executable=executable,companion_pid_ok=lambda pid: pid == os.getpid()):
        assert query(location,b'{"op":"monitor","healthy":true}\n')['ok']
        assert query(location,b'{"op":"hand_back"}\n')['state']['phase'] == 'AGENT_DRIVING'


def test_owned_server_boot_fixture_never_starts_native_runtime(location):
    import signal, subprocess, time
    from contextlib import closing
    from http.client import HTTPConnection
    root=location.parent.parent
    with socket.socket() as probe:
        probe.bind(('127.0.0.1',0)); port=probe.getsockname()[1]
    proc=subprocess.Popen([sys.executable,server.__file__,'--port',str(port),'--state-file',str(root/'fixture-state'),
                           '--control-file',str(root/'owner'),'--token','fixture','--supervisor-socket',str(location)],
                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        deadline=time.monotonic()+4
        while not location.exists() and proc.poll() is None and time.monotonic()<deadline: time.sleep(.02)
        assert location.is_socket()
        assert query(location,b'{"op":"status"}\n')['state']['phase']=='PAUSED'
        with closing(HTTPConnection('127.0.0.1',port,timeout=2)) as conn:
            conn.request('POST','/input?t=fixture','{"action":"click"}')
            assert conn.getresponse().status == 403
    finally:
        if proc.poll() is None: proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=4)
    assert proc.returncode == 0 and not location.exists()
