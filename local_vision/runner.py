"""Opt-in, foreground-only vision endpoint. Fetch and serve are separate commands."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import sys
import signal
import subprocess
import tempfile
import urllib.request

REV = '72e986006ef53e37cdd3f6d4241c90b0f01df376'
BASE = f'https://huggingface.co/ggml-org/SmolVLM-500M-Instruct-GGUF/resolve/{REV}/'
CACHE = Path.home()/'.cache'/'desktop-remote'/'local-vision'/REV
ENGINE_ENV = 'HERMES_LOCAL_VISION_ENGINE'            # path to a llama-server binary; else the first on PATH
RESERVED_ENV = 'HERMES_LOCAL_VISION_RESERVED_PORTS'  # comma-separated ports this endpoint must never take
FILES = {
    'SmolVLM-500M-Instruct-Q8_0.gguf': (436806912, '9d4612de6a42214499e301494a3ecc2be0abdd9de44e663bda63f1152fad1bf4'),
    'mmproj-SmolVLM-500M-Instruct-Q8_0.gguf': (108783360, 'd1eb8b6b23979205fdf63703ed10f788131a3f812c7b1f72e0119d5d81295150'),
}


def valid(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest() == digest


def fetch():
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, (size, digest) in FILES.items():
        dest = CACHE/name
        if valid(dest, size, digest):
            print('Verified cached', name)
            continue
        if dest.exists():
            sys.exit(f'Invalid cached file: {dest}; inspect before replacing')
        with tempfile.NamedTemporaryFile(dir=CACHE, delete=False) as f:
            tmp = Path(f.name)
        try:
            with urllib.request.urlopen(BASE+name, timeout=45) as res, tmp.open('wb') as f:
                remaining = size
                while remaining:
                    data = res.read(min(1024*1024, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    f.write(data)
                if res.read(1) or remaining:
                    sys.exit('Wrong download size')
            if not valid(tmp, size, digest):
                sys.exit('Wrong download digest')
            tmp.replace(dest)
            print('Verified download', name, size, flush=True)
        finally:
            tmp.unlink(missing_ok=True)


def engine():
    """The llama-server to run: the one named in the environment, else the first on PATH.

    A named engine that is missing is an error, not a reason to run a different binary.
    """
    named = os.environ.get(ENGINE_ENV)
    found = named or shutil.which('llama-server')
    if not found:
        sys.exit(f'No llama-server on PATH. Set {ENGINE_ENV} to the binary.')
    path = Path(found).expanduser()
    if not (path.is_file() and os.access(path, os.X_OK)):
        sys.exit(f'{ENGINE_ENV} is not an executable file: {path}' if named else f'Not an executable file: {path}')
    return path


def reserved_ports():
    """Ports another local service owns, so a mistyped --port cannot take its place."""
    raw = os.environ.get(RESERVED_ENV, '')
    try:
        return {int(part) for part in raw.split(',') if part.strip()}
    except ValueError:
        sys.exit(f'{RESERVED_ENV} must be a comma-separated list of port numbers')


def serve(port):
    if not (1024 <= port <= 65535) or port in reserved_ports():
        sys.exit('Use an unprivileged, non-reserved port (default 8080)')
    binary = engine()
    for name, spec in FILES.items():
        if not valid(CACHE/name, *spec):
            sys.exit('Missing or invalid verified weights. Run runner.py fetch explicitly.')
    model, projector = (str(CACHE/name) for name in FILES)
    from endpoint import Handler, LocalServer
    sandbox = '/usr/bin/sandbox-exec'
    profile = '(version 1) (allow default) (deny network-outbound)'
    # Bind before spawning. Only this private filesystem socket reaches the model.
    with LocalServer(('127.0.0.1',port), Handler) as server, tempfile.TemporaryDirectory(dir=CACHE.parent, prefix='vis-') as work:
        server.backend = str(Path(work)/'m.sock')
        if len(os.fsencode(server.backend)) >= 104:
            sys.exit('TMPDIR too long for a private UNIX socket')
        args = [str(binary), '-m', model, '--mmproj', projector, '--alias','desktop-vision',
                '--host',server.backend,'--offline','--no-webui','--no-slots',
                '--cache-ram','0','--no-warmup','--fit','off','-ngl','0','--no-mmproj-offload',
                '--device','none','--no-op-offload','-np','1','-t','4','-c','4096','-ub','128',
                '-n','216','--temp','0','--jinja','--log-disable']
        # --offline disables weight downloads, NOT arbitrary image URL fetches.
        # No provider credentials/config in child env; OS denies new outbound connections.
        def stop(*_):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM,stop)
        child = subprocess.Popen([sandbox, '-p', profile, *args], env={'HOME':str(Path.home()),'PATH':'/usr/bin:/bin','TMPDIR':work})
        try:
            server.timeout = .25
            while child.poll() is None:
                server.handle_request()
            sys.exit(f'Backend exited: {child.returncode}')
        finally:
            child.terminate()
            try:
                child.wait(5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    cmds = ap.add_subparsers(dest='command', required=True)
    cmds.add_parser('fetch', help='fetch and verify fixed weights to user cache')
    cmds.add_parser('serve', help='serve cached files in foreground').add_argument('--port', type=int, default=8080)
    a = ap.parse_args()
    fetch() if a.command == 'fetch' else serve(a.port)
