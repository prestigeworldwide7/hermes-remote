#!/usr/bin/env python3
"""
Agent-side handoff client for Hermes Remote.

This is the Hermes half of the Grok-style loop:

    Hermes works  ──▶  hits a wall (login, CAPTCHA, passkey, approval)
                 ──▶  `hermes-remote ask "..."`  →  the panel shows a masked
                     Secure Form; the human types the value straight into the
                     Mac. Hermes never sees it.
                 ──▶  human taps "Done — continue"
                 ──▶  Hermes polls `hermes-remote wait` and resumes.

Nothing typed into the Secure Form passes through this script, the agent, or
any transcript. The value goes phone → Mac, full stop.

Usage:
  hermes-remote ask "Enter your Mac login password" [--secure|--plain]
  hermes-remote wait [--timeout SECONDS]
  hermes-remote status
  hermes-remote yield            # hand the desktop back to the human
  hermes-remote resume           # take the desktop back
"""

import argparse
import http.client
import json
import sys
import time
from urllib.parse import urlencode
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"


def _state() -> dict:
    if not STATE.exists():
        return {}
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _request(path: str, payload, timeout: float) -> dict:
    try:
        st = _state()
        port = st.get("port")
        token = st.get("token")
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
            return {}
        # Direct connection: do not send this token/prompt through a configured
        # proxy or follow redirects. There is exactly one local authority.
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
        try:
            body = None if payload is None else json.dumps(payload).encode()
            conn.request('GET' if body is None else 'POST', f'{path}?{urlencode({"t": token})}',
                         body=body, headers={} if body is None else {'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                return {"http_status": response.status}
            data = json.loads(response.read())
            return data if isinstance(data, dict) else {}
        finally:
            conn.close()
    except (http.client.HTTPException, OSError, ValueError, TypeError, AttributeError):
        return {}


def _post(path: str, payload: dict, timeout: float = 20) -> dict:
    return _request(path, payload, timeout)


def _get(path: str, timeout: float = 20) -> dict:
    return _request(path, None, timeout)


def _control(resp):
    ctrl = resp.get("control")
    if (resp.get("ok") is True and "error" not in resp and isinstance(ctrl, dict)
            and ctrl.get("mode") in ("agent", "human", "awaiting_human")):
        return ctrl
    return {}


def _unconfirmed(resp):
    # Response bodies and exception strings can include prompts or token-bearing URLs.
    error = {"error": "control state not confirmed"}
    if type(resp.get("http_status")) is int:
        error["http_status"] = resp["http_status"]
    print(json.dumps(error), file=sys.stderr)
    return 1


def cmd_ask(args) -> int:
    secure = not args.plain
    resp = _post("/control", {"action": "request_human", "prompt": args.prompt, "secure": secure})
    ctrl = _control(resp)
    if ctrl.get("mode") != "awaiting_human" or ctrl.get("secure") is not secure:
        return _unconfirmed(resp)
    print(json.dumps({"requested": True, "mode": ctrl["mode"], "secure": secure}, indent=2))
    return 0


def cmd_wait(args) -> int:
    """Block until the human hands control back."""
    deadline = time.monotonic() + args.timeout
    while (remaining := deadline - time.monotonic()) > 0:
        resp = _get("/control", timeout=min(20, remaining))
        ctrl = _control(resp)
        if not ctrl:
            return _unconfirmed(resp)
        if ctrl["mode"] == "agent" and (ctrl.get("completed") is True or
                (ctrl.get("completed") is False and ctrl.get("resume_token", "") == "")):
            print(json.dumps({"resumed": True, "mode": "agent"}, indent=2))
            return 0
        time.sleep(min(1.5, max(0, deadline - time.monotonic())))
    print(json.dumps({"resumed": False, "reason": "timeout"}), file=sys.stderr)
    return 1


def cmd_status(_args) -> int:
    resp = _get("/status")
    ctrl = _control(resp)
    if not ctrl:
        return _unconfirmed(resp)
    out = {"mode": ctrl["mode"], "waiting_for_human": ctrl["mode"] == "awaiting_human"}
    for key in ("secure", "completed"):
        if type(ctrl.get(key)) is bool:
            out[key] = ctrl[key]
    if type(resp.get("remaining_s")) in (int, float):
        out["remaining_s"] = resp["remaining_s"]
    print(json.dumps(out, indent=2))
    return 0


def _change_mode(payload, expected) -> int:
    resp = _post("/control", payload)
    if _control(resp).get("mode") != expected:
        return _unconfirmed(resp)
    print(json.dumps({"mode": expected}, indent=2))
    return 0


def cmd_yield(_args) -> int:
    return _change_mode({"action": "take_over"}, "human")


def cmd_resume(_args) -> int:
    return _change_mode({"action": "set_mode", "mode": "agent"}, "agent")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")

    p_ask = sub.add_parser("ask")
    p_ask.add_argument("prompt")
    p_ask.add_argument("--plain", action="store_true",
                       help="not a secret (use for CAPTCHAs, yes/no questions)")
    p_ask.set_defaults(func=cmd_ask)

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("--timeout", type=int, default=300)
    p_wait.set_defaults(func=cmd_wait)

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("yield").set_defaults(func=cmd_yield)
    sub.add_parser("resume").set_defaults(func=cmd_resume)

    args = ap.parse_args()
    if not getattr(args, "func", None):
        print(__doc__)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
