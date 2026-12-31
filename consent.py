"""Native macOS permission prompts: detect them, and let the OWNER answer from the phone.

The cua-driver refuses every input path into a consent dialog
(`security_prompt_protected`), so the only route is System Events pressing one
of the dialog's own buttons BY NAME. Guardrails (enforced here and in server.py):

* Only the human actor, while the human holds control (agent lease fenced).
* Only a button read from the LIVE dialog, re-read immediately before pressing.
* Allow-type buttons need an explicit confirmation from the phone.
* Tests never press a real button: they mock the osascript route.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIND_SCRIPT = HERE / "consent_find.applescript"
CLICK_SCRIPT = HERE / "consent_click.applescript"

# Hosts that can host a macOS consent prompt.
CONSENT_HOSTS = ("UserNotificationCenter", "CoreServicesUIAgent", "SecurityAgent")

# A consent dialog's buttons, by what they DO. Only these names may ever be
# pressed -- the panel never clicks anything it did not read out of the
# live dialog. Granting and refusing are different acts: a refusal can
# never hand a secret to anyone, so it needs no second confirmation.
_GRANT_RE = re.compile(r"^(Allow|OK)$", re.IGNORECASE)
_DENY_RE = re.compile(r"^(Deny|Don[’']?t Allow|Cancel|No|Not Now)$", re.IGNORECASE)

_MAX_TEXT = 2000

# The probe reads the accessibility tree, which contends with the
# cua-driver's own frame captures for the AX server. Under load a single
# probe has been measured at 40+ seconds. So the probe runs with a hard
# timeout, and the HTTP thread NEVER waits on it (see ConsentProbe).
_PROBE_TIMEOUT = 12.0


# Marker for "the AppleScript route itself is broken", as opposed to
# "there is no consent prompt". These are very different failures and
# must not look alike.
ROUTE_BROKEN = "__ROUTE_BROKEN__"


def _run_osascript(script: Path, *args: str, timeout: float = _PROBE_TIMEOUT) -> str:
    """Run an AppleScript file and return its stdout.

    The scripts talk to macOS through System Events, which is an
    AppleEvent -- so they need the (osascript, System Events) automation
    grant. That grant can be revoked at any time (`tccutil reset
    AppleEvents` does it for EVERY client at once), and when it is
    missing the call does not fail fast: it HANGS until the AppleEvent
    timeout, which is 120 seconds.

    So an empty result is reported as ROUTE_BROKEN rather than as "no
    prompt", and the panel can say the consent feature is unavailable
    instead of silently showing nothing.
    """
    try:
        proc = subprocess.run(
            ["osascript", str(script), *args],
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # The grant is missing or wedged: the call blocked until the
        # AppleEvent timeout.
        return ROUTE_BROKEN
    except (OSError, subprocess.SubprocessError):
        return ROUTE_BROKEN
    out = (proc.stdout or "").strip()
    return out if out else ROUTE_BROKEN


def _parse(text: str) -> dict | None:
    """Parse consent_find.applescript output.

    Format:
        HOST|<process>
        BTN|<index>|<name>|<x>|<y>|<w>|<h>
        TXT|<prompt text>

    Returns None for the negative markers ("NONE", "ATTACHING").
    """
    if text == ROUTE_BROKEN:
        return {"broken": True, "host": "", "buttons": [], "text": ""}
    if not text or text in ("NONE", "ATTACHING"):
        return None
    host = ""
    windows = 0
    buttons: list[dict] = []
    prompt = ""
    for line in text.splitlines():
        if line.startswith("HOST|"):
            parts = line[5:].split("|")
            host = parts[0].strip()
            if len(parts) > 1:
                try:
                    windows = int(parts[1])
                except ValueError:
                    windows = 0
        elif line.startswith("BTN|"):
            parts = line.split("|")
            if len(parts) < 3:
                continue
            try:
                idx = int(parts[1])
            except ValueError:
                continue
            buttons.append({
                "index": idx,
                "name": parts[2],
                "x": _num(parts[3]) if len(parts) > 3 else 0,
                "y": _num(parts[4]) if len(parts) > 4 else 0,
                "w": _num(parts[5]) if len(parts) > 5 else 0,
                "h": _num(parts[6]) if len(parts) > 6 else 0,
            })
        elif line.startswith("TXT|"):
            prompt = line[4:].strip()
    if not host or not buttons:
        return None
    # Only expose the buttons that are actually consent decisions.
    #
    # A protected prompt (a credential/keychain dialog) is REFUSE-ONLY from
    # the phone: granting it would move a secret decision, and the driver
    # cannot type into such a dialog anyway. Refusing is always safe to
    # offer, so the owner is never stranded behind a dialog he cannot
    # dismiss remotely.
    protected = (host == "SecurityAgent"
                 or bool(re.search(r"keychain|safe storage", prompt, re.IGNORECASE))
                 or any(b["name"].strip().lower() == "always allow" for b in buttons))
    exposed = []
    for b in buttons:
        name = b["name"].strip()
        if _DENY_RE.match(name):
            exposed.append(dict(b, kind="deny"))
        elif _GRANT_RE.match(name) and not protected:
            exposed.append(dict(b, kind="grant"))
    if not exposed and not protected:
        return None
    return {
        "host": host,
        "windows": windows,
        "buttons": exposed,
        "protected": protected,
        "text": " ".join(prompt.split())[:_MAX_TEXT],
    }


def _num(s: str) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


class ConsentProbe:
    """Detects a macOS consent prompt without ever blocking a request.

    Why this is not a simple call
    ---------------------------
    Reading the alert means reading the accessibility tree, and the AX
    server is CONTENDED: the panel captures a frame every 400ms, and a
    consent probe issued while frames are flowing has been measured at
    40+ seconds. A probe on the request thread therefore stalls the
    whole panel -- the frame feed included -- and the phone's poll
    times out, so the consent banner never appears.

    So the probe runs in a BACKGROUND thread that keeps a cached answer
    fresh, and `detect()` returns that cached answer immediately. The
    request thread never waits on the AX server.

    """

    CACHE_TTL = 2.0

    def __init__(self, ttl: float | None = None) -> None:
        self.ttl = self.CACHE_TTL if ttl is None else ttl
        self._cached: dict | None = None
        self._at = 0.0
        self._lock = threading.Lock()
        # Serializes access to the accessibility server. A read that runs
        # while a press is in flight can swallow the press: the alert is
        # mid-transaction and the action lands on nothing. Re-entrant, so
        # the verification read after a press may run inside the press
        # window.
        self._ax = threading.RLock()
        # True while a background probe is in flight, so overlapping
        # polls do not pile up osascript processes.
        self._probing = False

    def _probe(self) -> dict | None:
        """Do the real work: read the alert. May take seconds.

        The AppleScript reports "ATTACHING" when a consent host has
        windows but the accessibility tree cannot be read yet -- the AX
        client needs a moment to attach to a freshly raised alert. That
        case is retried here, briefly; every other negative is final.
        """
        with self._ax:
            raw = _run_osascript(FIND_SCRIPT)
            if raw == "ATTACHING":
                for _ in range(3):
                    time.sleep(0.5)
                    raw = _run_osascript(FIND_SCRIPT)
                    if raw != "ATTACHING":
                        break
            return _parse(raw)

    def press_window(self):
        """Hold the accessibility server for a press, with no probe running.

        The alert belongs to one macOS session: an accessibility read that
        overlaps the press can leave the action undelivered while still
        reporting success. The owner must not have to press twice because
        a background poll happened to be in flight.
        """
        return self._ax

    def route_ok(self) -> bool:
        """False when the AppleScript route itself is unavailable.

        The scripts reach macOS through System Events, which needs the
        (osascript, System Events) automation grant. If that grant is
        missing -- `tccutil reset AppleEvents` revokes it for EVERY
        client at once -- the calls hang for the full AppleEvent timeout
        and the consent feature goes silent. The panel reports this
        state instead of pretending there is simply no prompt.
        """
        with self._lock:
            cached = self._cached
        if isinstance(cached, dict) and cached.get("broken"):
            return False
        return True

    def _refresh_async(self) -> None:
        """Kick off a background probe if one is not already running."""
        with self._lock:
            if self._probing:
                return
            self._probing = True

        def _worker() -> None:
            try:
                found = self._probe()
                with self._lock:
                    self._cached = found
                    self._at = time.monotonic()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._probing = False

        threading.Thread(target=_worker, daemon=True).start()

    def detect(self, force: bool = False) -> dict | None:
        """Return the live consent prompt, or None when none is up.

        Never blocks: if the cached answer is stale, a background probe
        is started and the cached answer is returned as-is.
        """
        with self._lock:
            stale = (self._cached is None
                     or time.monotonic() - self._at >= self.ttl)
        if force or stale:
            self._refresh_async()
        with self._lock:
            return self._cached

    def cached(self) -> dict | None:
        """The last known answer, WITHOUT probing. Never touches the AX server."""
        with self._lock:
            return self._cached

    def detect_now(self, timeout: float = _PROBE_TIMEOUT) -> dict | None:
        """Probe synchronously. For paths that must know the live state."""
        found = self._probe()
        with self._lock:
            self._cached = found
            self._at = time.monotonic()
        return found


def needs_confirmation(name: str) -> bool:
    """Granting access is the consequential choice; it takes a second tap."""
    n = name.strip().lower()
    return bool(_GRANT_RE.match(n))


def _press_scope(probe) -> "contextlib.AbstractContextManager":
    """The accessibility-server hold for a press, if the probe offers one."""
    getter = getattr(probe, "press_window", None)
    scope = getter() if callable(getter) else None
    if scope is None or not hasattr(scope, "__enter__"):
        return contextlib.nullcontext()
    return scope


class ConsentAnswer:
    """Outcome of an owner decision: answered, refused, or unconfirmed."""

    def __init__(self, ok: bool, reason: str = "", still_open: bool = False):
        self.ok, self.reason, self.still_open = ok, reason, still_open


def answer(probe: "ConsentProbe", name: str, confirmed: bool) -> ConsentAnswer:
    """Press `name` on the live dialog after re-reading it. Never guesses."""
    if not isinstance(name, str) or not (_GRANT_RE.match(name.strip()) or _DENY_RE.match(name.strip())):
        return ConsentAnswer(False, "not a permission button")
    if needs_confirmation(name) and not confirmed:
        return ConsentAnswer(False, "confirmation required")
    live = probe.detect_now()
    if not live or live.get("broken"):
        return ConsentAnswer(False, "no permission prompt is open")
    if name not in [b["name"] for b in live.get("buttons", [])]:
        return ConsentAnswer(False, "that button is not on the open prompt")
    # Pin the press to the dialog the panel showed. Another app's unrelated
    # "Deny" button must never be pressed by accident.
    token = _token(live.get('text'))
    # macOS can stack several copies of the same alert. Refuse every copy,
    # or the owner is left staring at the next one.
    #
    # The whole press runs with the accessibility server held: a probe that
    # reads the alert while the press is in flight can swallow it, and the
    # caller would be told the answer landed when it did not.
    with _press_scope(probe):
        for _ in range(max(1, int(live.get('windows') or 1))):
            out = _run_osascript(CLICK_SCRIPT, name, token)
            if not out.startswith("CLICKED|"):
                return ConsentAnswer(False, "macOS did not accept the click: %s" % out[:80])
            time.sleep(0.6)
            after = probe.detect_now()
            if after and after.get('broken'):
                return ConsentAnswer(False, 'Unable to verify dismissal. Check the Mac.')
            if not (after and after.get('text') == live.get('text')):
                return ConsentAnswer(True, still_open=False)
            # The alert is still on screen. Press again: an alert that owns
            # a modal session sometimes needs a second press to commit.
            out = _run_osascript(CLICK_SCRIPT, name, token)
            if not out.startswith("CLICKED|"):
                break
            time.sleep(0.6)
            after = probe.detect_now()
            if after and after.get('broken'):
                return ConsentAnswer(False, 'Unable to verify dismissal. Check the Mac.')
            if not (after and after.get('text') == live.get('text')):
                return ConsentAnswer(True, still_open=False)
        after = probe.detect_now()
        if after and after.get('broken'):
            return ConsentAnswer(False, 'Unable to verify dismissal. Check the Mac.')
        still = bool(after and after.get('text') == live.get('text'))
    return ConsentAnswer(True, still_open=still)


def _token(text) -> str:
    """A distinctive phrase from the prompt, so the press cannot hit a
    different dialog. Empty when the wording offers nothing distinctive."""
    if not isinstance(text, str):
        return ""
    words = [w.strip('.,:;!?“”"') for w in text.split()]
    words = [w for w in words if len(w) >= 5]
    if not words:
        return ""
    # The named item ("Chrome Safe Storage") is the most specific phrase.
    quoted = re.search(r'["“]([^"”]{4,60})["”]', text)
    if quoted:
        return quoted.group(1)
    # Without a quoted item name, use the most distinctive word that is NOT
    # the application's name: "Chrome would like to use your camera" must
    # not be pinned to "Chrome".
    common = {'chrome', 'safari', 'finder', 'system', 'apple', 'terminal'}
    rest = [w for w in words if w.lower() not in common]
    if not rest:
        rest = words
    return max(rest, key=len)[:60]
