#!/usr/bin/env python3
"""
Launcher for the Hermes Remote panel.

Starts the local server and optional tunnel. Reports origin metadata only.

Usage:
  python3 start.py [--port N] [--idle-timeout S] [--max-lifetime S]
"""

import argparse
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from lifecycle import (Lifecycle, all_absent, generation, identity, owns_listener, process_records,
                       read_private, read_record, serialized, write_private)

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"
STATE = HERE / "state.json"
LOG = HERE / "remote.log"
TUNNEL_LOG = HERE / "tunnel.log"
import lifecycle as ts
URL_RE = ts.TAIL_ORIGIN


def probe(url, asset, timeout):
    import http.client
    conn = http.client.HTTPSConnection(url.removeprefix('https://'), timeout=timeout)
    try:
        conn.request('GET', '/open')
        response = conn.getresponse()
        return 0 if response.status == 200 and response.read(len(asset)+1) == asset else 55
    except socket.gaierror:
        return 51
    except ssl.SSLError:
        return 54
    except (socket.timeout, TimeoutError):
        return 56
    except (OSError, http.client.HTTPException):
        return 52
    finally:
        conn.close()


def wait_for_dns(url: str, timeout: float = 90, *, failure=None, child=None, keepalive=None) -> bool:
    """Bound getaddrinfo as well as TCP, TLS and the complete response body."""
    if not URL_RE.fullmatch(url):
        return False
    asset = (HERE / 'open.html').read_bytes()
    deadline = time.monotonic() + timeout
    wall = time.time() + timeout
    delay = .5
    while time.monotonic() < deadline and time.time() < wall:
        if child is not None and child.poll() is not None:
            return False
        if keepalive is not None:
            # The panel expires an idle session and tears its sidecars down
            # with it, so the session must stay active while we wait.
            keepalive()
        budget = min(5, deadline - time.monotonic(), wall - time.time())
        if budget <= 0:
            break
        result = []
        worker = threading.Thread(target=lambda: result.append(probe(url, asset, budget)), daemon=True)
        worker.start()
        worker.join(budget)
        code = result[0] if result else 56
        if not code and time.monotonic() < deadline and time.time() < wall:
            return True
        if failure is not None:
            failure[:] = [code or 56]
        if worker.is_alive() or code == 54:
            return False
        time.sleep(max(0, min(delay, deadline-time.monotonic(), wall-time.time())))
        delay = min(4, delay * 2)
    return False


def log(msg: str) -> None:
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def main() -> int:
    lock = Lifecycle(HERE)
    if not lock.acquire(blocking=False):
        print('panel lifecycle busy; try again later', file=sys.stderr)
        return 1
    try:
        return start(lock)
    except (OSError, ValueError, subprocess.SubprocessError):
        print('panel lifecycle operation failed; verify session state', file=sys.stderr)
        return 1
    finally:
        lock.release()


def start(lock) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--idle-timeout", type=int, default=1200)
    ap.add_argument("--max-lifetime", type=int, default=28800)
    ap.add_argument("--no-tunnel", action="store_true",
                    help="skip the Tailscale Serve route (loopback only)")
    ap.add_argument("--tunnel-timeout", type=int, default=15,
                    help="seconds to keep retrying tunnel provisioning")
    ap.add_argument("--publish-timeout", type=int, default=180,
                    help="seconds to wait for one hostname to resolve before trying a fresh one")
    ap.add_argument("--max-attempts", type=int, default=2,
                    help="how many fresh hostnames to try before giving up")
    ap.add_argument('--repair', help=argparse.SUPPRESS)
    args = ap.parse_args()
    if not 1 <= args.port <= 65535 or min(args.idle_timeout, args.max_lifetime, args.tunnel_timeout, args.publish_timeout, args.max_attempts) <= 0:
        log('invalid port or timeout; expiry must remain enabled')
        return 2

    if args.repair is not None:
        return repair(args, lock)

    return cold_start(args, lock)


class Superseded(OSError):
    """Only reap our own children; session files no longer belong to us."""


def cold_start(args, lock):
    stale = os.path.lexists(STATE)
    if stale and not all_absent(read_record(STATE)):
        log('recorded processes are not all absent; start refused')
        return 1

    # Missing state is not proof of a free port. Do not change the token
    # watched by an existing panel before checking for a conflict.
    with socket.socket() as probe:
        # Match ThreadingHTTPServer when an old connection is in TIME_WAIT.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('127.0.0.1', args.port))
    if stale:
        STATE.unlink()

    owned = []
    def spawn(*args, **kwargs):
        child = subprocess.Popen(*args, **kwargs)
        owned.append(child)
        return child

    superseded = False
    success = False
    try:
        result = launch(args, spawn, lock)
        success = result == 0
        return result
    except Superseded:
        superseded = True
        return 58
    finally:
        if not success:
            clean = True
            for child in reversed(owned):
                try:
                    reap(child)
                except (OSError, subprocess.TimeoutExpired):
                    clean = False
            if clean and not superseded:
                for name in ('takeover-url.txt', 'token.txt', 'state.json'):
                    (HERE / name).unlink(missing_ok=True)
            elif not clean:
                log('child exit unconfirmed; session records retained')


