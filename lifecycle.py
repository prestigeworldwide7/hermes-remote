"""Shared primitives for the panel's local lifecycle tools."""
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

ROLES = ('tunnel_pid', 'caffeinate_pid', 'pid')


def process_records(st):
    pids = [(key, st[key]) for key in ROLES if st.get(key) is not None]
    if (st.get('pid') is None or not isinstance(st.get('identities', {}), dict) or
            any(type(pid) is not int or not 1 < pid <= 2**31 - 1 for _, pid in pids) or
            len({pid for _, pid in pids}) != len(pids)):
        raise ValueError('invalid process record')
    return pids


def all_absent(st):
    pids = process_records(st)
    if (type(st.get('port')) is not int or not 1 <= st['port'] <= 65535 or
            type(st.get('started')) not in (int, float) or not 0 < st['started'] < math.inf or
            not isinstance(st.get('token'), str) or not re.fullmatch(r'[A-Za-z0-9_-]+', st['token'])):
        raise ValueError('invalid session record')
    if 'identities' in st:
        identities = st['identities']
        if (set(identities) != {key for key, _ in pids} or
                not all(isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v) for v in identities.values())):
            raise ValueError('invalid process identities')
    for _, pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        return False  # Even a reused PID is ambiguous; no destructive recovery.
    return True


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        entry = os.fstat(fd)
        if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid() or
                entry.st_mode & 0o077 or entry.st_nlink != 1):
            raise ValueError('unsafe session state')
        raw = file.read(65537)
    if len(raw) > 65536:
        raise ValueError('oversized session state')
    return raw


def generation(state):
    # Bind a repair request to exactly one observation, including rotations.
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def read_record(path):
    state = json.loads(read_private(path))
    if not isinstance(state, dict):
        raise ValueError('invalid session state')
    return state


def write_private(path, text):
    """Publish a complete owner-only inode; never write through an old link."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.panel-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


class Lifecycle:
    """The panel's mutation lock.

    A long provisioning wait must NOT hold it. `/remote stop` has to be able
    to end a session that is still waiting for the provider to publish its
    tunnel hostname, and a second `/remote` must be able to observe that the
    session it started is still coming up.

    The lock is an open file description, not a path: releasing closes the
    descriptor without unlinking it, so a second process never locks a
    different inode and believes it holds the lock.
    """

    def __init__(self, root):
        self.root = root
        self.fd = None

    def acquire(self, blocking: bool = True, timeout: float = 30.0) -> bool:
        """Take the lock. False means another operation holds it.

        A bounded wait: the launcher re-acquires this lock after a long
        provider wait, and a launcher that could never re-acquire it would
        hang the session instead of finishing it.
        """
        if self.fd is not None:
            return True
        fd = os.open(self.root / '.lifecycle.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            entry = os.fstat(fd)
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
                raise OSError('unsafe lifecycle lock')
            deadline = None if not blocking else time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if deadline is None or time.monotonic() >= deadline:
                        os.close(fd)
                        return False
                    time.sleep(0.2)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)  # do not unlink: a second inode would split the lock
            self.fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc):
        self.release()
        return False


def serialized(root, operation, *args):
    """Serialize mutations even when the underlying scripts are run directly."""
    lock = Lifecycle(root)
    try:
        if not lock.acquire(blocking=False):
            print('panel lifecycle busy; try again later', file=sys.stderr)
            return 1
        return operation(*args)
    except (OSError, ValueError, subprocess.SubprocessError):
        print('panel lifecycle operation failed; verify session state', file=sys.stderr)
        return 1
    finally:
        lock.release()


def terminated(pid) -> bool:
    """True if the PID names a process that has exited but not been reaped.

    A zombie still occupies its PID and still appears in ``ps``, so a check
    that trusts the process table alone would read it as alive. The launcher
    stays alive while the provider publishes the name, so it is still the
    parent of the panel it started: a child it never reaps stays a zombie.
    """
    result = subprocess.run(
        ['/bin/ps', '-ww', '-p', str(pid), '-o', 'stat='],
        env={'LC_ALL': 'C', 'TZ': 'UTC'}, capture_output=True, text=True, timeout=3,
    )
    if result.returncode:
        return False
    return result.stdout.strip().startswith('Z')


def identity(pid):
    """Fingerprint a PID, uid, start time and executable, never its arguments."""
    result = subprocess.run(
        ['/bin/ps', '-ww', '-p', str(pid), '-o', 'pid=,uid=,lstart=,comm='],
        env={'LC_ALL': 'C', 'TZ': 'UTC'}, capture_output=True, text=True, timeout=3,
    )
    row = result.stdout.strip()
    if result.returncode or not row:
        # ps errors (including permission/inspection failures) are not proof of exit.
        os.kill(pid, 0)  # raises ProcessLookupError only when absent
        raise OSError('process identity unavailable')
    if terminated(pid):
        # The process has exited; only its table entry survives. It must not be
        # fingerprinted as a live process, or a confirmed shutdown reads as
        # unconfirmed.
        raise ProcessLookupError('process has exited')
    return hashlib.sha256(row.encode()).hexdigest()


def owns_listener(pid, port):
    result = subprocess.run(
        ['/usr/sbin/lsof', '-nP', '-a', '-p', str(pid), f'-iTCP:{port}',
         '-sTCP:LISTEN', '-Fn'], capture_output=True, text=True, timeout=3,
    )
    rows = result.stdout.splitlines()
    return (result.returncode == 0 and f'p{pid}' in rows and
            f'n127.0.0.1:{port}' in rows)

TAILSCALE = '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
TAIL_ORIGIN = re.compile(r'https://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net:8443')


def ts_json(*args):
    return json.loads(subprocess.check_output([TAILSCALE, *args, '--json'], timeout=4,
                                             stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


def tail_origin():
    status = ts_json('status')
    base = 'https://' + status['Self']['DNSName'].rstrip('.') + ':8443'
    if status['BackendState'] != 'Running' or not status['Self']['Online'] or not TAIL_ORIGIN.fullmatch(base):
        raise ValueError('Tailscale unavailable')
    return base


def port_claims(config):
    for item in [config, *config.get('Foreground', {}).values()]:
        if any(v and k.endswith(':8443') for k,v in item.get('AllowFunnel', {}).items()):
            yield None
        if '8443' in item.get('TCP', {}) or any(k.endswith(':8443') for k in item.get('Web', {})):
            yield item


def private_route(config, host, port):
    claims = list(port_claims(config))
    if len(claims) != 1 or claims[0] is None or claims[0] is config:
        return False
    item = claims[0]
    return (item.get('TCP', {}).get('8443') == {'HTTPS': True} and
            item.get('Web', {}).get(host) == {'Handlers': {'/': {'Proxy': f'http://127.0.0.1:{port}'}}})


def tail_verified(base, port):
    return base == tail_origin() and private_route(ts_json('serve', 'status'), base[8:], port)
