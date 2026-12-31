#!/usr/bin/env python3
"""
Hermes Remote — control this Mac from the Telegram chat.

Usage:
  hermes-remote start [--no-tunnel]     start the panel, report its origin
  hermes-remote stop                    stop panel and tunnel
  hermes-remote status                  show recorded origin and process IDs
  hermes-remote bar                     reopen the native control bar for a supervised session
  hermes-remote doctor                  check installed bar and local control state (read only)
  hermes-remote rotate                  invalidate the current credentials
"""

import http.client
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from lifecycle import identity, owns_listener, process_records, read_record, serialized, write_private

HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"
START = HERE / "start.py"
STOP = HERE / "stop.py"


def read_state() -> dict:
    try:
        return read_record(STATE)
    except (OSError, ValueError):
        return {}


def cmd_start(args) -> int:
    cmd = [sys.executable, "-u", str(START)] + args
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        stages = {51:'DNS publication', 52:'HTTPS connection', 53:'Cloudflare rate limit (15 min cooldown)',
                  54:'TLS verification', 55:'public routing', 56:'timeout', 57:'connector exit',
                  58:'session changed or unsafe'}
        print('panel start failed: ' + stages.get(out.returncode, 'check session state'), file=sys.stderr)
        return out.returncode
    try:
        info = json.loads(out.stdout.strip().splitlines()[-1])
        safe = public_metadata(info)
    except (IndexError, ValueError):
        print('invalid launcher result', file=sys.stderr)
        return 1
    print(json.dumps(safe, indent=2))
    return 0


def cmd_stop(_args) -> int:
    out = subprocess.run([sys.executable, str(STOP)], capture_output=True, text=True)
    print(out.stdout.strip())
    # The reason a stop failed is on stderr. Swallowing it leaves the human
    # with a bare exit code and no way to tell a busy panel from a session
    # that could not be verified.
    if out.stderr.strip():
        print(out.stderr.strip(), file=sys.stderr)
    return out.returncode


from lifecycle import TAIL_ORIGIN, tail_verified

def public_metadata(st):
    if not isinstance(st, dict):
        raise ValueError('invalid session metadata')
    public = st.get('public_url')
    if public is not None and (not isinstance(public, str) or not TAIL_ORIGIN.fullmatch(public)):
        raise ValueError('invalid public origin')
    result = {'public_url': public}
    for key in ('port', 'pid', 'tunnel_pid'):
        value = st.get(key)
        if value is not None and type(value) is not int:
            raise ValueError('invalid session metadata')
        result[key] = value
    return result


def cmd_status(_args) -> int:
    st = read_state()
    if not st:
        print("panel not running")
        return 1
    try:
        info = public_metadata(st)
        info['record_age_s'] = int(time.time() - st['started'])
    except (KeyError, TypeError, ValueError, OverflowError):
        print('invalid session metadata', file=sys.stderr)
        return 1
    info['health'] = 'unverified'
    try:
        roles = dict(process_records(st))
        port = st['port']
        if not (1 <= port <= 65535 and 'public_url' in st and not st.get('repair_pending')):
            raise ValueError()
        for role in ('pid', 'tunnel_pid', 'caffeinate_pid'):
            if role in roles and identity(roles[role]) != st['identities'][role]:
                raise ValueError()
        if not owns_listener(roles['pid'], port):
            raise ValueError()
        if st['public_url'] is not None:
            from start import wait_for_dns
            if 'tunnel_pid' in roles and tail_verified(st['public_url'], port) and wait_for_dns(st['public_url'], timeout=6):
                info['health'] = 'tailnet'
        elif 'tunnel_pid' not in roles:
            info['health'] = 'loopback-listener'
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    print(json.dumps(info, indent=2))
    return int(info['health'] == 'unverified')


def cmd_url(_args) -> int:
    print('URL export is disabled; use the private delivery helper', file=sys.stderr)
    return 1


def cmd_rotate(_args) -> int:
    return serialized(HERE, rotate)


def rotate() -> int:
    """Invalidate the live token immediately — kills any URL that leaked.

    The result is reported only after OBSERVING that the old token is
    rejected and the new one is accepted. Reporting success on the basis of
    control flow alone (e.g. "the request raised, so it must be dead") is
    how an operator ends up believing a leaked URL is dead while it is
    live — the one failure mode this command exists to prevent.
    """
    st = read_state()
    if not st:
        print("panel not running", file=sys.stderr)
        return 1
    import secrets

    new = secrets.token_urlsafe(32)
    token_file = HERE / "token.txt"
    old = st.get('token')
    port = st.get('port')
    if (type(port) is not int or not 1 <= port <= 65535 or
            not isinstance(old, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', old)):
        print('invalid rotation metadata', file=sys.stderr)
        return 1
    pid = st.get('pid')
    ids = st.get('identities')
    if (type(pid) is not int or not 1 < pid <= 2**31 - 1 or not isinstance(ids, dict)
            or not ids.get('pid') or identity(pid) != ids['pid'] or not owns_listener(pid, port)):
        print('cannot verify the recorded loopback origin; rotation refused', file=sys.stderr)
        return 1
    write_private(token_file, new)

    def status(tok):
        """Go directly to loopback; no ambient proxies or redirects."""
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        try:
            conn.request('GET', f'/status?t={tok}')
            return conn.getresponse().status
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    # Wait for the server's rotation watcher to pick the new token up, then
    # confirm the old one is rejected and the new one works.
    deadline = time.monotonic() + 15
    old_rejected = False
    new_accepted = False
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if old and status(old) == 401:
            old_rejected = True
        if status(new) == 200:
            new_accepted = True
        if old_rejected and new_accepted:
            break

    if not (old_rejected and new_accepted):
        print(json.dumps({
            "rotated": False,
            "old_token_rejected": old_rejected,
            "new_token_accepted": new_accepted,
            "error": ("could not confirm the rotation took effect; "
                      "treat the old URL as STILL LIVE and restart the panel"),
        }, indent=2), file=sys.stderr)
        return 1

    st["token"] = new
    st.pop('takeover_url', None)
    st.pop('local_url', None)
    write_private(STATE, json.dumps(st, indent=2))
    (HERE / 'takeover-url.txt').unlink(missing_ok=True)
    print(json.dumps({
        "rotated": True,
        "old_token_rejected": True,
        "new_token_accepted": True,

    }, indent=2))
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    rest = sys.argv[2:]
    if cmd in ('bar','doctor'):
        from companion_runtime import CompanionRuntime, doctor
        info = doctor()
        if cmd == 'doctor':
            print(json.dumps(info, indent=2))
            return 0 if info['app_installed'] and info['supervisor'] != 'not connected' else 1
        if info['supervisor'] == 'not connected':
            print('No supervised session. End an older session on your phone, then send /remote again.', file=sys.stderr)
            return 1
        return 0 if CompanionRuntime(HERE).show() else 1
    if cmd == "start":
        return cmd_start(rest)
    if cmd == "stop":
        return cmd_stop(rest)
    if cmd == "status":
        return cmd_status(rest)
    if cmd == "url":
        return cmd_url(rest)
    if cmd == "rotate":
        return cmd_rotate(rest)
    if cmd in ("ask", "wait", "yield", "resume"):
        # Delegate to the handoff client, which speaks the agent side of the
        # Grok-style agent/human handoff.
        return subprocess.run(
            [sys.executable, str(HERE / "handoff.py")] + [cmd] + rest).returncode
    if cmd == "handoff-status":
        return subprocess.run(
            [sys.executable, str(HERE / "handoff.py"), "status"]).returncode
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())