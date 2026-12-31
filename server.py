#!/usr/bin/env python3
"""
Hermes Remote — a browser-based remote control panel for this Mac.

Architecture
------------
    phone browser  ──HTTPS──▶  Tailscale Serve route  ──▶  local server (127.0.0.1:8799)
                                                                  │
                                                                  ├── frame feed: cua-driver get_desktop_state (PNG → JPEG)
                                                                  └── input:       cua-driver desktop-scope click / type / key

The panel lets the owner see and drive the Mac from his phone, and — critically —
type his own login password directly into the macOS login window. The password
never passes through the agent, the chat transcript, or any log.

Security model
--------------
* Bind is 127.0.0.1 only; the public face is the Tailscale Serve route.
* The local issuer uses a per-run master; phones redeem a one-use invitation.
* The session cookie is HttpOnly + SameSite=Strict.
* Keystrokes are never written to disk. The request log records action types
  and byte counts only, never content.
* A hard idle timeout and an absolute lifetime tear the session down.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import hashlib
import http.cookies
import ipaddress
import io
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import tempfile
import time
import uuid
from contextlib import ExitStack
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import identity, write_private
from supervisor import Supervisor, Refusal, LocalAuthority, DEFAULT_SOCKET
from consent import ConsentProbe  # noqa: E402
from viewport import Viewport  # noqa: E402

DRIVER = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"
APP_DIR = Path(__file__).resolve().parent
INDEX_HTML = APP_DIR / "index.html"
DEFAULT_CONTROL = APP_DIR / ".handoff-state.json"


# --------------------------------------------------------------------------
# cua-driver MCP client
# --------------------------------------------------------------------------
class DriverError(RuntimeError):
    pass


class CuaDriver:
    """Persistent MCP stdio client for cua-driver."""

    def __init__(self, driver_path: str = DRIVER):
        self.driver_path = driver_path
        self.proc: subprocess.Popen | None = None
        self._id = 0
        self._lock = threading.RLock()
        self.session = f"remote-{uuid.uuid4().hex[:8]}"

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                return
            self.proc = subprocess.Popen(
                [self.driver_path, "mcp", "--no-overlay"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
            )
            self._request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "hermes-remote", "version": "1"},
            })
            self._notify("notifications/initialized", {})

    def stop(self) -> None:
        with self._lock:
            if self.proc:
                try:
                    self.proc.stdin.close()
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                self.proc = None

    # -- protocol ----------------------------------------------------------
    def _write(self, msg: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _notify(self, method: str, params: dict) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    REQUEST_TIMEOUT = 20.0

    def _request(self, method: str, params: dict) -> dict:
        # readline() on the MCP pipe has no deadline. Bound both the write and
        # read, capturing this child only; an uncertain input is never replayed.
        assert self.proc
        timer = threading.Timer(self.REQUEST_TIMEOUT, self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            return self._exchange(method, params)
        finally:
            timer.cancel()
            timer.join()

    def _exchange(self, method: str, params: dict) -> dict:
        self._id += 1
        want = self._id
        self._write({"jsonrpc": "2.0", "id": want, "method": method, "params": params})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise DriverError("cua-driver closed stdout")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == want:
                if "error" in msg:
                    raise DriverError(str(msg["error"]))
                return msg.get("result", {})

    def call(self, tool: str, args: dict) -> dict:
        """Invoke an MCP tool. Returns structuredContent plus raw content blocks.

        Every call carries the same `session` label. The driver keeps a
        per-session capture generation, and a click is only accepted against
        a capture from its own session — mixing sessions is what produces
        `capture_generation_mismatch`.
        """
        args = dict(args)
        args.setdefault("session", self.session)
        with self._lock:
            # A lost reply does not mean an input was not delivered. Replay
            # only known read operations, never clicks, keys or typed secrets.
            attempts = 2 if tool in ("get_desktop_state", "get_window_state", "list_windows") else 1
            for attempt in range(1, attempts + 1):
                try:
                    self.start()
                    result = self._request("tools/call", {"name": tool, "arguments": args})
                    break
                except (DriverError, OSError) as exc:
                    self.stop()
                    if attempt == attempts:
                        raise DriverError(f"{tool} failed") from exc
        out = dict(result.get("structuredContent") or {})
        content = result.get("content") or []
        if result.get("isError"):
            out["isError"] = True
        out["_content"] = content
        return out

    # -- helpers -----------------------------------------------------------
    def desktop_frame(self, max_dim: int = 1000) -> tuple[bytes, str, int, int]:
        """Return (png_bytes, capture_id, width, height) for the current screen."""
        sc = self.call("get_desktop_state", {
            "max_image_dimension": max_dim,
            "session": self.session,
        })
        for block in sc.get("_content", []):
            if block.get("type") == "image":
                data = block.get("data")
                if data:
                    png = base64.b64decode(data)
                    # A sleeping display yields an all-black frame. If that
                    # happens, nudge the display awake and re-capture once:
                    # the operator is looking at a black rectangle and has no
                    # way to know the Mac is merely asleep.
                    if _is_black_png(png):
                        wake_display()
                        time.sleep(1.5)
                        sc = self.call("get_desktop_state", {
                            "max_image_dimension": max_dim,
                            "session": self.session,
                        })
                        for retry in sc.get("_content", []):
                            if retry.get("type") == "image" and retry.get("data"):
                                png = base64.b64decode(retry["data"])
                                break
                    return (png,
                            sc.get("capture_id", ""),
                            int(sc.get("screenshot_width") or 0),
                            int(sc.get("screenshot_height") or 0))
        raise DriverError("no image in get_desktop_state response")


# --------------------------------------------------------------------------
# Image helpers — pure stdlib PNG/JPEG handling is not available, so we lean
# on the system tools that are already present and TCC-approved.
# --------------------------------------------------------------------------
_BLANK_PNG_MAX_BYTES = 64_000

# The open panel asks for a frame about twice a second. After this long without a
# request the phone is treated as gone and the Mac's control bar takes clicks again.
PHONE_ATTACHED_SECONDS = 20.0

# Every action /input can dispatch. Used to name a failed action in the log
# without ever echoing a client-supplied string.
INPUT_ACTIONS = frozenset(("click", "click_at", "double_click", "scroll", "drag",
                           "type_into_focused", "type", "key", "hotkey"))


def _frame_digest(data: bytes) -> str:
    """Short content tag for a frame. Not a secret and not a security boundary:
    it only lets a viewer that already holds the frame say "I have this one"."""
    return hashlib.blake2s(data, digest_size=8).hexdigest()


def _have(parsed) -> str:
    """The frame tag a viewer says it already shows; '' unless well-formed."""
    value = (parse_qs(parsed.query).get("have") or [""])[0]
    return value if re.fullmatch(r"[0-9a-f]{16}", value) else ""


def _is_black_png(png_bytes: bytes, threshold: int = 6) -> bool:
    """True when a PNG is (essentially) a solid black rectangle.

    A sleeping display captures as pure black, which looks identical to a
    blank desktop. Sampling a few pixels is enough to tell them apart, and
    it avoids decoding the whole image on every frame.
    """
    try:
        import struct
        import zlib
        if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
            return False
        # A blank frame compresses to a few kilobytes; a real desktop at this
        # size is hundreds. The row scan below is pure Python (~0.3 s, about
        # as long as the capture itself), so only run it when the file is
        # small enough that it could be blank.
        if len(png_bytes) > _BLANK_PNG_MAX_BYTES:
            return False
        pos, idat, w, h, bitdepth, colortype = 8, b"", 0, 0, 0, 0
        while pos < len(png_bytes):
            ln = struct.unpack(">I", png_bytes[pos:pos + 4])[0]
            typ = png_bytes[pos + 4:pos + 8]
            chunk = png_bytes[pos + 8:pos + 8 + ln]
            if typ == b"IHDR":
                w, h, bitdepth, colortype = struct.unpack(">IIBB", chunk[:10])
            elif typ == b"IDAT":
                idat += chunk
            elif typ == b"IEND":
                break
            pos += 12 + ln
        if not w or not h or bitdepth != 8:
            return False
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colortype, 3)
        raw = zlib.decompress(idat)
        stride = w * channels
        prev = bytearray(stride)
        i = 0
        total = 0
        samples = 0
        for row in range(h):
            filt = raw[i]; i += 1
            line = bytearray(raw[i:i + stride]); i += stride
            if filt == 1:
                for x in range(channels, stride):
                    line[x] = (line[x] + line[x - channels]) & 255
            elif filt == 2:
                for x in range(stride):
                    line[x] = (line[x] + prev[x]) & 255
            elif filt == 3:
                for x in range(stride):
                    a = line[x - channels] if x >= channels else 0
                    line[x] = (line[x] + ((a + prev[x]) >> 1)) & 255
            elif filt == 4:
                for x in range(stride):
                    a = line[x - channels] if x >= channels else 0
                    b = prev[x]
                    c = prev[x - channels] if x >= channels else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    line[x] = (line[x] + pr) & 255
            if row % 8 == 0:      # sample every 8th row: enough to spot black
                for x in range(0, stride, channels * 8):
                    total += line[x]
                    samples += 1
            prev = line
            if samples > 4000:
                break
        if not samples:
            return False
        return (total / samples) < threshold
    except Exception:
        return False


def wake_display() -> None:
    """Wake a sleeping display.

    `caffeinate -u` asserts user activity, which brings the display back
    without moving the pointer or typing anything.
    """
    try:
        subprocess.run(["/usr/bin/caffeinate", "-u"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10)
    except Exception:
        pass


def png_to_jpeg(png_bytes: bytes, max_dim: int, quality: int = 55) -> bytes:
    """Convert PNG to JPEG using macOS `sips` (no extra deps)."""
    with tempfile.TemporaryDirectory(prefix='remote-frame-') as tmp:
        src, dst = Path(tmp) / 'source.png', Path(tmp) / 'frame.jpg'
        src.write_bytes(png_bytes)
        subprocess.run(['sips', '-s', 'format', 'jpeg', '-s', 'formatOptions', str(quality),
                        '-Z', str(max_dim), str(src), '--out', str(dst)], check=True,
                       timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return dst.read_bytes()


# --------------------------------------------------------------------------
# Control state — the agent/human handoff.
#
# Grok's model: the agent works, hits a wall it cannot pass, hands the
# computer to the human, the human completes that ONE step, then tells the
# agent to continue. Credentials go through a masked Secure Form the agent
# never sees.
#
# This is the same loop. `mode` says who has the mouse right now:
#   agent           -> Hermes is driving; the panel shows the screen only
#   human          -> the owner is driving; Hermes must not touch the desktop
#   awaiting_human -> Hermes is blocked and has asked for a specific input;
#                     the panel shows a masked Secure Form for it
# --------------------------------------------------------------------------
class ControlState:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.state = {
            "mode": "agent",
            "prompt": "",
            "secure": False,
            "requested_at": 0.0,
            "completed": False,
            "resume_token": "",
            # Whether the Hermes agent's own desktop lease is fenced while the
            # human owns the Mac. None = no lease bridge configured (fixtures).
            "agent_paused": None,
            # None: follow `mode`. The supervisor sets it explicitly, because
            # its handed-back (PAUSED) phase keeps mode 'human' with nobody driving.
            "human_driving": None,
        }
        # Installed by main() in production: AgentLease. Every ownership
        # change goes through _commit_locked, so this is the single place
        # the Hermes agent is paused/resumed.
        self.lease = None

    @staticmethod
    def _human_driving(state: dict) -> bool:
        flag = state.get('human_driving')
        return state['mode'] != 'agent' if flag is None else bool(flag)

    def _sync_lease(self, new: dict) -> None:
        if self.lease is None:
            return
        human = self._human_driving(new)
        if human:
            reason = new.get('prompt') or 'The owner is controlling the Mac from their phone.'
            new['agent_paused'] = self.lease.pause_agent(reason)
            if not new['agent_paused']:
                audit('agent_lease', {'op': 'pause', 'ok': False})
        else:
            ok = self.lease.resume_agent()
            new['agent_paused'] = False
            if not ok:
                audit('agent_lease', {'op': 'resume', 'ok': False})

    def attach_lease(self, lease) -> None:
        """Bind the Hermes lease and bring it in line with the current owner."""
        with self.lock:
            self.lease = lease
            new = dict(self.state)
            self._sync_lease(new)
            self.state = new

    def release_lease(self) -> None:
        """Session teardown: the panel no longer holds the desktop."""
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.resume_agent()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or data.get("mode") not in ("agent", "human", "awaiting_human"):
                raise ValueError("invalid persisted owner")
            with self.lock:
                self.state['mode'] = ('agent' if data['mode'] == 'agent' and not data.get('resume_token') else 'human')
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            with self.lock:
                self.state.update(mode='human', resume_token='', prompt='', secure=False, completed=False)

    def get(self) -> dict:
        with self.lock:
            return dict(self.state)

    def _commit_locked(self, kw):
        new = {**self.state, **kw}
        write_private(self.path, json.dumps({'mode': 'agent' if new['mode'] == 'agent' else 'human'}))
        # Fence (or release) the real agent BEFORE the new owner is published,
        # so a takeover is never acknowledged while the agent can still act.
        if 'human_driving' not in kw and kw.get('mode') is not None:
            new['human_driving'] = None  # a plain mode change: follow the mode again
        if (self._human_driving(new) != self._human_driving(self.state)
                or (self._human_driving(new) and not new.get('agent_paused'))):
            self._sync_lease(new)
        self.state = new
        return dict(new)

    def set(self, **kw) -> dict:
        with self.lock:
            return self._commit_locked(kw)

    def request_human(self, prompt: str, secure: bool = True) -> dict:
        """Ask the human for input. The prompt is shown; the value never is."""
        return self.set(
            mode="awaiting_human", human_driving=True,
            prompt=prompt,
            secure=secure,
            requested_at=time.time(),
            completed=False,
            resume_token=secrets.token_urlsafe(16),
        )

    def complete(self, resume_token: str) -> bool:
        """Human finished their step. Returns True if the token matched."""
        with self.lock:
            if self.state.get("resume_token") and \
                    not secrets.compare_digest(str(resume_token), self.state["resume_token"]):
                return False
            self._commit_locked(dict(mode='agent', completed=True, prompt='', secure=False, resume_token=''))
        return True


# --------------------------------------------------------------------------
# Session state
# --------------------------------------------------------------------------
def audit(event: str, extra: dict | None = None) -> None:
    """Write a security-relevant event to the audit log."""
    meta = {"event": event}
    if extra:
        meta.update(extra)
    sys.stderr.write("[audit] %s\n" % json.dumps(meta))
    sys.stderr.flush()


# Roles that accept typed text. If the Mac's focused element is one of
# these, the phone must raise its own keyboard so the owner can type.
TEXT_ROLES = ("AXTextField", "AXSecureTextField", "AXTextArea",
              "AXComboBox", "AXSearchField")


def focused_text_state(driver: "CuaDriver", target=None) -> dict:
    """Report whether a text field currently holds keyboard focus on the Mac.

    Why this exists
    ---------------
    The panel's live view is an <img>, so tapping it never focuses an HTML
    input and iOS never raises the phone keyboard. The panel therefore has
    to KNOW whether the Mac's focused element accepts text, and focus its
    own input inside the tap gesture so iOS raises the keyboard.

    How it works
    ------------
    `get_window_state` with `since:"latest"` returns a `focused_element`
    string like '[4] AXTextField "UserPasswordTextField"'. We resolve the
    frontmost window, then read that diff to learn the focused element's
    role. The AX walk is cheap (11ms on the login window) and the window is
    resolved from list_windows, so this is safe to poll.

    Returns {"text_field": bool, "role": str, "secure": bool, "label": str}.
    On any failure it returns text_field=False rather than guessing — the
    panel then simply does not raise the keyboard.
    """
    empty = {"text_field": False, "role": "", "secure": False, "label": ""}
    try:
        # The lock screen lives in loginwindow, which list_windows only
        # reports when asked by pid. Resolve the frontmost window first,
        # then fall back to the login window.
        pid, window_id = target or _frontmost_window(driver)
        if pid is None:
            return empty
        state = driver.call("get_window_state", {
            "pid": pid, "window_id": window_id,
            "include_screenshot": False, "since": "latest",
        })
        focused = state.get("focused_element") or ""
        if not focused:
            return empty
        # '[4] AXTextField "UserPasswordTextField"' -> role + label
        m = re.search(r"\[(\d+)\]\s+(\w+)(?:\s+\"([^\"]*)\")?", focused)
        if not m:
            return empty
        role = m.group(2) or ""
        label = m.group(3) or ""
        is_text = role in TEXT_ROLES
        secure = ("Secure" in role) or ("Password" in label)
        return {"text_field": is_text, "role": role,
                "secure": secure, "label": label}
    except Exception:
        return empty


_LOGINWINDOW = {"pids": [], "at": 0.0}


def _loginwindow_pids() -> list:
    """loginwindow's pid only changes across a logout, so re-resolve it at
    most every 30s instead of spawning pgrep on every 900ms field poll."""
    now = time.monotonic()
    if _LOGINWINDOW["pids"] and now - _LOGINWINDOW["at"] < 30:
        return _LOGINWINDOW["pids"]
    try:
        out = subprocess.run(["pgrep", "-x", "loginwindow"],
                             capture_output=True, text=True, timeout=5)
        pids = [int(x) for x in out.stdout.split() if x.strip().isdigit()]
    except Exception:
        pids = []
    _LOGINWINDOW.update(pids=pids, at=now)
    return pids


def _login_window(driver: "CuaDriver"):
    """Resolve the macOS login (lock) window, if the screen is locked.

    The lock screen lives in loginwindow at a high window layer, and
    list_windows only reports layer-0 windows unless asked by pid. The
    app-name filter does not match it either, so the pid is found with
    pgrep and then queried directly.

    Returns (pid, window_id) or (None, None).
    """
    pids = _loginwindow_pids()
    for pid in pids:
        try:
            wins = driver.call("list_windows", {"pid": pid}).get("windows") or []
        except Exception:
            continue
        # The real login window is the one sized to the screen.
        for w in wins:
            b = w.get("bounds") or {}
            if w.get("is_on_screen") and b.get("width") and b.get("height") \
                    and b["width"] <= 4000 and b["height"] <= 4000:
                return w.get("pid"), w.get("window_id")
    return None, None


def _frontmost_window(driver: "CuaDriver"):
    """Resolve the (pid, window_id) of the window the user is looking at.

    The lock screen wins when it is up — that is the login screen, and it
    is the one that matters for typing a password. Otherwise the topmost
    ordinary on-screen window is used.

    Returns (pid, window_id) or (None, None).
    """
    # Lock screen first: it is a full-screen layer above everything else.
    # _login_window already returns only an on-screen, screen-sized window;
    # re-listing it here doubled the driver round trips on every poll.
    lp, lw = _login_window(driver)
    if lp is not None:
        return lp, lw

    try:
        wins = driver.call("list_windows", {}).get("windows") or []
    except Exception:
        wins = []
    normal = [w for w in wins
              if w.get("layer") == 0 and w.get("is_on_screen")
              and w.get("on_current_space") and w.get("pid")]
    if normal:
        normal.sort(key=lambda w: -(w.get("z_index") or 0))
        top = normal[0]
        return top.get("pid"), top.get("window_id")
    return None, None


def text_field_rects(driver: "CuaDriver", target=None, timeout_ms: int = 1200) -> list:
    """Screen-point rectangles of the text fields in the frontmost window.

    The panel needs these to decide, synchronously inside the tap gesture,
    whether to raise the phone keyboard. iOS ignores a focus() performed
    after an await (WebKit 195884), so the decision cannot be made after a
    round trip — it has to be made from state the phone already has.

    AX frames are in absolute screen points (verified against the login
    window: the password field reports x=653,y=803,w=133,h=18, which
    matches the rendered screenshot).

    Returns a list of dicts: x, y, w, h, role, secure, label.
    """
    out: list = []
    try:
        pid, window_id = target or _frontmost_window(driver)
        if pid is None:
            return out
        state = driver.call("get_window_state", {
            "pid": pid, "window_id": window_id,
            "include_screenshot": False, "tree_format": "elements",
            "max_elements": 400, "timeout_ms": int(timeout_ms),
        })
        for el in state.get("elements") or []:
            role = el.get("role") or ""
            if role not in TEXT_ROLES:
                continue
            frame = el.get("frame") or {}
            try:
                x = float(frame.get("x")); y = float(frame.get("y"))
                w = float(frame.get("w")); h = float(frame.get("h"))
            except (TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            label = el.get("label") or ""
            out.append({
                "x": x, "y": y, "w": w, "h": h,
                "role": role,
                "secure": ("Secure" in role) or ("Password" in label),
                "label": label,
            })
    except Exception:
        return out
    return out


# Modifier keys a pointer action may hold: ⌘-tap adds to a selection, ⇧-tap extends it.
POINTER_MODIFIERS = frozenset(("cmd", "shift", "alt", "option", "ctrl"))


def pointer_modifiers(body: dict) -> list:
    """The keys held during a tap or drag, validated; [] when none are.

    Never forwards a client string the driver did not declare: an unknown key
    refuses the whole action rather than sending the click bare, because a
    plain click where a ⌘-click was meant replaces the selection.
    """
    held = body.get("modifier")
    if not held:
        return []
    if not isinstance(held, list) or len(held) > 8:
        raise DriverError("invalid modifier")
    out: list = []
    for key in held:
        if not isinstance(key, str) or key not in POINTER_MODIFIERS:
            raise DriverError("invalid modifier")
        if key not in out:
            out.append(key)
    return out


class FieldProbe:
    """Where the Mac's text fields are, read off the path that carries taps and frames.

    The phone polls this so a tap on a text field can raise its keyboard. The
    answer comes from walking the frontmost window's accessibility tree, which
    takes over a second on a busy Mac (measured: 1.3 s for an 18-element Notes
    window at load 25). Three rules keep that from costing the owner anything:

    * its own driver process. The control driver is one pipe: a walk on it
      made every tap and frame wait (measured at load ~25: a tap waited 2.8 s
      and a frame 6.5 s behind overlapping polls; 0.13 s and 0.47 s without).
    * one walk at a time. A poll that arrives during a walk waits for that
      walk's answer instead of queueing another behind it.
    * never during a permission-prompt press (`ax`, see consent.py): an
      accessibility read that overlaps the press can swallow it.
    """

    WALK_TIMEOUT_MS = 1200     # unchanged budget: off the control pipe it costs a tap nothing
    JOIN_SECONDS = 4.0

    def __init__(self, driver=None, ax=None, clock=time.monotonic):
        self.driver = driver if driver is not None else CuaDriver()
        self.ax = ax
        self._clock = clock
        self._cond = threading.Condition()
        self._walking = False
        self._round = 0
        self._fields: list = []
        self._at = clock()

    def _walk(self) -> list:
        scope = self.ax if self.ax is not None else contextlib.nullcontext()
        with scope:
            target = _frontmost_window(self.driver)
            return text_field_rects(self.driver, target, timeout_ms=self.WALK_TIMEOUT_MS)

    def read(self) -> dict:
        with self._cond:
            if self._walking:
                seen = self._round
                self._cond.wait_for(lambda: self._round != seen, timeout=self.JOIN_SECONDS)
                return self._answer()
            self._walking = True
        fields: list = []
        started = self._clock()
        try:
            fields = self._walk()
        except Exception:
            fields = []
        finally:
            with self._cond:
                self._fields, self._at = fields, started
                self._walking = False
                self._round += 1
                self._cond.notify_all()
        with self._cond:
            return self._answer()

    def _answer(self) -> dict:
        age = max(0.0, self._clock() - self._at)
        return {"fields": list(self._fields), "age_ms": int(age * 1000)}

    def stop(self) -> None:
        try:
            self.driver.stop()
        except Exception:
            pass


class Session:
    def __init__(self, token: str, idle_timeout: int, max_lifetime: int,
                 control_path: str = str(DEFAULT_CONTROL)):
        self.token = token
        self._panel_key = secrets.token_bytes(32)
        self._invite = None
        self._invite_lock = threading.Lock()
        self.idle_timeout = idle_timeout
        self.max_lifetime = max_lifetime
        self.started = time.time()
        self.last_activity = time.time()
        # When the phone panel last made an authenticated request (monotonic).
        self._phone_at = 0.0
        self.driver = CuaDriver()
        self.lock = threading.RLock()
        self.supervisor = None
        # Freshest capture the server has served, used to recover from a
        # browser holding a capture_id the driver has since retired.
        self.latest_capture = ""
        self.latest_frame = (0, 0)
        # Auth hardening: per-bucket failed attempts, and a lockout backoff.
        self.failures: dict[str, list[float]] = {}
        self.lockouts: dict[str, float] = {}
        self.max_failures = 10
        self.lockout_seconds = 300
        # The local agent talks to this server over loopback and must never be
        # locked out by internet noise, so its bucket gets a far larger
        # allowance. It still cannot be used to brute-force the token: the
        # token is 256 bits, and the agent authenticates successfully.
        self.agent_max_failures = 200
        # Agent/human handoff state, shared with the agent via a small file.
        self.control = ControlState(Path(control_path))
        self.control.load()
        # Native-resolution viewport capture (zoom + visible pointer).
        self.viewport = Viewport()
        # macOS consent prompts: detected so the phone can show them, and
        # decisions must be completed directly on the Mac (see consent.py).
        self.consent = ConsentProbe()
        # Text-field geometry for the phone keyboard: its own driver, so a slow
        # accessibility walk never delays a tap or a frame (see FieldProbe).
        self.fields = FieldProbe(ax=self.consent.press_window())
        # Installed by main(): performs the full teardown when the human
        # ends the session from the phone.
        self.on_end = None
        self.ending = threading.Event()

    def enable_supervision(self, *, capture=None, send=None):
        if capture is None:
            # No fallback to any unmasked HTTP/driver observation surface.
            def capture():
                from privacy_capture import capture as safe_capture
                return safe_capture()
        # A sanitized PNG is not a driver-issued click target. Don't offer click approval.
        dispatch = self._send_approved if send is None else send
        self.supervisor = Supervisor(self.control,self.lock,capture=capture,send={'key': dispatch, 'type': dispatch},
                                     audit=audit,ended=self.expired,phone=self.phone_attached)
        return self.supervisor

    def _send_approved(self, action):
        kind = action['kind']
        if kind not in ('type','key'):
            # Without a verified target, neither driver coordinates without a
            # capture_id nor a new *unmasked* capture is an acceptable substitute.
            raise DriverError('verified click target unavailable')
        args = {'scope':'desktop','delivery_mode':'foreground'}
        k = 'text' if kind == 'type' else 'key'
        result = self.driver.call('type_text' if kind == 'type' else 'press_key',{**args,k:action[k]})
        if result.get('refusal'):
            raise DriverError('protected target')
        Handler._check_input_result(result)

    def control_view(self):
        return self.supervisor.phone_control() if self.supervisor else self.control.get()

    def request_end(self) -> None:
        """Ask the whole session to end: server, tunnel, display-sleeper.

        The HTTP handler cannot tear the server down itself -- `shutdown()`
        blocks until serve_forever() returns, and serve_forever() is the
        thread that is trying to answer this request. So the teardown is
        handed to a helper thread, and the response is written first.

        `on_end` is installed by main(); it performs the real teardown
        (server shutdown + sidecar kill).
        """
        self.ending.set()
        cb = self.on_end
        if cb is None:
            return

        def _teardown() -> None:
            # Give the HTTP response time to reach the phone BEFORE the
            # server goes away. serve_forever() returning ends the
            # process, and the handler thread is a daemon -- so without
            # this delay the phone would see a dropped connection
            # instead of the "session ended" reply.
            time.sleep(0.35)
            cb()

        threading.Thread(target=_teardown, daemon=True).start()

    def panel_cookie(self) -> str:
        # Bound to both this process and the current (rotatable) bootstrap token.
        return hmac.digest(self._panel_key, self.token.encode(), 'sha256').hex()

    def invite(self):
        with self._invite_lock:
            ttl = min(90, int(self.remaining()))
            if ttl < 1 or self.expired():
                return None
            ticket = secrets.token_urlsafe(32)
            self._invite = (hmac.digest(self.token.encode(), ticket.encode(), 'sha256'),
                            time.monotonic() + ttl, time.time() + ttl)
            return {'ticket': ticket, 'expires_in': ttl}

    def redeem(self, ticket):
        with self.lock, self._invite_lock:
            if (not isinstance(ticket, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket)
                    or not self._invite or self.expired()):
                return None
            digest, until, wall_until = self._invite
            # A suspended Mac must not extend a ticket's wall-clock lifetime.
            if time.monotonic() >= until or time.time() >= wall_until:
                self._invite = None
                return None
            if not hmac.compare_digest(
                    digest, hmac.digest(self.token.encode(), ticket.encode(), 'sha256')):
                return None
            self._invite = None
            self._panel_key = secrets.token_bytes(32)  # one paired browser at a time
            return self.panel_cookie()

    def touch(self) -> None:
        self.last_activity = time.time()

    def note_phone(self) -> None:
        self._phone_at = time.monotonic()

    def phone_attached(self) -> bool:
        """A phone is watching: its panel asks for the screen continuously while open."""
        return self._phone_at > 0 and time.monotonic() - self._phone_at < PHONE_ATTACHED_SECONDS

    def expired(self) -> bool:
        now = time.time()
        if self.ending.is_set() or now - self.started > self.max_lifetime:
            return True
        return now - self.last_activity > self.idle_timeout

    def remaining(self) -> float:
        return max(0.0, self.max_lifetime - (time.time() - self.started))

    # -- auth throttling --------------------------------------------------
    def note_failure(self, key: str) -> None:
        now = time.time()
        hits = [t for t in self.failures.get(key, []) if now - t < 600]
        hits.append(now)
        self.failures[key] = hits
        limit = self.agent_max_failures if key == "agent" else self.max_failures
        if len(hits) >= limit:
            self.lockouts[key] = now + self.lockout_seconds
            self.failures[key] = []
            audit("lockout", {"bucket": key, "seconds": self.lockout_seconds})

    def note_success(self, key: str) -> None:
        self.failures.pop(key, None)

    def locked_out(self, key: str) -> bool:
        until = self.lockouts.get(key, 0)
        if until and time.time() < until:
            return True
        if until:
            self.lockouts.pop(key, None)
        return False


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "HermesRemote/1.0"
    sys_version = ""               # do not advertise the Python version
    session: Session = None          # injected by make_server
    verbose: bool = False
    # A socket read timeout, so a half-open connection cannot pin a thread
    # forever (an unauthenticated caller could otherwise open many and
    # exhaust the server's threads through the tunnel).
    timeout = 30

    # -- plumbing ----------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:
        # NOTE: this used to test `Handler.verbose` — the BASE class
        # attribute, which is always False — while `make_server` sets
        # `verbose` on a SUBCLASS. The effect was that access logging was
        # silently dead. Silently dead is load-bearing here: an access log
        # records the full request line, and the request line carries the
        # session token in the query string.
        #
        # So logging is enabled deliberately, and the query string is
        # stripped on the way out. Attribution (which client, what path)
        # survives; the credential does not.
        if not self.verbose:
            return
        if args:
            args = tuple(self._redact(a) for a in args)
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @staticmethod
    def _redact(value):
        """Strip a query string from a logged request line."""
        if not isinstance(value, str):
            return value
        if "?" not in value:
            return value
        # '"GET /frame.jpg?t=SECRET HTTP/1.1"' -> '"GET /frame.jpg?<redacted> HTTP/1.1"'
        # Keep method and path (needed to diagnose a session); drop only the
        # query string, which can carry the credential.
        head, _, tail = value.partition("?")
        return head + "?<redacted>" + (" " + tail.split(" ", 1)[1] if " " in tail else "")

    def _log_action(self, kind: str, extra: dict | None = None) -> None:
        """Record an action. Never log key/typing content — only sizes."""
        if not self.verbose:
            return
        meta = {"kind": kind, "ip": self._client_ip()}
        if extra:
            meta.update(extra)
        sys.stderr.write("[action] %s\n" % json.dumps(meta))
        sys.stderr.flush()

    def _client_ip(self) -> str:
        """Best-effort client IP for the AUDIT LOG only.

        `CF-Connecting-IP` is set by Cloudflare's edge and is the best
        attribution for a request that arrived through the tunnel.
        `X-Forwarded-For` is consulted only when the tunnel is absent, and
        even then only its LAST hop is used — a client can prepend arbitrary
        values to XFF, so the rightmost entry is the one the nearest trusted
        proxy actually observed.

        This value is NOT used for lockout bucketing: a local caller fully
        controls these headers and could mint unlimited buckets. See
        `_lockout_key()`.
        """
        cf = self.headers.get("CF-Connecting-IP", "")
        if cf and not self.headers.get("Tailscale-User-Login"):
            return cf.strip()
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            hops = [h.strip() for h in fwd.split(",") if h.strip()]
            if hops:
                return hops[-1]
        return self.client_address[0] if self.client_address else "unknown"

    def _lockout_key(self) -> str:
        """The bucket key for failed-attempt throttling.

        The key must be something the caller CANNOT rotate, or the throttle
        is decorative: an attacker who mints a fresh bucket per request can
        try the token forever.

        `CF-Connecting-IP` qualifies. Cloudflare's edge OVERWRITES it with
        the real client IP, so a caller sending their own value through the
        tunnel gets it replaced (verified: a spoofed `203.0.113.99` came
        through as the genuine client IP). Through the tunnel every request
        therefore lands in the bucket of the actual caller.

        The rightmost `X-Forwarded-For` entry is the next best thing: it is
        the one the nearest trusted proxy appended. The LEFTMOST entries are
        attacker-controlled and must never be used.

        Two buckets, deliberately separate:

        * `agent:` — a direct loopback caller with no proxy headers. This is
          the local agent (handoff.py). It must never be locked out by
          internet noise, so it gets its own bucket and its own generous
          allowance.
        * `ip:<addr>` — everyone else, keyed on the edge-supplied address.

        Note the subtlety: through the tunnel, requests arrive from
        127.0.0.1, so the peer address alone would put EVERY remote caller
        in one shared bucket. Ten bad requests from anyone would then lock
        out the legitimate phone user for five minutes, repeatably — a
        remote DoS. The edge-supplied IP is what separates them.
        """
        if self._is_direct_local():
            return "agent"
        cf = self.headers.get("CF-Connecting-IP", "")
        if cf and not self.headers.get("Tailscale-User-Login"):
            return "ip:" + cf.strip()
        fwd = self.headers.get("X-Forwarded-For", "")
        if fwd:
            hops = [h.strip() for h in fwd.split(",") if h.strip()]
            if hops:
                return "ip:" + hops[-1]
        return "ip:" + (self.client_address[0] if self.client_address else "unknown")

    def _is_direct_local(self) -> bool:
        """True for a direct loopback caller that is not behind a proxy.

        A request arriving on the loopback socket with no proxy headers is
        the local agent talking straight to the server. Once ANY proxy
        header is present the request came through the tunnel, even if the
        peer address is also 127.0.0.1 — which is exactly what a tunnel
        request looks like.
        """
        if not self.client_address:
            return False
        try:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return False
        except ValueError:
            return False
        host = self.headers.get('Host', '').lower()
        local_hosts = ('localhost', '127.0.0.1', '[::1]')
        if not any(host in (h, f'{h}:{self.server.server_port}') for h in local_hosts):
            return False
        return not any(h in self.headers for h in
                       ('CF-Connecting-IP', 'X-Forwarded-For', 'Forwarded', 'X-Forwarded-Proto', 'X-Forwarded-Host', 'CF-Ray'))

    def _is_tls(self) -> bool:
        """True when the client reached us over TLS.

        Both supported edges terminate TLS and forward plain HTTP to this
        loopback socket, setting `X-Forwarded-Proto: https`. A local caller
        could forge that header, so it only counts when the request also
        carries a marker the edge itself sets and overwrites:

        * Cloudflare sets `CF-Connecting-IP`.
        * Tailscale Serve sets `Tailscale-User-Login`.

        The consequence of being wrong here is small: the cookie gains a
        Secure flag and the browser refuses to send it back over plain http.
        """
        if not (self.headers.get("CF-Connecting-IP", "")
                or self.headers.get("Tailscale-User-Login", "")):
            return False
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return proto == "https"

    def _actor(self, query: dict) -> str | None:
        cookie = http.cookies.SimpleCookie()
        raw = self.headers.get("Cookie", "")
        try:
            cookie.load(raw)
        except http.cookies.CookieError:
            cookie = http.cookies.SimpleCookie()
        if "sess" in cookie:
            value = cookie["sess"].value
            if value.isascii() and secrets.compare_digest(value, self.session.panel_cookie()):
                self.session.note_phone()
                return "human"
        vals = query.get("t", [])
        if self._is_direct_local() and len(vals) == 1 and vals[0].isascii() and secrets.compare_digest(vals[0], self.session.token):
            return "agent"
        return None

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        # The panel is a single self-contained page with one inline script.
        # Locking it down to 'self' means an injected <script src> or
        # <img onerror> pointing at an attacker's host cannot run or exfiltrate.
        #
        # `blob:` in img-src is REQUIRED, not optional: the panel fetches each
        # frame and paints it via URL.createObjectURL(blob). Without it the
        # browser refuses every frame and the panel shows "offline" with a
        # blank screen even though the bytes downloaded fine.
        script_policy = "'none'"
        if ctype.startswith('text/html'):
            # Only these trusted static assets contain script; no request data is substituted.
            script, = re.findall(b'<script>(.*?)</script>', body, re.S)
            digest = base64.b64encode(hashlib.sha256(script).digest()).decode('ascii')
            script_policy = f"'sha256-{digest}'"
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
            f"script-src {script_policy}; connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "font-src 'self' data:; media-src 'self' blob:; frame-ancestors 'none'",
        )
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _cookie_header(self, value):
        secure = '; Secure' if self._is_tls() else ''
        return (f'sess={value}; Path=/; HttpOnly; SameSite=Strict{secure}; '
                f'Max-Age={int(self.session.remaining())}')

    def _json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload).encode(), "application/json")

    # -- routes ------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        ip = self._client_ip()
        key = self._lockout_key()

        if self.session.locked_out(key):
            audit("auth_blocked", {"ip": ip, "path": path})
            return self._json(HTTPStatus.TOO_MANY_REQUESTS,
                               {"error": "too many failed attempts; try again later"})

        if self.session.expired():
            return self._json(HTTPStatus.GONE, {"error": "session ended"})
        if path == "/open":
            return self._send(200, (APP_DIR / 'open.html').read_bytes(), 'text/html; charset=utf-8')
        actor = self._actor(query)
        if not actor:
            # Telegram checks this exact, credential-free request on every launch.
            if self.path == '/' and 'Cookie' not in self.headers and 'Authorization' not in self.headers:
                return self._json(HTTPStatus.UNAUTHORIZED, {'error': 'unauthorized'})
            self.session.note_failure(key)
            audit("auth_failed", {"ip": ip, "path": path})
            # Do NOT ship the panel HTML to an unauthenticated caller. The
            # page is the whole application surface; handing it to anyone who
            # finds the URL is free reconnaissance. A bare 401 tells them
            # nothing they could not learn from the status code.
            return self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})

        self.session.note_success(key)
        self.session.touch()

        if actor == 'agent' and path in ('/frame.jpg', '/view.jpg', '/fields', '/focus', '/consent'):
            if self.session.supervisor:
                return self._json(403, {'error':'use the private supervised channel'})
            # Serialize observation with the handoff so no previous capture is still
            # underway when the request for private human input is acknowledged.
            with self.session.lock:
                if self.session.control.get().get('mode') != 'agent':
                    return self._json(409, {'error': 'human has control'})
                return self._read_route(path, parsed)
        return self._read_route(path, parsed)

    def _screen_headers(self) -> dict:
        """Screen size in points and where the Mac's pointer is, for the phone's overlay.

        Best effort: a frame is still a frame without them.
        """
        out = {}
        try:
            vw = self.session.viewport
            sw, sh = float(vw.screen_w), float(vw.screen_h)
            if sw > 0 and sh > 0:
                out["X-Screen-W"], out["X-Screen-H"] = f"{sw:g}", f"{sh:g}"
        except Exception:
            pass
        try:
            pos = self.session.driver.call("get_cursor_position", {})
            x, y = float(pos["x"]), float(pos["y"])
            if math.isfinite(x) and math.isfinite(y):
                out["X-Cursor-X"], out["X-Cursor-Y"] = f"{x:g}", f"{y:g}"
        except Exception:
            pass
        return out

    def _read_route(self, path, parsed):
        if path in ("/", "/index.html"):
            body = INDEX_HTML.read_bytes()
            return self._send(HTTPStatus.OK, body, 'text/html; charset=utf-8')

        if path == "/frame.jpg":
            try:
                png, capture_id, w, h = self.session.driver.desktop_frame(1000)
            except Exception as exc:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            self.session.latest_capture = capture_id
            self.session.latest_frame = (w, h)
            headers = {
                "X-Capture-Id": capture_id,
                "X-Frame-Width": str(w),
                "X-Frame-Height": str(h),
                "X-Frame-Digest": _frame_digest(png),
            }
            headers.update(Handler._screen_headers(self))
            # The phone names the frame it is already showing. An unchanged
            # screen is answered without converting, sending or decoding an
            # image: the capture id stays fresh and the feed stays cheap.
            if _have(parsed) == headers["X-Frame-Digest"]:
                return self._send(HTTPStatus.NO_CONTENT, b"", "image/jpeg", headers)
            try:
                jpeg = png_to_jpeg(png, 1000)
            except Exception as exc:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
            return self._send(HTTPStatus.OK, jpeg, "image/jpeg", headers)

        if path == "/view.jpg":
            # Native-resolution viewport with the pointer drawn in.
            # Query: x,y,w,h in SCREEN POINTS (the space the user clicks in).
            try:
                q = parse_qs(parsed.query)
                vw = self.session.viewport

                def qnum(name: str, default: float) -> float:
                    try:
                        return float(q.get(name, [default])[0])
                    except (TypeError, ValueError):
                        return default

                rx = qnum("x", 0.0)
                ry = qnum("y", 0.0)
                rw = qnum("w", float(vw.screen_w))
                rh = qnum("h", float(vw.screen_h))
                # `ow` is the output width in pixels. It MUST be bounded: it
                # flows into `sips -Z N`, and an unbounded value asks sips to
                # upscale a 2880x1800 native capture to ~100000px wide —
                # roughly 25 GB of pixels — which would exhaust the Mac's
                # memory. Clamp to a sane multiple of the screen.
                out_w = int(max(64, min(4000, qnum("ow", 1000))))
                cursor = qnum("cursor", 1.0) != 0

                data, meta = vw.capture_region(rx, ry, rw, rh,
                                               out_width=out_w,
                                               with_cursor=cursor)
            except Exception as exc:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})

            import json as _json
            digest = _frame_digest(data)
            unchanged = _have(parsed) == digest
            pointer = {k: v for k, v in Handler._screen_headers(self).items() if k.startswith("X-Cursor-")}
            return self._send(HTTPStatus.NO_CONTENT if unchanged else HTTPStatus.OK,
                              b"" if unchanged else data, "image/jpeg", {
                **pointer,
                "X-Frame-Digest": digest,
                "X-Region-X": str(meta["region_x"]),
                "X-Region-Y": str(meta["region_y"]),
                "X-Region-W": str(meta["region_w"]),
                "X-Region-H": str(meta["region_h"]),
                "X-Screen-W": str(meta["screen_w"]),
                "X-Screen-H": str(meta["screen_h"]),
                "X-Scale": str(meta["scale"]),
            })

        if path == "/fields":
            # Where the Mac's text fields are.
            # The panel uses the rects to decide inside the tap gesture
            # whether to raise the phone keyboard.
            # Never on the control driver: see FieldProbe. `/focus` still
            # answers the focused element for a caller that needs it.
            return self._json(HTTPStatus.OK, {"ok": True, **self.session.fields.read()})

        if path == "/focus":
            # Does the Mac's focused element accept text? The panel uses this
            # to decide whether to raise the phone keyboard on a tap.
            return self._json(HTTPStatus.OK, {
                "ok": True,
                "focus": focused_text_state(self.session.driver),
            })

        if path == "/status":
            return self._json(HTTPStatus.OK, {
                "ok": True,
                "remaining_s": round(self.session.remaining()),
                "control": self.session.control_view(),
            })

        if path == "/consent":
            # What macOS is currently asking for, if anything. Readable by
            # both actors: the agent needs to KNOW a prompt is blocking
            # so it can hand the decision to the human, but it may not
            # answer it (see POST /consent).
            #
            # `available` says whether the consent feature can WORK at
            # all. The scripts reach macOS through System Events, which
            # needs the (osascript, System Events) automation grant; if
            # that grant is missing the calls hang instead of failing, so
            # the panel must be able to say "unavailable" rather than
            # silently show no prompt.
            consent = self.session.consent.detect()
            broken = isinstance(consent, dict) and consent.get("broken")
            if broken:
                consent = None
            return self._json(HTTPStatus.OK, {
                "ok": True,
                "consent": consent,
                "available": not broken,
            })

        if path == "/control":
            return self._json(HTTPStatus.OK, {
                "ok": True,
                "control": self.session.control_view(),
            })

        return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        ip = self._client_ip()
        key = self._lockout_key()

        if self.session.locked_out(key):
            audit("auth_blocked", {"ip": ip, "path": path})
            return self._json(HTTPStatus.TOO_MANY_REQUESTS,
                               {"error": "too many failed attempts; try again later"})

        if self.session.expired():
            return self._json(HTTPStatus.GONE, {"error": "session ended"})
        if self.headers.get('Sec-Fetch-Site', '') in ('cross-site', 'same-site'):
            return self._json(403, {'error': 'same-origin request required'})
        exchange = path == '/redeem'
        actor = self._actor(query)
        if not actor and not exchange:
            self.session.note_failure(key)
            audit("auth_failed", {"ip": ip, "path": path})
            return self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})

        if exchange and not (self._is_tls() or self._is_direct_local()):
            return self._json(403, {'error': 'secure transport required'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length < 0:
                raise ValueError()
        except ValueError:
            return self._json(400, {'error': 'invalid body length'})
        if length > 64 * 1024:
            return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload too large"})
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except (ValueError, UnicodeError, RecursionError):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad json"})

        if not isinstance(body, dict):
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "expected an object"})

        if exchange:
            value = self.session.redeem(body.get('ticket'))
            if not value:
                self.session.note_failure(key)
                return self._json(401, {'error': 'invalid or expired invitation'})
            self.session.note_success(key)
            self.session.touch()
            return self._send(200, b'{"ok":true}', 'application/json',
                              {'Set-Cookie': self._cookie_header(value)})
        self.session.note_success(key)
        if self._actor(query) != actor:
            return self._json(401, {'error': 'session changed'})
        self.session.touch()
        if path == '/launch':
            if actor != 'agent' or not self._is_direct_local():
                return self._json(403, {'error': 'local issuer only'})
            invite = self.session.invite()
            return self._json(200, invite) if invite else self._json(410, {'error': 'session ending'})

        if path == "/input":
            if self.session.supervisor and actor == 'agent':
                return self._json(403, {'error':'supervised approval required'})
            # The public takeover URL is a bootstrap capability, not a remote
            # automation API. Only direct loopback requests may use agent input.
            if actor == "agent" and (not ipaddress.ip_address(self.client_address[0]).is_loopback
                                     or any(k in self.headers for k in
                                            ("CF-Connecting-IP", "X-Forwarded-For", "Forwarded"))):
                return self._json(HTTPStatus.FORBIDDEN, {"error": "agent input requires local access"})
            try:
                # /control takes the same lock; handoff cannot race dispatch.
                with self.session.lock:
                    if self.session.ending.is_set():
                        return self._json(410, {'error': 'session ended'})
                    if self._actor(query) != actor:
                        return self._json(401, {'error': 'session changed'})
                    control = self.session.control.get()
                    mode = control.get('mode')
                    if (actor == 'human' and self.session.control.lease is not None
                            and control.get('agent_paused') is not True):
                        return self._json(409, {'error': 'Agent pause not confirmed. Take control again before typing.'})
                    if self.session.supervisor and not self.session.supervisor.phone_input_allowed():
                        return self._json(409, {'error':'take control before sending input'})
                    allowed = ("agent",) if actor == "agent" else ("human", "awaiting_human")
                    if mode not in allowed:
                        return self._json(HTTPStatus.CONFLICT, {"error": "input owner mismatch", "mode": mode})
                    result = self._dispatch(body.get("action"), body)
                    refusal = self._consent_refusal(result)
                    if refusal is None:
                        self._check_input_result(result)
            except Exception as exc:
                # Driver/validation exceptions can echo keystrokes and secrets,
                # so their text is never logged or returned. Which kind of action
                # failed is not a secret, and without it a failure is undiagnosable.
                kind = body.get("action")
                self._log_action("input_failed", {"action": kind if kind in INPUT_ACTIONS else "other",
                                                  "error": type(exc).__name__})
                return self._json(HTTPStatus.BAD_GATEWAY, {"error": "desktop input failed"})
            if refusal is not None:
                audit('consent_prompt')
                # Carry the live prompt's own choices, so the phone can
                # REFUSE it remotely instead of being told to walk to the
                # Mac. Only the owner may learn what macOS is asking: the
                # agent gets the refusal and nothing else, and the cached
                # answer is read without probing the accessibility server.
                live = self.session.consent.cached() if actor == 'human' else None
                prompt = {'text': 'macOS requires a decision directly on the Mac.', 'buttons': []}
                if isinstance(live, dict) and live.get('buttons'):
                    prompt = {'text': live.get('text') or prompt['text'],
                              'buttons': live['buttons'], 'protected': bool(live.get('protected'))}
                return self._json(409, {'error': 'consent_prompt_required', 'consent': prompt})
            if body.get('action') in ('type', 'type_into_focused', 'key', 'hotkey'):
                return self._json(HTTPStatus.OK, {"ok": True})
            return self._json(HTTPStatus.OK, {"ok": True, "result": result})

        if path == "/control":
            if body.get('action') == 'end_session':
                return self._post_control(body, ip, actor)
            with self.session.lock:
                if self._actor(query) != actor:
                    return self._json(401, {'error': 'session changed'})
                if self.session.ending.is_set():
                    return self._json(410, {'error': 'session ended'})
                try:
                    return self._post_control(body, ip, actor)
                except OSError:
                    return self._json(503, {'error': 'ownership change could not be saved'})

        if path == '/consent':
            # The OWNER answers their own macOS permission prompt from the
            # phone. The agent never can: answering grants or refuses access
            # on the user's behalf.
            if actor != 'human':
                audit('consent_denied', {'actor': actor})
                return self._json(403, {'error': 'Only the human owner can answer macOS permission prompts.'})
            from consent import answer as answer_prompt
            with self.session.lock:
                if self.session.ending.is_set():
                    return self._json(410, {'error': 'session ended'})
                if self._actor(query) != actor:
                    return self._json(401, {'error': 'session changed'})
                if self.session.control.get().get('mode') not in ('human', 'awaiting_human'):
                    return self._json(409, {'error': 'take over before answering a permission prompt'})
                if self.session.supervisor and not self.session.supervisor.phone_input_allowed():
                    return self._json(409, {'error': 'take control before answering'})
                name = body.get('button')
                result = answer_prompt(self.session.consent, name, body.get('confirm') is True)
            audit('consent_answer', {'ip': ip, 'button': name if isinstance(name, str) else '',
                                     'ok': result.ok, 'reason': result.reason})
            if not result.ok:
                code = 428 if result.reason == 'confirmation required' else 409
                return self._json(code, {'error': result.reason})
            return self._json(200, {'ok': True, 'still_open': result.still_open})

        return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _post_control(self, body: dict, ip: str, actor: str = "human") -> None:
        # The human says "done, continue".
        action = body.get("action")
        if action == 'hand_back' and actor != 'human':
            return self._json(403, {'error': 'only the human can hand back'})
        if action in ('request_human', 'set_mode') and actor != 'agent':
            return self._json(403, {'error': 'agent action only'})
        if self.session.supervisor and action != 'end_session':
            if action not in ('take_over','hand_back','set_mode','request_human','pause'):
                return self._json(400, {'error':'unknown control action'})
            if action == 'pause' and actor != 'human':
                return self._json(403, {'error':'only the human can pause'})
            try:
                self.session.supervisor.legacy_control(actor,action,body)
            except Refusal as exc:
                audit('control',dict(ts=time.time(),action=action,result='denied'))
                return self._json(409, {'error':str(exc)})
            audit('control',dict(ts=time.time(),action=action,result='ok'))
            return self._json(200, {'ok':True,'control':self.session.control_view()})
        if action == "take_over":
            if self.session.control.get()['mode'] != 'awaiting_human':
                self.session.control.set(mode="human", completed=False)
            audit("control", {"ip": ip, "action": "take_over"})
            return self._json(HTTPStatus.OK, {"ok": True,
                                              "control": self.session.control.get()})
        if action == "hand_back":
            token = str(body.get("resume_token", ""))
            ok = self.session.control.complete(token)
            audit("control", {"ip": ip, "action": "hand_back", "accepted": ok})
            if not ok:
                return self._json(HTTPStatus.CONFLICT, {"error": "stale resume token"})
            return self._json(HTTPStatus.OK, {"ok": True,
                                              "control": self.session.control.get()})
        if action == "set_mode":
            mode = str(body.get("mode", "agent"))
            if mode not in ("agent", "human"):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad mode"})
            if mode == 'agent' and self.session.control.get()['mode'] != 'agent':
                return self._json(409, {'error': 'waiting for human handback'})
            self.session.control.set(mode=mode)
            audit("control", {"ip": ip, "action": "set_mode", "mode": mode})
            return self._json(HTTPStatus.OK, {"ok": True,
                                              "control": self.session.control.get()})
        if action == "end_session":
            # The human is done with the remote view entirely.
            #
            # "Done - continue" (hand_back) only gives the desktop back to
            # Hermes; the tunnel keeps publishing this Mac's screen and the
            # public URL keeps working until the idle timeout. Ending the
            # session must tear down the WHOLE group: the HTTP server, the
            # Tailscale Serve route, and the caffeinate that keeps the display
            # awake. Only the human may do this -- an agent that can end
            # the session can also end its own supervision.
            #
            # The response is sent BEFORE the teardown, because the
            # teardown stops this very server.
            if actor != "human":
                audit("end_session_denied", {"actor": actor})
                return self._json(HTTPStatus.FORBIDDEN,
                                  {"error": "only the human can end the session"})
            audit("control", {"ip": ip, "action": "end_session"})
            self.session.request_end()
            return self._json(HTTPStatus.OK, {"ok": True, "ending": True})

        if action == "request_human":
            # Hermes is blocked and asks for one specific input.
            ctrl = self.session.control.request_human(
                prompt=str(body.get("prompt", "")),
                secure=bool(body.get("secure", True)),
            )
            audit("control", {"ip": ip, "action": "request_human",
                              "secure": ctrl.get("secure")})
            return self._json(HTTPStatus.OK, {"ok": True, "control": ctrl})
        return self._json(HTTPStatus.BAD_REQUEST, {"error": "unknown control action"})

    # -- input dispatch ----------------------------------------------------
    #
    # Coordinate contract (verified against cua-driver 0.52.0):
    #   * WITH capture_id  -> x,y are pixels in THAT capture's image space.
    #                         This is what the browser sends, so it maps 1:1.
    #   * WITHOUT capture_id -> x,y are read as native display pixels and
    #                         divided by the scale factor, landing at half
    #                         the intended point on a Retina display.
    # Every pixel-based action therefore carries the capture_id of the frame
    # the user was actually looking at.
    @staticmethod
    def _check_input_result(result: dict) -> None:
        if (result.get("isError") or result.get("error") or result.get("code")
                or result.get("ok") is False or result.get("success") is False):
            raise DriverError("desktop input failed")

    def _consent_refusal(self, result: dict) -> dict | None:
        """Return the consent-prompt refusal, if that is what happened.

        The driver deliberately refuses to send input into a macOS
        consent dialog -- answering it grants or refuses access on the
        user's behalf, which is the user's call, not the agent's. That
        refusal used to be flattened into a generic "desktop input
        failed", so the phone said "Delivery not confirmed. Check the Mac
        before trying again" and the human had no way to act from the
        phone. Surfacing it lets the panel show the prompt and answer it.
        """
        refusal = result.get("refusal")
        if not isinstance(refusal, dict):
            return None
        if refusal.get("code") != "security_prompt_protected":
            return None
        return {"host": refusal.get("owner") or ""}

    def _dispatch(self, action: str, body: dict) -> dict:
        driver = self.session.driver
        # Delivery is foreground by default: the panel's whole purpose is
        # deliberate remote control, so briefly fronting the target is correct.
        delivery = body.get("delivery_mode", "foreground")
        scope = body.get("scope", "desktop")
        capture_id = body.get("capture_id") or ""

        def with_capture(args: dict) -> dict:
            if capture_id:
                args["capture_id"] = capture_id
            return args

        # Validated before anything is sent: a refused key never becomes a bare click.
        held = pointer_modifiers(body) if action in ("click", "click_at", "double_click", "drag") else []

        def with_held(args: dict) -> dict:
            if held:
                args["modifier"] = list(held)
            return args

        def call_pixel(tool: str, args: dict) -> dict:
            """Invoke a pixel-targeted action, recovering from a stale capture_id.

            The browser holds the capture_id of the frame the user was looking
            at. The driver retires old captures, so a click can arrive with an
            id it no longer knows. On that specific failure we take a fresh
            capture and retry with the new id: the frame geometry is identical,
            so the pixel coordinates still address the same screen location.
            """
            result = driver.call(tool, args)
            code = (result.get("code") or "")
            if code in ("capture_not_found", "capture_generation_mismatch") \
                    and args.get("capture_id"):
                try:
                    _, fresh, _, _ = driver.desktop_frame(1000)
                except Exception:
                    return result
                if fresh:
                    retry_args = dict(args)
                    retry_args["capture_id"] = fresh
                    self._log_action("capture_retry", {"tool": tool})
                    return driver.call(tool, retry_args)
            return result

        if action == "click":
            x, y = int(body["x"]), int(body["y"])
            args = with_capture({"scope": scope, "x": x, "y": y,
                                 "delivery_mode": delivery})
            if body.get("button"):
                args["button"] = body["button"]
            if body.get("count"):
                args["count"] = int(body["count"])
            with_held(args)
            self._log_action("click", {"x": x, "y": y, "button": body.get("button", "left"),
                                       "held": len(held)})
            return call_pixel("click", args)

        if action == "click_at":
            # Click at a SCREEN POINT, independent of any capture.
            #
            # The driver's desktop-scope coordinate space is ambiguous without
            # a capture_id: it has been observed both to divide by the Retina
            # scale factor AND to rescale by the last capture's dimensions.
            # So resolve the point deterministically instead — take a fresh
            # driver capture, map the screen point into that capture's pixel
            # space, and click with its capture_id (the one path verified
            # to be 1:1).
            sx, sy = float(body["x"]), float(body["y"])
            _, capture_id, fw, fh = driver.desktop_frame(1000)
            if not fw or not fh:
                raise DriverError("could not resolve screen geometry")
            vw = self.session.viewport
            # Screen points -> the driver's capture pixel space. The driver
            # capture covers the whole screen.
            fx = int(round(sx / vw.screen_w * fw))
            fy = int(round(sy / vw.screen_h * fh))
            args = {"scope": scope, "x": fx, "y": fy,
                    "delivery_mode": delivery, "capture_id": capture_id}
            if body.get("button"):
                args["button"] = body["button"]
            if body.get("count"):
                args["count"] = int(body["count"])
            with_held(args)
            self._log_action("click_at", {"screen_x": sx, "screen_y": sy,
                                          "frame_x": fx, "frame_y": fy, "held": len(held)})
            return driver.call("click", args)

        if action == "double_click":
            args = with_capture({"scope": scope, "x": int(body["x"]), "y": int(body["y"]),
                                 "count": 2, "delivery_mode": delivery})
            with_held(args)
            self._log_action("double_click")
            return call_pixel("click", args)

        if action == "scroll":
            # No capture_id here, unlike click: the driver's scroll does not
            # declare one, and its schema refuses undeclared arguments, so
            # forwarding the phone's capture_id failed every scroll outright.
            # x,y are in the pixel space of the current desktop capture, which
            # is always the 1000px frame the phone is looking at.
            direction = body.get("direction", "down")
            if direction not in ("up", "down", "left", "right"):
                raise DriverError("invalid scroll direction")
            args = {"scope": scope, "x": int(body["x"]), "y": int(body["y"]),
                    "direction": direction,
                    "amount": max(1, min(50, int(body.get("amount", 3)))),
                    "delivery_mode": delivery}
            self._log_action("scroll", {"direction": direction})
            return driver.call("scroll", args)

        if action == "type_into_focused":
            # Type into whatever the Mac currently has focused, WITHOUT
            # supplying an element token. The driver resolves the focused
            # element of the target pid itself, which is what makes this
            # work for the macOS login window's password field.
            #
            # This is the path the phone keyboard uses. It never accepts an
            # element token from the client: the client has no way to name
            # a Mac element, and letting it would let a caller aim secrets
            # at an arbitrary field.
            text = str(body.get("text", ""))
            if not text:
                return {"ok": True, "typed": 0}
            args = {"scope": scope, "text": text, "delivery_mode": delivery}
            if body.get("delay_ms") is not None:
                args["delay_ms"] = int(body["delay_ms"])
            # A secure field's value is a secret: log nothing about it at
            # all, not even the character count — the length is metadata
            # too. This path is used when the phone typed into the Mac's
            # PASSWORD field, so the caller sets secure accordingly.
            if body.get("secure"):
                self._log_action("type", {"secure": True})
            else:
                self._log_action("type", {"chars": len(text)})
            result = driver.call("type_text", args)
            self._check_input_result(result)
            return {"ok": True, "typed": len(text), "result": result}

        if action == "type":
            text = str(body.get("text", ""))
            args = {"scope": scope, "text": text, "delivery_mode": delivery}
            if body.get("delay_ms") is not None:
                args["delay_ms"] = int(body["delay_ms"])
            # A Secure Form value is a secret: log nothing about it at all,
            # not even the character count. A non-secure value logs only its
            # length — never the content.
            if body.get("secure"):
                self._log_action("type", {"secure": True})
            else:
                self._log_action("type", {"chars": len(text)})
            return driver.call("type_text", args)

        if action == "key":
            key = str(body.get("key", ""))
            args = {"scope": scope, "key": key, "delivery_mode": delivery}
            if body.get("modifiers"):
                args["modifiers"] = body["modifiers"]
            self._log_action("key")
            return driver.call("press_key", args)

        if action == "hotkey":
            keys = body.get("keys") or []
            args = {"scope": scope, "keys": keys, "delivery_mode": delivery}
            self._log_action("hotkey")
            return driver.call("hotkey", args)

        if action == "drag":
            # Like scroll, the driver's drag declares no capture_id.
            args = {"scope": scope,
                    "from_x": int(body["from_x"]), "from_y": int(body["from_y"]),
                    "to_x": int(body["to_x"]), "to_y": int(body["to_y"]),
                    "duration_ms": max(50, min(5000, int(body.get("duration_ms", 500)))),
                    "delivery_mode": delivery}
            with_held(args)
            self._log_action("drag")
            return driver.call("drag", args)

        raise DriverError(f"unknown action: {action}")


# --------------------------------------------------------------------------
# Server bootstrap
# --------------------------------------------------------------------------
def make_server(session: Session, host: str, port: int, verbose: bool) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"session": session, "verbose": verbose})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def _kill_sidecars(state_file: str | None = None) -> None:
    """Stop the tunnel and the display-sleeper that belong to this session.

    `start.py` records the pids it spawned in state.json. When the panel
    expires on its own, nothing else stops them: the Tailscale Serve route
    would keep its public hostname pointed at this Mac, and `caffeinate -d`
    would keep the display awake indefinitely. Both are exposure and both
    must die with the session.

    Only pids recorded in this session's state.json are touched, and only
    when the process is still the one we started (checked by command line).

    IMPORTANT: when no state file is given, this is a NO-OP. A bare
    `server.py` invocation did not spawn the sidecars, so it has no
    business tearing them down. Defaulting to the directory's state.json
    meant that ANY second instance of the server — a test run, a manual
    poke — killed the LIVE panel's tunnel on its way out. The state file
    must be passed explicitly to opt into the teardown.
    """
    if not state_file:
        return
    path = Path(state_file)
    try:
        st = json.loads(path.read_text())
    except Exception:
        return
    identities = st.get('identities', {})
    if st.get('pid') != os.getpid() or not isinstance(identities, dict):
        return
    for role in ('tunnel_pid', 'caffeinate_pid'):
        pid, expected = st.get(role), identities.get(role)
        if type(pid) is not int or not 1 < pid <= 2**31 - 1 or not expected:
            continue
        try:
            if identity(pid) == expected:
                os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue


def main() -> int:
    ap = argparse.ArgumentParser(description="Hermes Remote control panel")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--idle-timeout", type=int, default=3600,
                    help="seconds of inactivity before the session dies")
    ap.add_argument("--max-lifetime", type=int, default=28800,
                    help="absolute session lifetime in seconds")
    ap.add_argument("--token", default=None, help="session token (generated if omitted)")
    ap.add_argument("--token-file", default=None,
                    help="file to read the initial session token from "
                         "(preferred over --token: argv is visible to `ps`)")
    ap.add_argument("--print-token", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--rotate-token-file", default=None,
                    help="path to a file that, when written with a new token, "
                         "rotates the live session token without a restart")
    ap.add_argument("--control-file", default=str(DEFAULT_CONTROL),
                    help="shared file the agent uses to request a human handoff")
    ap.add_argument("--state-file", default=None,
                    help="state.json to read sidecar pids from when tearing down "
                         "(defaults to state.json next to this script)")
    ap.add_argument('--supervisor-socket',type=Path,help='private Unix socket (owned sessions only)')
    ap.add_argument('--companion-executable',type=Path,help='trusted native companion executable (fixture only)')
    args = ap.parse_args()
    owned = bool(args.state_file)
    production = owned and Path(args.state_file).name == 'state.json' and Path(args.state_file).parent.samefile(APP_DIR)
    if (args.supervisor_socket or args.companion_executable) and (not owned or production):
        ap.error('control plane overrides require an isolated owned fixture')
    if args.supervisor_socket and args.supervisor_socket.resolve() == DEFAULT_SOCKET.resolve():
        ap.error('fixture cannot use production socket')
    if owned and not production and args.control_file == str(DEFAULT_CONTROL):
        ap.error('isolated owned fixture requires a private --control-file')

    token = args.token
    if not token and args.token_file:
        try:
            token = Path(args.token_file).read_text().strip()
        except OSError:
            token = None
    if not token:
        token = secrets.token_urlsafe(32)
    session = Session(token, args.idle_timeout, args.max_lifetime, args.control_file)
    if production and os.environ.get('HERMES_REMOTE_AGENT_LEASE', '1') != '0':
        # Production only: tests and fixtures must never touch the real lease.
        from agent_lease import AgentLease
        session.control.attach_lease(AgentLease())

    if args.print_token:
        print(token, flush=True)

    verbose = args.verbose
    httpd = make_server(session, args.host, args.port, verbose)

    stop = threading.Event()

    def _stop_server() -> None:
        try:
            httpd.shutdown()
        except Exception:
            pass

    def shutdown(*_a):
        session.ending.set()
        stop.set()
        # `httpd.shutdown()` BLOCKS until serve_forever() returns. A signal
        # handler runs on the MAIN thread, and the main thread is inside
        # serve_forever() -- so calling shutdown() directly in the handler
        # waits for a loop that cannot resume until the handler returns. The
        # process then hangs on SIGTERM instead of exiting. Do the blocking
        # call on a helper thread and let the main thread return.
        threading.Thread(target=_stop_server, daemon=True).start()
        # The session is over: give the desktop back to the agent's lease so
        # it is never left blocked by a panel that no longer exists.
        try:
            session.control.release_lease()
        except Exception:
            pass
        # Tear the sidecars down HERE, not only in the `finally` block.
        # `stop.set()` above makes the watchdog exit immediately, and the
        # `finally` block only runs if serve_forever() actually returns —
        # which is exactly what the deadlock prevented. Doing it here makes
        # the teardown independent of how the server exits.
        _kill_sidecars(args.state_file)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    # The human can end the session from the phone ("End session"). That
    # must tear down the WHOLE group -- the HTTP server, the cloudflared
    # tunnel, and the caffeinate -- exactly like a SIGTERM does. Without
    # this, ending the session from the phone would leave the tunnel
    # publishing the Mac's screen with no server behind it.
    session.on_end = shutdown

    def watchdog():
        """Tear the session down when it goes idle or outlives its lifetime.

        A remote-control panel that outlives its welcome is a liability:
        an abandoned tunnel would keep exposing the Mac.

        The HTTP server is NOT the whole exposure. The Tailscale Serve route and
        the `caffeinate -d` that keeps the display awake are separate
        processes; if only the server stops, the tunnel keeps its public
        hostname pointed at 127.0.0.1:<port>, and the next thing to bind
        that port inherits an already-published URL. So the watchdog tears
        down the whole group.
        """
        while not stop.is_set():
            if session.expired():
                sys.stderr.write("hermes-remote: session expired\n")
                sys.stderr.flush()
                shutdown()
                _kill_sidecars(args.state_file)
                return
            stop.wait(5)

    threading.Thread(target=watchdog, daemon=True).start()

    rotate_path = args.rotate_token_file
    if rotate_path:
        def rotate_watch():
            """Allow the live token to be swapped without restarting.

            Write a new token into the file and every existing session is
            invalidated immediately — the way to kill a URL that leaked.
            """
            seen = None
            while not stop.is_set():
                try:
                    p = Path(rotate_path)
                    if p.exists():
                        new = p.read_text().strip()
                        if new and new != seen and new != session.token:
                            seen = new
                            session.token = new
                            sys.stderr.write("hermes-remote: token rotated\n")
                            sys.stderr.flush()
                except Exception:
                    pass
                stop.wait(2)
        threading.Thread(target=rotate_watch, daemon=True).start()

    try:
        with ExitStack() as resources:
            if owned:
                if production:
                    from companion_runtime import start_managed_supervision
                    runtime = start_managed_supervision(resources, APP_DIR, DEFAULT_SOCKET, session.enable_supervision)
                    if runtime.worker is None:
                        audit('companion_unavailable', {'ts':time.time(),'result':'human_only'})
                else:
                    peer = args.companion_executable
                    path = args.supervisor_socket
                    if path is None:
                        path = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix='hr')))/'ctl.sock'
                    # A fixture may explicitly nominate its launching companion executable.
                    fixture_parent = os.getppid()
                    resources.enter_context(LocalAuthority(None,path,peer,model_factory=session.enable_supervision,
                                            companion_pid_ok=lambda pid: pid == fixture_parent))
            httpd.serve_forever(poll_interval=0.5)
    finally:
        session.ending.set()
        stop.set()
        httpd.server_close()
        # Any exit path — expiry, SIGTERM, an unhandled error — must take the
        # tunnel and the display-sleeper down with it. Leaving them behind is
        # what kept a published hostname pointed at this Mac for hours.
        _kill_sidecars(args.state_file)
        try:
            session.control.release_lease()
        except Exception:
            pass
        try:
            session.driver.stop()
            session.fields.stop()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
