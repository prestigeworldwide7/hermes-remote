"""Live acceptance: the PHONE UI refuses a REAL macOS prompt.

Drives the actual panel page in Chromium against an isolated fixture panel
(a spare port, a private control file), raises a genuine keychain prompt on
this Mac, taps the panel's own Deny button, and then checks the Mac.

    uv run --with playwright python3 -B scripts/live_phone_refusal.py

It refuses only: no credential is entered, nothing is granted, and the
prompt is one this script raises itself. The live session, its tunnel and
its credentials are untouched.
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
AXDUMP = ROOT / 'scripts' / 'ax_dump.applescript'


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


def ax_state():
    if not AXDUMP.exists():
        return '(no AX dump helper)'
    out = subprocess.run(['osascript', str(AXDUMP)], capture_output=True, text=True, timeout=30)
    return out.stdout.strip() or '(no SecurityAgent window)'


def main():
    from playwright.sync_api import sync_playwright

    port = free_port()
    root = Path(tempfile.mkdtemp(prefix='hr-live-phone-'))
    panel = start_fixture(port, root)
    child = None
    try:
        cookie = browser_session(port)
        print('browser session established on the isolated panel')

        child = raise_prompt()
        probe = consent.ConsentProbe()
        deadline = time.monotonic() + 30
        live = None
        while time.monotonic() < deadline:
            live = probe.detect_now()
            if live and live.get('buttons'):
                break
            time.sleep(0.5)
        if not live:
            print('RESULT: no macOS prompt was raised; nothing to refuse')
            return 1
        print('live prompt:', live['host'], '| offered to the phone:',
              [(b['name'], b['kind']) for b in live['buttons']], '| protected:', live['protected'])

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='chrome', headless=True)
            try:
                ctx = browser.new_context(viewport={'width': 390, 'height': 844},
                                          has_touch=True, is_mobile=True)
                ctx.add_cookies([{'name': 'sess', 'value': cookie.split('=', 1)[1],
                                   'domain': '127.0.0.1', 'path': '/'}])
                page = ctx.new_page()
                page.goto('http://127.0.0.1:%d/' % port, wait_until='domcontentloaded')
                # Take control: the owner must hold the desktop to answer.
                page.locator('#modeBtn').click()
                page.wait_for_timeout(1200)

                deny = page.locator('#consent').get_by_role('button', name='Deny')
                deny.wait_for(state='visible', timeout=30000)
                print('panel offers:', page.locator('#consentButtons').inner_text())
                print('panel note:', page.locator('#consentNote').inner_text())
                deny.click()
                page.wait_for_timeout(2500)
                print('phone status:', page.locator('#deliveryStatus').inner_text())

                after = consent.ConsentProbe().detect_now()
                print('--- AX after the phone refusal ---')
                print(ax_state())
                print('requesting process released:', child.poll() is not None, '| rc:', child.poll())
                print('prompt after:', (after or {}).get('host'))
                raw = subprocess.run(['osascript', str(consent.FIND_SCRIPT)],
                                     capture_output=True, text=True, timeout=30).stdout.strip()
                print('raw detector output:', raw[:300] or '(empty)')
                if after and after.get('buttons'):
                    print('RESULT: the Mac prompt is STILL OPEN')
                    return 1
                print('RESULT: the Mac prompt was refused from the phone UI')
                return 0
            finally:
                browser.close()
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