def repair(args, lock):
    """Reattach a verified public session without restarting its control plane."""
    st = read_record(STATE)
    if (args.no_tunnel or args.port != 8799 or st.get('port') != args.port
            or generation(st) != args.repair or all_absent(st)):
        return 58
    base = st.get('public_url')
    if not (isinstance(base, str) and URL_RE.fullmatch(base) and st.get('tunnel_pid')
            or base is None and st.get('repair_pending') is True):
        return 58  # never promote a local-only or incomplete launch
    ids = st.get('identities', {})
    if (not st.get('caffeinate_pid') or not ids or not re.fullmatch(r'[A-Za-z0-9_-]{43}', st['token'])
            or read_private(HERE/'token.txt').decode('ascii').strip() != st['token']):
        return 58

    def live(role):
        try:
            if identity(st[role]) != ids[role]:
                raise ValueError('process identity changed')
            return True
        except ProcessLookupError:
            return False

    present = {role for role, _ in process_records(st) if live(role)}
    if 'pid' not in present:
        # A crashed origin may leave a public connector behind. Reuse the
        # verified teardown under our existing lifecycle lock, never stop.main().
        from stop import stop
        if stop() != 0:
            return 58
        return cold_start(args, lock)
    if 'caffeinate_pid' not in present or not owns_listener(st['pid'], args.port):
        return 58
    if 'tunnel_pid' in present:
        import signal
        # Recheck before each signal. Never touch an ambiguous or reused PID.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not live('tunnel_pid'):
                break
            try:
                os.kill(st['tunnel_pid'], sig)
            except ProcessLookupError:
                break
            time.sleep(1)
        if live('tunnel_pid'):
            return 58

    def record(child):
        st.update(public_url=None, repair_pending=True, tunnel_pid=child.pid if child else None)
        if child:
            ids['tunnel_pid'] = identity(child.pid)
        else:
            ids.pop('tunnel_pid', None)
        write_private(STATE, json.dumps(st))

    def alive():
        return live('pid') and live('caffeinate_pid') and owns_listener(st['pid'], args.port)

    children = []
    def spawn(*a, **kw):
        child = subprocess.Popen(*a, **kw)
        children.append(child)
        return child

    superseded = False
    success = False
    try:
        record(None)
        write_private(TUNNEL_LOG, '')
        # A repaired session must also stay alive while its new name publishes.
        keepalive = session_keepalive(args.port, st['token'], st['pid'])
        code, child, url = provision(args, spawn, record, alive, keepalive, lock)
        if code:
            return code
        if not alive() or child.poll() is not None or not live('tunnel_pid'):
            return 58
        st.pop('repair_pending')
        st['public_url'] = url
        write_private(STATE, json.dumps(st))
        success = True
        # Report the tunnel that is serving this link. The human reads this
        # output to judge whether a session is up; leaving the connector out
        # of it says "no tunnel" while a tunnel is serving the invitation.
        print(json.dumps({'public_url': url, 'port': args.port, 'pid': st['pid'],
                          'tunnel_pid': st.get('tunnel_pid')}))
        return 0
    except Superseded:
        superseded = True
        return 58
    finally:
        if not success:
            for child in children:
                reap(child)
            if not superseded:
                record(None)


def reap(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)


def session_keepalive(port, token, pid):
    """Return a callable that marks the local session active.

    The panel expires an idle session and tears its sidecars down with it, so
    a connector whose hostname takes minutes to publish would be killed by the
    panel's own watchdog while the launcher is still waiting on the provider.
    The touch is a locally authenticated GET of the session's own status over
    loopback: it never leaves the Mac and it never reaches the edge.
    """
    import http.client

    def touch():
        try:
            if not owns_listener(pid, port):
                return
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.connect()
                if not owns_listener(pid, port):
                    return
                conn.request('GET', '/status?t=' + token)
                response = conn.getresponse()
                response.read()
            finally:
                conn.close()
        except Exception:
            # The panel may be gone or may not answer: the launcher decides
            # whether the session is still alive, never this heartbeat.
            pass

    return touch


