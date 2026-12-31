"""Diagnostic: why does the AX press not always dismiss the keychain alert?

Raises one real keychain prompt, waits for it to settle, presses Deny once
through the same AX path the panel uses, then reports the AX state and
whether the requesting process was released.

    python3 -B scripts/diag_prompt_press.py
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import consent  # noqa: E402

AXDUMP = ROOT / 'scripts' / 'ax_dump.applescript'
ITEM = 'Chrome Safe Storage'


def dump():
    out = subprocess.run(['osascript', str(AXDUMP)], capture_output=True, text=True, timeout=30)
    return out.stdout.strip()


def main():
    settle = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0
    child = subprocess.Popen(['security', 'find-generic-password', '-s', ITEM, '-w'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        probe = consent.ConsentProbe()
        deadline = time.monotonic() + 20
        live = None
        while time.monotonic() < deadline:
            live = probe.detect_now()
            if live and live.get('buttons'):
                break
            time.sleep(0.5)
        print('prompt up:', (live or {}).get('host'), '| windows:', (live or {}).get('windows'))
        print('--- AX before (settle %ss) ---' % settle)
        time.sleep(settle)
        print(dump())

        token = consent._token(live.get('text'))
        print('token:', repr(token))
        out = subprocess.run(['osascript', str(ROOT / 'consent_click.applescript'), 'Deny', token],
                             capture_output=True, text=True, timeout=30)
        print('press output:', out.stdout.strip(), out.stderr.strip()[:200])
        time.sleep(1.5)
        print('child exited after press:', child.poll() is not None, '| rc:', child.poll())
        print('--- AX after ---')
        print(dump())
        after = probe.detect_now()
        print('detector after:', (after or {}).get('host'), '| buttons:',
              [(b['name'], b['kind']) for b in (after or {}).get('buttons', [])])
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()


if __name__ == '__main__':
    main()
