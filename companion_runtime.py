"""Local desktop companion lifetime. No Telegram or panel secret enters the app/worker argv."""
import os
import plistlib
import secrets
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

BID = 'com.hermes.remote.companion'
BUNDLE = Path.home()/'Applications/Hermes Remote.app'


def bundle_executable(bundle):
    try:
        with (bundle/'Contents/Info.plist').open('rb') as f:
            meta = plistlib.load(f)
        name = meta.get('CFBundleExecutable')
        if meta.get('CFBundleIdentifier') != BID or not isinstance(name, str) or not name or Path(name).name != name:
            return None
        exe = bundle/'Contents/MacOS'/name
        info = exe.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid()) and
                not info.st_mode & 0o022 and os.access(exe, os.X_OK)):
            return exe
    except (ValueError, OSError, TypeError, plistlib.InvalidFileException):
        pass
    return None


def valid_bundle(bundle):
    return bundle_executable(bundle) is not None


def reap(child, timeout=3):
    if child is None or child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait(timeout=3)


def reap_model(model):
    if model is None:
        return
    # The runner normally reaps its backend itself. If the wrapper was killed
    # abruptly, its private group can outlive it with the model still loaded.
    reap(model, timeout=7)
    try:
        os.getsid(model.pid)
    except ProcessLookupError:
        try:
            os.killpg(model.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # No surviving group members.
    # If the leader PID has already been reused, never signal the new owner.


class TaskEngine:
    """Only allocate the local vision model for an explicitly entered, running task."""
    def __init__(self):
        self.running = False; self.last = 0

    def next(self, phase, has_task, now, pending=False):
        if phase == 'AGENT_DRIVING' and has_task:
            self.last = now
            if self.running: return 'hold'
            self.running = True
            return 'start'
        if self.running and phase == 'WAITING_FOR_USER' and has_task and pending:
            # Only this worker holds the reviewed plan. The supervisor expires it.
            return 'hold'
        if self.running and (not has_task or phase in (None,'DONE') or now-self.last >= 30):
            self.running = False
            return 'stop'
        return 'hold' if self.running else 'idle'


def _status(path, control=None):
    from agent_worker import Control
    try:
        state = (control or Control(path, timeout=1.5, limit=65536)).status()
        phase = state['phase']
        if type(state.get('epoch')) is int and phase in ('USER_DRIVING','WAITING_FOR_USER','AGENT_DRIVING','PAUSED','DONE'):
            return dict(phase=phase, epoch=state['epoch'], task=isinstance(state.get('task'), str) and bool(state['task'].strip()),
                        pending=isinstance(state.get('pending'), dict))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


SOCKET = Path.home()/'Library/Application Support/Hermes Remote/control.sock'


def doctor(path=None):
    return {'app_installed':valid_bundle(BUNDLE),'supervisor':_status(path or SOCKET).get('phase','not connected')}


def model_ready(pid, port):
    import http.client
    from lifecycle import owns_listener
    if not owns_listener(pid, port):
        return False
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        conn.request('GET', '/health')
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def spawn_authorized(argv, capability, **kwargs):
    """Only the named child inherits the read end. The secret is never an argument."""
    if type(capability) is not bytes or len(capability) != 32:
        raise ValueError('invalid session capability')
    reader, writer = os.pipe()
    try:
        with os.fdopen(writer, 'wb') as pipe:
            pipe.write(capability)
        return subprocess.Popen([*argv, '--capability-fd', str(reader)], pass_fds=(reader,), close_fds=True, **kwargs)
    finally:
        os.close(reader)


def guarded_worker(parent, worker, path, capability):
    """Manage children, not the session: a finished task never terminates the guard."""
    import socket
    from agent_worker import Control
    quitting = False
    def interrupt(sig, frame):
        nonlocal quitting
        quitting = True
    signal.signal(signal.SIGTERM, interrupt)
    control = Control(path, server_pid=parent, timeout=1.5, limit=65536, capability=capability)
    engine = TaskEngine()
    child = model = failed_epoch = managed_epoch = None

    def stop_children():
        nonlocal child, model
        reap(child); child = None
        reap_model(model); model = None
        engine.running = False

    try:
        while not quitting and os.getppid() == parent:
            status = _status(path, control)
            phase, epoch = status.get('phase'), status.get('epoch')
            try:
                if child is not None and child.poll() == 0:
                    stop_children()  # DONE may already have been replaced by a new task.
                if ((model is not None and model.poll() is not None) or
                        (child is not None and child.poll() is not None)):
                    raise OSError('child exited')
                transition = engine.next(phase, status.get('task') and epoch != failed_epoch,
                                         time.monotonic(), status.get('pending'))
                if transition == 'stop':
                    stop_children()
                elif transition == 'start':
                    managed_epoch = epoch
                    with socket.socket() as probe:
                        probe.bind(('127.0.0.1',0)); port=probe.getsockname()[1]
                    runner = worker.parent/'local_vision/runner.py'
                    model = subprocess.Popen([sys.executable,'-B',str(runner),'serve','--port',str(port)],
                                             close_fds=True, start_new_session=True)
                    deadline = time.monotonic()+25
                if engine.running and phase == 'AGENT_DRIVING':
                    managed_epoch = epoch
                if model is not None and child is None:
                    if phase != 'AGENT_DRIVING':
                        stop_children()
                    elif time.monotonic() >= deadline:
                        raise OSError('model unavailable')
                    elif model_ready(model.pid,port) and not quitting and os.getppid() == parent:
                        child = spawn_authorized([sys.executable,'-B','-E','-S',str(worker),
                            '--socket',str(path),'--supervisor-pid',str(parent),
                            '--audit-dir',str(path.parent/'agent-audit'),'--model-pid',str(model.pid),
                            '--endpoint','http://127.0.0.1:%d/v1/chat/completions'%port,
                            '--model','desktop-vision'], capability)
            except (OSError, subprocess.SubprocessError):
                stop_children()
                failed_epoch = managed_epoch  # Do not park a new task because an old child failed.
                if phase == 'AGENT_DRIVING' and epoch == failed_epoch:
                    try:
                        control.request('handoff', epoch=epoch, reason='Local worker unavailable.',
                                        user_instruction='Inspect the Mac before continuing.',
                                        resume_plan='Recheck the screen after a fresh handback.')
                    except (OSError, ValueError, TypeError, RecursionError):
                        pass  # No resend if the acknowledgement was lost.
            time.sleep(.3)
    finally:
        stop_children()
    return 0


class CompanionRuntime:
    def __init__(self, project, *, bundle=None, opener='/usr/bin/open', socket_path=SOCKET):
        self.project = Path(project).resolve(); self.bundle = bundle or BUNDLE
        self.executable = bundle_executable(self.bundle)
        self.opener = opener; self.worker = None
        self.ui = None
        self.socket_path = Path(socket_path)

    def owns_companion(self, pid):
        child = self.ui
        return child is not None and child.pid == pid and child.poll() is None

    def worker_environment(self):
        # Do not share Telegram, model API, proxy or session variables from the gateway.
        env = {'HOME':str(Path.home()),'PATH':'/usr/bin:/bin:/usr/sbin:/sbin','PYTHONDONTWRITEBYTECODE':'1'}
        if os.environ.get('TMPDIR'):
            env['TMPDIR'] = os.environ['TMPDIR']
        return env

    def show(self):
        if not valid_bundle(self.bundle):
            return False
        try:
            result = subprocess.run([self.opener,'-g','-a',str(self.bundle)],
                                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                    env=self.worker_environment(),timeout=5,check=False)
            return result.returncode == 0
        except (OSError,subprocess.TimeoutExpired):
            return False

    def start(self, capability):
        if self.worker is not None and self.worker.poll() is None:
            return True
        worker = self.project/'agent_worker.py'
        if not worker.is_file() or self.executable is None or type(capability) is not bytes or len(capability) != 32:
            return False  # human-only phone session can still function
        try:
            options = dict(cwd=str(self.project),env=self.worker_environment(),stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            # Launch the managed UI directly, not by name via Launch Services. Only this
            # live child may act as the companion; another copy cannot grant itself access.
            if self.ui is None or self.ui.poll() is not None:
                self.ui = subprocess.Popen([str(self.executable)], close_fds=True, **options)
            self.worker = spawn_authorized([sys.executable,'-B','-E','-S',__file__,'--guard',str(os.getpid()),
                                            str(worker),str(self.socket_path)], capability, **options)
            return True
        except (OSError, ValueError):
            self.close()
            return False

    def close(self):
        child,self.worker = self.worker,None
        ui,self.ui = self.ui,None
        try:
            reap(child, timeout=18)
        finally:
            reap(ui)


def start_managed_supervision(resources, project, path, model_factory, *, bundle=None):
    from supervisor import LocalAuthority
    runtime = CompanionRuntime(project, bundle=bundle, socket_path=path)
    capability = secrets.token_bytes(32)
    resources.enter_context(LocalAuthority(None, path, runtime.executable, model_factory=model_factory,
                            agent_capability=capability, companion_pid_ok=runtime.owns_companion))
    resources.callback(runtime.close)
    runtime.start(capability)
    return runtime


def guard_main(argv):
    from agent_worker import read_capability
    if len(argv) != 6 or argv[0] != '--guard' or argv[4] != '--capability-fd':
        return 2
    try:
        return guarded_worker(int(argv[1]), Path(argv[2]), Path(argv[3]), read_capability(int(argv[5])))
    except (OSError, ValueError):
        return 1


if __name__ == '__main__':
    sys.exit(guard_main(sys.argv[1:]))
