"""Does the panel still see the Mac's pointer while a consent prompt is up?

The phone draws its own pointer overlay from the X-Cursor-* headers on the
frame response. If a consent dialog makes the driver refuse that read, the
pointer vanishes from the phone and the owner is told "the cursor isn't
visible" for a reason that has nothing to do with the pointer.

    python3 -B scripts/check_cursor_during_prompt.py
"""
import http.client
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import consent  # noqa: E402

KEYCHAIN_ITEM = 'Chrome Safe Storage'


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def call(port, path, payload=None, cookie=None, master=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=20)
    body = None if payload is None else json.dumps(payload)
    headers = {'Content-Type': 'application/json'} if body is not None else {}
    if cookie:
        headers['Cookie'] = cookie
    if master:
        path = path + ('&' if '?' in path else '?') + 't=' + master
    conn.request('GET' if payload is None else 'POST', path, body, headers)
    res = conn.getresponse()
    data = res.read()
    out = (res.status, data, dict(res.getheaders()))
    conn.close()
    return out


def start_fixture(port, root):
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / 'server.py'), '--port', str(port),
         '--state-file', str(root / 'fixture-state'),
         '--control-file', str(root / 'owner'),
         '--token', 'fixture-master',
         '--supervisor-socket', str(root / 'ctl.sock')],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            status, _, _ = call(port, '/status?t=fixture-master')
            if status in (200, 401):
                return proc
        except OSError:
            pass
        if proc.poll() is not None:
            raise RuntimeError('fixture panel exited')
        time.sleep(0.2)
    proc.terminate()
    raise RuntimeError('fixture panel did not start')


def browser_session(port):
    status, data, _ = call(port, '/launch', {}, master='fixture-master')
    assert status == 200, (status, data[:200])
    ticket = json.loads(data)['ticket']
    status, data, headers = call(port, '/redeem', {'ticket': ticket})
    assert status == 200, (status, data[:200])
    return headers['Set-Cookie'].split(';')[0]


def cursor_headers(port, cookie):
    status, _, headers = call(port, '/frame.jpg', cookie=cookie)
    return status, {k: v for k, v in headers.items() if k.lower().startswith('x-cursor')}


def main():
    port = free_port()
    root = Path(tempfile.mkdtemp(prefix='hr-cursor-'))
    panel = start_fixture(port, root)
    child = None
    try:
        cookie = browser_session(port)
        status, cur = cursor_headers(port, cookie)
        print('baseline frame:', status, cur or 'NO CURSOR HEADERS')

        child = subprocess.Popen(
            ['security', 'find-generic-password', '-s', KEYCHAIN_ITEM, '-w'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        probe = consent.ConsentProbe()
        deadline = time.monotonic() + 30
        live = None
        while time.monotonic() < deadline:
            live = probe.detect_now()
            if live and live.get('buttons'):
                break
            time.sleep(0.5)
        print('prompt up:', (live or {}).get('host'))
        time.sleep(1.5)

        status, cur = cursor_headers(port, cookie)
        print('frame during the prompt:', status, cur or 'NO CURSOR HEADERS')
        print('RESULT:', 'the pointer is still reported'
              if cur else 'the pointer is NOT reported while a prompt is up')
    finally:
        if child is not None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        panel.terminate()
        try:
            panel.wait(timeout=5)
        except subprocess.TimeoutExpired:
            panel.kill()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    main()
