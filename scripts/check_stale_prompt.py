"""Does the detector report a prompt that is already gone?

After a refusal the SecurityAgent process lingers for a moment while it
exits. A probe that reads the accessibility tree during that window can
see a window whose buttons are still listed, and the panel would then
block the owner's taps on a dialog that no longer exists.

    python3 -B scripts/check_stale_prompt.py
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import consent  # noqa: E402

KEYCHAIN_ITEM = 'Chrome Safe Storage'


def raw():
    out = subprocess.run(['osascript', str(consent.FIND_SCRIPT)],
                         capture_output=True, text=True, timeout=30)
    return out.stdout.strip()


def main():
    child = subprocess.Popen(
        ['security', 'find-generic-password', '-s', KEYCHAIN_ITEM, '-w'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        probe = consent.ConsentProbe()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            live = probe.detect_now()
            if live and live.get('buttons'):
                break
            time.sleep(0.5)
        print('prompt up:', (live or {}).get('host'))
        token = consent._token(live.get('text'))
        out = subprocess.run(['osascript', str(consent.CLICK_SCRIPT), 'Deny', token],
                             capture_output=True, text=True, timeout=30)
        print('press:', out.stdout.strip())
        for i in range(8):
            time.sleep(0.4)
            r = raw()
            parsed = consent._parse(r)
            print('read %d: raw=%r -> host=%s' % (
                i, r[:90], (parsed or {}).get('host')))
    finally:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()


if __name__ == '__main__':
    main()