def provision(args, spawn, record, alive, keepalive=None, lock=None):
    # Foreground Serve config belongs to this child only. No persistent
    # mapping, Funnel, reset, or fallback to a publicly reachable provider.
    try:
        base = ts.tail_origin()
        if list(ts.port_claims(ts.ts_json('serve', 'status'))):
            return 55, None, None
        if not alive():
            return 1, None, None
        child = spawn([ts.TAILSCALE, 'serve', '--https=8443', f'http://127.0.0.1:{args.port}'],
                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, start_new_session=True)
        record(child)
        previous = generation(read_record(STATE)) if lock else None
        if lock:
            lock.release()
        try:
            failure = [56]
            ready = wait_for_dns(base, min(15, args.tunnel_timeout), failure=failure,
                                 child=child, keepalive=keepalive)
        finally:
            if lock:
                try:
                    if not lock.acquire() or generation(read_record(STATE)) != previous:
                        raise Superseded()
                except (OSError, ValueError) as exc:
                    raise Superseded() from exc
        if child.poll() is not None or not alive():
            return 57, None, None
        if not ready:
            return failure[0], None, None
        if not ts.tail_verified(base, args.port):
            return 55, None, None
        return 0, child, base
    except Superseded:
        raise
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        return 57, None, None


def launch(args, spawn, lock):
    token = secrets.token_urlsafe(32)
    (HERE / 'takeover-url.txt').unlink(missing_ok=True)

    # Keep diagnostics and request metadata owner-only.
    for f in (LOG, TUNNEL_LOG):
        write_private(f, '')

    # Record the server pid as soon as it exists, and again as each sidecar
    # is spawned, so the server can identify its own sidecars during startup.
    started = time.time()
    fingerprints = {}
    def write_state(**extra) -> None:
        ids = {}
        for key in ('pid', 'caffeinate_pid', 'tunnel_pid'):
            pid = extra.get(key)
            if pid is not None:
                if (key, pid) not in fingerprints:
                    fingerprints[key, pid] = identity(pid)
                ids[key] = fingerprints[key, pid]
        st = {"token": token, "port": args.port, "started": started, "identities": ids}
        st.update(extra)
        write_private(STATE, json.dumps(st, indent=2))

    # Publish the new credential before starting the server's token watcher.
    write_private(HERE / 'token.txt', token)

    with LOG.open('a') as server_log:
        server = spawn(
            [sys.executable, '-u', str(SERVER), '--port', str(args.port),
             '--host', '127.0.0.1', '--idle-timeout', str(args.idle_timeout),
             '--max-lifetime', str(args.max_lifetime),
             '--token-file', str(HERE / 'token.txt'),
             '--rotate-token-file', str(HERE / 'token.txt'),
             '--state-file', str(STATE), '--verbose'],
            stdout=server_log, stderr=subprocess.STDOUT, start_new_session=True,
        )
    # On macOS the spawned interpreter can be an exec shim. Only the child
    # that owns the listener has the durable executable identity we need.
    # No public tunnel or wake assertion exists at this point.
    # A successful TCP connect alone may be somebody else's listener.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if server.poll() is not None:
            log("server exited early; see " + str(LOG))
            return 1
        if owns_listener(server.pid, args.port):
            break
        time.sleep(0.3)
    else:
        log("server did not come up in time")
        return 1

    write_state(pid=server.pid)
    tunnel = None
    public_url = None

    # -d holds the display awake; -u also wakes one that is already asleep.
    caffeinate = spawn(
        ["/usr/bin/caffeinate", "-d", "-u"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    write_state(pid=server.pid, caffeinate_pid=caffeinate.pid)


    if not args.no_tunnel:
        def record(child):
            write_state(pid=server.pid, caffeinate_pid=caffeinate.pid,
                        tunnel_pid=child.pid if child else None)

        def alive():
            return server.poll() is None and caffeinate.poll() is None

        # The panel expires an idle session and kills its sidecars with it, so
        # the session must stay active while the provider publishes the name.
        keepalive = session_keepalive(args.port, token, server.pid)
        code, tunnel, public_url = provision(args, spawn, record, alive, keepalive, lock)
        if code:
            return code

    if server.poll() is not None or caffeinate.poll() is not None or not owns_listener(server.pid, args.port):
        log('panel origin no longer verified; aborting startup')
        return 1
    if tunnel is not None and tunnel.poll() is not None:
        return 57
    write_state(pid=server.pid, tunnel_pid=tunnel.pid if tunnel else None,
                caffeinate_pid=caffeinate.pid, public_url=public_url)

    print(json.dumps({
        "public_url": public_url,
        "port": args.port,
        "pid": server.pid,
        # Report the tunnel that is serving this link. The human reads this
        # output to judge whether a session is up; leaving the connector out
        # of it says "no tunnel" while a tunnel is serving the invitation.
        "tunnel_pid": tunnel.pid if tunnel else None,
    }))

    # Keep the verified children alive independently of this process.
    return 0


if __name__ == "__main__":
    sys.exit(main())