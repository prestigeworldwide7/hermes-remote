#!/usr/bin/env python3
"""Stop only the recorded panel processes whose identities still match."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from lifecycle import (ROLES, identity, process_records, read_record, serialized, terminated,
                       write_private)

HERE = Path(__file__).resolve().parent
STATE = HERE / 'state.json'



def matches(pid, expected):
    """True if verified, False if absent; ambiguity must abort teardown."""
    try:
        if not expected:
            os.kill(pid, 0)
            raise ValueError('unverified legacy process')
        if terminated(pid):
            # The process has exited and only its table entry survives. It is
            # gone, and signalling it would be pointless.
            return False
        if identity(pid) != expected:
            raise ValueError('process identity changed')
        return True
    except ProcessLookupError:
        return False


def main():
    return serialized(HERE, stop)


def stop():
    try:
        st = read_record(STATE)
    except FileNotFoundError:
        release_agent_lease()
        print('no recorded panel')
        return 0
    try:
        pids = process_records(st)
        identities = st.get('identities', {})
        # Verify the whole set before the first signal. In particular, the
        # server has its own sidecar teardown handler on SIGTERM.
        live = [(k, pid, identities.get(k)) for k, pid in pids if matches(pid, identities.get(k))]
        for key, pid, expected in live:
            if key == 'pid':
                # Sidecars are gone. The server must not signal a recycled PID
                # from the old record when its own TERM handler runs.
                for sidecar in ROLES[:-1]:
                    st.pop(sidecar, None)
                    identities.pop(sidecar, None)
                write_private(STATE, json.dumps(st))
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if not matches(pid, expected):
                    break
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    break
                time.sleep(1)
            else:
                if matches(pid, expected):
                    raise OSError('process exit not confirmed')
        for name in ('takeover-url.txt', 'token.txt'):
            (HERE / name).unlink(missing_ok=True)
        STATE.unlink()
    except (OSError, ValueError, subprocess.SubprocessError):
        print('cannot verify shutdown; state retained', file=sys.stderr)
        return 1
    release_agent_lease()
    print('panel stopped')
    return 0


def release_agent_lease():
    # A server that had to be SIGKILLed could not release the Hermes desktop
    # lease itself; without this the agent would stay blocked indefinitely.
    # Production checkout only: test copies must never touch the real lease.
    if os.environ.get('HERMES_REMOTE_AGENT_LEASE', '1') == '0':
        return
    try:
        if not HERE.samefile(Path.home() / 'Projects' / 'desktop-remote'):
            return
        from agent_lease import AgentLease
        AgentLease().resume_agent()
    except (OSError, ImportError):
        pass


if __name__ == '__main__':
    sys.exit(main())
