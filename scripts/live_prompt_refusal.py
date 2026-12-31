"""Live acceptance: a REAL macOS prompt, refused from a browser session.

Manual check, not part of the test suite: it raises a genuine keychain
prompt on this Mac and refuses it. Denying withholds access and enters no
credential; it does not delete or change anything.

    python3 -B scripts/live_prompt_refusal.py

It starts its own ISOLATED fixture panel (a spare port, a private control
file) so the live session, its tunnel and its credentials are untouched.
"""
import http.client
import json
import os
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
AXDUMP = ROOT / 'scripts' / 'ax_dump.applescript'


def ax_state():
    """The raw accessibility state of the alert, for evidence."""
    if not AXDUMP.exists():
        return '(no AX dump helper)'
    out = subprocess.run(['osascript', str(AXDUMP)], capture_output=True, text=True, timeout=30)
    return out.stdout.strip() or '(no SecurityAgent window)'


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def call(port, path, payload=None, cookie=None, master=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=8)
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
    """A private panel on its own port, with its own control file and socket."""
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
    """Redeem an invitation exactly as the phone does, and keep the cookie."""
    status, data, _ = call(port, '/launch', {}, master='fixture-master')
    assert status == 200, (status, data[:200])
    ticket = json.loads(data)['ticket']
    status, data, headers = call(port, '/redeem', {'ticket': ticket})
    assert status == 200, (status, data[:200])
    return headers['Set-Cookie'].split(';')[0]


def raise_prompt():
    """Ask the keychain for an item, which raises the real SecurityAgent prompt.

    stdout and stderr go to DEVNULL on purpose: if the request were ever
    GRANTED, the secret would be written to this process's stdout. It is
    not, and the child is terminated either way. Only a refusal is pressed.
    """
    return subprocess.Popen(
        ['security', 'find-generic-password', '-s', KEYCHAIN_ITEM, '-w'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_for_prompt(timeout=30.0):
    probe = consent.ConsentProbe()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        live = probe.detect_now()
        if live and live.get('buttons'):
            return live
        time.sleep(0.5)
    return None


def main():
    port = free_port()
    root = Path(tempfile.mkdtemp(prefix='hr-live-refusal-'))
    panel = start_fixture(port, root)
    child = None
    try:
        cookie = browser_session(port)
        print('browser session established on the isolated panel')

        child = raise_prompt()
        live = wait_for_prompt()
        if not live:
            print('RESULT: no macOS prompt was raised; nothing to refuse')
            return 1
        print('live prompt:', live['host'], '| offered to the phone:',
              [(b['name'], b['kind']) for b in live['buttons']], '| protected:', live['protected'])
        if [b['name'] for b in live['buttons']] != ['Deny']:
            print('RESULT: the phone was offered something other than a refusal')
            return 1

        # The panel's probe is cached and refreshed in the background, so the
        # first read can be empty; the phone polls until it appears.
        body = {}
        for _ in range(20):
            status, data, _ = call(port, '/consent', cookie=cookie)
            body = json.loads(data)
            if (body.get('consent') or {}).get('buttons'):
                break
            time.sleep(0.5)
        print('panel sees the prompt:', status, (body.get('consent') or {}).get('buttons'))
        if [b['name'] for b in body['consent']['buttons']] != ['Deny']:
            print('RESULT: the panel did not publish the refusal')
            return 1

        status, _, _ = call(port, '/control', {'action': 'take_over'}, cookie=cookie)
        print('owner takes control:', status)

        status, data, _ = call(port, '/consent', {'button': 'Deny', 'confirm': False}, cookie=cookie)
        print('phone presses Deny:', status, data[:120])
        if status != 200:
            print('RESULT: the refusal was refused by the panel')
            return 1

        print('--- AX after the refusal ---')
        print(ax_state())
        print('requesting process released:', child.poll() is not None, '| rc:', child.poll())

        after = consent.ConsentProbe().detect_now()
        print('prompt after the refusal:', (after or {}).get('host'))
        if after and after.get('buttons'):
            print('RESULT: the Mac prompt is STILL OPEN')
            return 1
        print('RESULT: the Mac prompt was refused from the browser session')
        return 0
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
    sys.exit(main())
