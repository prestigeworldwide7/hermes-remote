"""Bridge the panel's ownership state to the Hermes agent's own desktop lease.

Why this exists
---------------
The agent that actually drives this Mac from Telegram is Hermes' built-in
``computer_use`` tool (and its browser tools). Those tools do NOT read this
project's ``.handoff-state.json``. They consult one thing only: the Bot Desktop
lease at ``~/.hermes/bot-desktop/lease.json``. While a human holds that lease,
every agent screen action -- screenshots included -- is refused.

Before this module, "Take over" on the phone changed the panel's own state but
left the Hermes lease with the agent. The agent could keep capturing the screen
(and therefore see whatever the owner typed) and keep clicking while the owner
believed they had exclusive control.

Design
------
* The lease is changed with Hermes' OWN implementation (``tools.bot_desktop.lease``)
  run in Hermes' own interpreter, so file format, fcntl locking and epoch
  semantics can never drift from what ``computer_use`` checks.
* ``acquire`` is synchronous: the takeover is not acknowledged to the phone
  until the agent is fenced (or the fence is known to have failed).
* ``release`` is scoped to this panel's viewer id, so it never yanks control
  from a different human viewer (e.g. the Hermes desktop app).
* Failures never raise into the HTTP handler; they return False so the panel
  can tell the owner the agent could NOT be paused.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

HERMES_HOME = Path(os.environ.get("HERMES_REMOTE_HERMES_HOME", Path.home() / ".hermes"))
HERMES_SRC = HERMES_HOME / "hermes-agent"
VIEWER_ID = "desktop-remote-panel"

_SCRIPT = r"""
import json, sys
from tools.bot_desktop import lease
op, viewer, reason = sys.argv[1], sys.argv[2], sys.argv[3]
if op == 'acquire':
    l = lease.acquire(viewer, reason=reason)
elif op == 'release':
    l = lease.release(viewer)
else:
    l = lease.get()
print(json.dumps({'holder': l.holder, 'mine': l.viewer_id == viewer, 'epoch': l.epoch}))
"""


def _python(home: Path = HERMES_HOME) -> Path | None:
    tools = home / "tools"
    try:
        found = sorted(tools.glob("python-3*/bin/python3"))
    except OSError:
        return None
    return found[-1] if found else None


class AgentLease:
    """Pause/resume the Hermes agent's desktop access. Never raises."""

    def __init__(self, timeout: float = 5.0, *, home: Path = HERMES_HOME,
                 src: Path | None = None, python: Path | None = None):
        # `home` is whose lease is changed; `src`/`python` locate Hermes' code.
        # Tests point `home` at a temporary directory and reuse the real code.
        self.timeout = timeout
        self.home = Path(home)
        self.src = Path(src) if src else HERMES_SRC
        self.python = Path(python) if python else _python()
        self.last_error = ""

    def _run(self, op: str, reason: str = "") -> dict | None:
        py = self.python
        if py is None or not self.src.is_dir():
            self.last_error = "hermes runtime not found"
            return None
        env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin",
               "HERMES_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            out = subprocess.run([str(py), "-c", _SCRIPT, op, VIEWER_ID, reason[:200]],
                                 cwd=self.src, env=env, capture_output=True, text=True,
                                 timeout=self.timeout, stdin=subprocess.DEVNULL)
            if out.returncode != 0:
                self.last_error = "lease helper failed"
                return None
            return json.loads(out.stdout.strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            self.last_error = "lease helper failed"
            return None

    def pause_agent(self, reason: str = "") -> bool:
        """The human takes the desktop. True only if the lease is now ours."""
        r = self._run("acquire", reason or "The owner is controlling the Mac from their phone.")
        return bool(r and r.get("holder") == "human" and r.get("mine"))

    def resume_agent(self) -> bool:
        """Hand the desktop back. True if the agent now holds (or already held) it."""
        r = self._run("release")
        return bool(r and (r.get("holder") == "agent" or not r.get("mine")))

    def status(self) -> dict | None:
        return self._run("get")
