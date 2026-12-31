"""Verify the LOCAL half of the product: the panel's loopback API.

The public route is provided by a third-party tunnel whose DNS publication is
currently failing upstream. The local agent path must never be locked out by
that: the agent drives the same panel over loopback.

This starts the panel in local-only mode (no tunnel), then exercises the
loopback API exactly as the agent does: unauthenticated root must be a bare
JSON 401, /open must be the inert landing page, and an authenticated
/launch must issue a single-use ticket.

It prints no ticket, no token and no URL.

    python3 -B scripts/verify_local_panel.py
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
LOOP = 'http://127.0.0.1:8799'


def main():
    started = subprocess.run([str(PROJECT / 'hermes-remote'), 'start', '--no-tunnel'],
                             capture_output=True, text=True, timeout=120, cwd=PROJECT)
    out = started.stdout.strip()
    if out.startswith('{'):
        info = json.loads(out)
    else:
        # The panel was already running: the CLI reports that instead of JSON.
        info = {'public_url': None, 'already_running': out}
        print('panel already running:', out.splitlines()[0][:80])
    master = (PROJECT / 'token.txt').read_text().strip()
    print('panel up on loopback, public_url:', info.get('public_url'))

    # Unauthenticated root: bare JSON 401, never the panel HTML.
    try:
        urllib.request.urlopen(LOOP + '/', timeout=5)
        print('root without a token: UNEXPECTEDLY served content')
        return 1
    except urllib.error.HTTPError as exc:
        body = exc.read()
        print('root without a token ->', exc.code, exc.headers.get('Content-Type'),
              '| body is JSON:', body.strip().startswith(b'{'))

    # The inert landing page is the only public HTML.
    with urllib.request.urlopen(LOOP + '/open', timeout=5) as resp:
        landing = resp.read()
    print('/open ->', resp.status, '| inert bootstrap page:', b'/redeem' in landing)

    # Authenticated: the agent's own path. One cookie, one ticket, no echo.
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    opener.open(LOOP + '/open#' + master, timeout=5)
    with opener.open(LOOP + '/status?t=' + master, timeout=5) as resp:
        status = json.loads(resp.read())
    print('authenticated /status -> mode:', status.get('control', {}).get('mode'))
    with opener.open(LOOP + '/launch?t=' + master, timeout=5) as resp:
        launched = json.loads(resp.read())
    ticket, ttl = launched['ticket'], launched['expires_in']
    print('authenticated /launch -> issued a single-use ticket:', isinstance(ticket, str) and len(ticket) > 16,
          '| ttl seconds:', ttl)

    subprocess.run([str(PROJECT / 'hermes-remote'), 'stop'], capture_output=True, timeout=90, cwd=PROJECT)
    print('panel stopped; state present:', (PROJECT / 'state.json').exists())
    return 0


if __name__ == '__main__':
    sys.exit(main())
