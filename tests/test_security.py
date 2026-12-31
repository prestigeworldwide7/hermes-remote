"""Security regression tests for the Hermes Remote panel.

These lock in the hardening changes so they cannot be silently reverted.
Every assertion here corresponds to a real defect that was found and fixed:

  * unauthenticated callers must never receive the panel HTML
  * nothing under the project directory may be served as a file
  * security headers must be present, and `blob:` must be allowed in
    `img-src` (the panel paints frames via URL.createObjectURL)
  * the session cookie must carry HttpOnly and SameSite=Strict
  * the lockout must key on the edge-supplied client IP for remote
    callers, must not become one global bucket, and must never lock out
    the local agent
  * the `ow` output width must be bounded
  * the access log must never contain the session token
  * a second server instance must never kill the live panel's sidecars

Run:  python3 tests/test_security.py
"""
import http.client
import json
import os
import pathlib
import re
import secrets
import signal
import subprocess
import sys
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PROJECT = HERE.parent
SERVER = PROJECT / "server.py"
PY = sys.executable


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class PanelTestBase(unittest.TestCase):
    """Boots a panel instance on a scratch port with a throwaway token."""

    port = 0
    token = ""
    proc = None
    log_path = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.token = secrets.token_urlsafe(32)
        cls.log_path = HERE / ".test_security.log"
        cls.log_path.write_text("")
        cls.control = HERE / ".test_security-control.json"
        log = open(cls.log_path, "a")
        cls.proc = subprocess.Popen(
            [PY, "-u", str(SERVER),
             "--port", str(cls.port), "--host", "127.0.0.1",
             "--idle-timeout", "300", "--max-lifetime", "300",
             "--token", cls.token,
             "--control-file", str(cls.control),
             "--verbose"],
            stdout=log, stderr=subprocess.STDOUT)
        log.close()
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=1)
                conn.connect()
                conn.close()
                return
            except OSError:
                time.sleep(0.25)
        raise RuntimeError("panel did not start")

    @classmethod
    def tearDownClass(cls):
        if cls.proc and cls.proc.poll() is None:
            cls.proc.send_signal(signal.SIGTERM)
            try:
                cls.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        for p in (cls.log_path, cls.control):
            try:
                p.unlink()
            except OSError:
                pass

    def exchange_cookie(self):
        status, body, _ = self.req('/launch?t='+self.token, method='POST', body={})
        self.assertEqual(200, status)
        status, _, cookie = self.req('/redeem', method='POST', body={'ticket': json.loads(body)['ticket']})
        self.assertEqual(200, status)
        return cookie

    def req(self, path, method="GET", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path,
                      body=json.dumps(body).encode() if body is not None else None,
                      headers=dict(headers or {}))
            r = c.getresponse()
            return r.status, r.read(), r.getheader("Set-Cookie") or ""
        finally:
            c.close()


class TestUnauthenticatedSurface(PanelTestBase):
    def test_bare_readiness_checks_do_not_spend_login_attempts(self):
        edge = {'CF-Connecting-IP': '192.0.2.57'}
        for _ in range(12):
            self.assertEqual(401, self.req('/', headers=edge)[0])
        self.assertEqual(200, self.req('/open', headers=edge)[0])

    def test_root_returns_bare_401_without_html(self):
        status, body, _ = self.req("/")
        self.assertEqual(401, status)
        self.assertNotIn(b"<html", body.lower())
        self.assertNotIn(b"<!doctype", body.lower())
        self.assertIn(b"unauthorized", body)

    def test_index_html_is_not_served_unauthenticated(self):
        status, body, _ = self.req("/index.html")
        self.assertEqual(401, status)
        self.assertNotIn(b"<html", body.lower())

    def test_no_project_file_is_served(self):
        """state.json / token.txt / logs must never be readable."""
        for path in ("/state.json", "/token.txt", "/takeover-url.txt",
                     "/remote.log", "/tunnel.log", "/../server.py",
                     "/%2e%2e/server.py", "/etc/passwd"):
            with self.subTest(path=path):
                status, body, _ = self.req(path)
                self.assertEqual(401, status, f"{path} was not rejected")
                self.assertNotIn(b"root:", body)


class TestSecurityHeaders(PanelTestBase):
    def test_csp_allows_blob_for_frames(self):
        """The panel paints frames via URL.createObjectURL(blob).

        Without `blob:` in img-src the browser downloads every frame and
        then refuses to display it — a dead panel that looks healthy on the
        network. This exact regression shipped once.
        """
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/?t=" + self.token)
        r = c.getresponse()
        r.read()
        csp = r.getheader("Content-Security-Policy") or ""
        c.close()
        self.assertIn("default-src 'none'", csp)
        self.assertRegex(csp, r"img-src[^;]*blob:")

    def test_frame_options_and_no_python_version(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/?t=" + self.token)
        r = c.getresponse()
        r.read()
        xfo = r.getheader("X-Frame-Options")
        server = r.getheader("Server") or ""
        c.close()
        self.assertEqual("DENY", xfo)
        self.assertNotIn("Python", server)

    def test_cookie_flags(self):
        cookie = self.exchange_cookie()
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_valid_token_authenticates(self):
        status, body, _ = self.req("/?t=" + self.token)
        self.assertEqual(200, status)
        self.assertIn(b"<html", body.lower())
        status, _, _ = self.req("/status?t=" + self.token)
        self.assertEqual(200, status)


class TestLockoutBuckets(PanelTestBase):
    """The lockout must throttle one caller without punishing anyone else."""

    def test_remote_caller_locks_out_and_stays_locked(self):
        ip = "198.51.100.7"
        codes = [self.req("/status?t=" + "A" * 43,
                          headers={"CF-Connecting-IP": ip})[0] for _ in range(12)]
        self.assertIn(429, codes, "repeated bad tokens never locked out")
        status, _, _ = self.req("/status?t=" + "A" * 43,
                                headers={"CF-Connecting-IP": ip})
        self.assertEqual(429, status, "lockout did not persist")

    def test_different_remote_caller_is_not_locked_out(self):
        """No global bucket: one caller's failures must not block another."""
        for _ in range(12):
            self.req("/status?t=" + "A" * 43,
                     headers={"CF-Connecting-IP": "198.51.100.7"})
        status, _, _ = self.req("/status?t=" + "A" * 43,
                                headers={"CF-Connecting-IP": "198.51.100.8"})
        self.assertEqual(401, status,
                         "a different caller inherited the lockout")

    def test_local_agent_is_not_locked_out_by_remote_noise(self):
        """The agent talks over loopback and must always get through."""
        for _ in range(15):
            self.req("/status?t=" + "A" * 43,
                     headers={"CF-Connecting-IP": "198.51.100.9"})
        status, _, _ = self.req("/status?t=" + self.token)
        self.assertEqual(200, status,
                         "the local agent was locked out by remote noise")


class TestInputBounds(unittest.TestCase):
    """Exercise the real route, not a capture of the user's screen."""
    def test_output_width_is_clamped(self):
        from unittest.mock import Mock
        from urllib.parse import urlparse
        sys.path.insert(0, str(PROJECT))
        try:
            import server
        finally:
            sys.path.pop(0)
        h = Mock()
        view = h.session.viewport
        view.screen_w, view.screen_h = 1440, 900
        view.capture_region.return_value = (b'frame', dict(region_x=0, region_y=0,
            region_w=100, region_h=100, screen_w=1440, screen_h=900, scale=1))
        for wanted, expected in [(100000, 4000), (800, 800)]:
            server.Handler._read_route(h, '/view.jpg', urlparse('/view.jpg?ow=' + str(wanted)))
            self.assertEqual(view.capture_region.call_args.kwargs['out_width'], expected)
            self.assertEqual(h._send.call_args.args[0], 200)


class TestLogging(PanelTestBase):
    def test_log_never_contains_the_token(self):
        self.req("/status?t=" + self.token)
        self.req("/status?t=" + "B" * 43)
        time.sleep(0.5)
        text = self.log_path.read_text(errors="replace")
        self.assertNotIn(self.token, text)
        if "?t=" in text:
            self.assertIn("<redacted>", text,
                          "a query string reached the log unredacted")

    def test_log_redaction_helper(self):
        sys.path.insert(0, str(PROJECT))
        try:
            import server as panel_server
        finally:
            sys.path.pop(0)
        red = panel_server.Handler._redact(
            'GET /?t=SECRETVALUE HTTP/1.1')
        self.assertNotIn("SECRETVALUE", red)
        self.assertIn("<redacted>", red)
        red = panel_server.Handler._redact('GET /frame.jpg?t=SECRETVALUE&x=1 HTTP/1.1')
        self.assertEqual(red, 'GET /frame.jpg?<redacted> HTTP/1.1')  # path kept for diagnosis


class TestSidecarIsolation(unittest.TestCase):
    """A second server instance must never kill the live panel's sidecars.

    Regression: `_kill_sidecars()` used to default to the directory's
    state.json, so ANY other invocation of server.py — a test run, a
    manual poke — read the LIVE panel's state file and SIGTERM'd its
    cloudflared tunnel and caffeinate on the way out. The panel's public
    URL went to HTTP 530 mid-session.
    """

    def _fake_tunnel(self, port):
        # The lifecycle contract uses process identity, not a spoofed argv.
        proc = subprocess.Popen(['/bin/sleep', '60'])
        def reap():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        self.addCleanup(reap)
        return proc

    def test_unrelated_instance_does_not_kill_sidecars(self):
        port = _free_port()
        sidecar = self._fake_tunnel(port)
        state = HERE / ".fake_state.json"
        state.write_text(json.dumps({
            "token": "x", "port": port, "pid": 0,
            "tunnel_pid": sidecar.pid, "caffeinate_pid": None,
            "public_url": None, "takeover_url": "x", "started": time.time(),
        }))
        self.addCleanup(state.unlink, missing_ok=True)

        other = subprocess.Popen(
            [PY, "-u", str(SERVER), "--port", str(_free_port()),
             "--host", "127.0.0.1", "--idle-timeout", "60",
             "--max-lifetime", "60", "--token", "unrelated",
             "--control-file", str(HERE / ".fake_control.json")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(3)
        other.send_signal(signal.SIGTERM)
        try:
            other.wait(timeout=10)
        except subprocess.TimeoutExpired:
            other.kill()
        time.sleep(1)
        sidecar.poll()          # reap, so a zombie is not read as "alive"
        self.assertIsNone(sidecar.poll(),
                          "an unrelated server killed the live sidecar")

    def test_owning_session_does_tear_sidecars_down(self):
        port = _free_port()
        sidecar = self._fake_tunnel(port)
        state = HERE / ".fake_state2.json"
        state.write_text(json.dumps({
            "token": "x", "port": port, "pid": 0,
            "tunnel_pid": sidecar.pid, "caffeinate_pid": None,
            "public_url": None, "takeover_url": "x", "started": time.time(),
        }))
        self.addCleanup(state.unlink, missing_ok=True)

        owner = subprocess.Popen(
            [PY, "-u", str(SERVER), "--port", str(port),
             "--host", "127.0.0.1", "--idle-timeout", "60",
             "--max-lifetime", "60", "--token", "owner",
             "--control-file", str(HERE / ".fake_control2.json"),
             "--state-file", str(state)],
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        time.sleep(3)
        sys.path.insert(0, str(PROJECT))
        try:
            from lifecycle import identity
            record = json.loads(state.read_text())
            record.update(pid=owner.pid, identities={'tunnel_pid': identity(sidecar.pid)})
            state.write_text(json.dumps(record))
        finally:
            sys.path.pop(0)
        owner.send_signal(signal.SIGTERM)
        try:
            owner.wait(timeout=15)
        except subprocess.TimeoutExpired:
            owner.kill()
        for _ in range(40):
            if sidecar.poll() is not None:
                break
            time.sleep(0.25)
        self.assertIsNotNone(sidecar.poll(),
                             "the owning session did not tear its sidecar down")


class TestConsentPrompts(PanelTestBase):
    """macOS consent prompts: visible to the phone, answerable by the human.

    A consent dialog belongs to UserNotificationCenter, not to the app
    being driven. The cua-driver refuses every input path into it, so
    the panel must detect it and hand the decision to the human.
    """

    def _cookie(self):
        return self.exchange_cookie().split(';')[0]

    def test_consent_route_requires_authentication(self):
        status, body, _ = self.req("/consent")
        self.assertEqual(401, status)

    def test_detector_can_parse_an_absent_prompt_without_os_access(self):
        sys.path.insert(0, str(PROJECT))
        try:
            from consent import _parse
        finally:
            sys.path.pop(0)
        self.assertIsNone(_parse('NONE'))

    def test_agent_may_not_answer_a_consent_prompt(self):
        """The driver refuses this for the agent; the panel must too.

        Answering a consent prompt grants or refuses access ON THE
        USER'S BEHALF. The agent actor is a program, not the user, so it
        must get a 403 even with a valid token.
        """
        status, body, _ = self.req("/consent?t=" + self.token, method="POST",
                                   body={"button": "Allow"})
        self.assertEqual(403, status)
        self.assertIn(b"human", body.lower())

    def test_owner_cannot_answer_while_watching(self):
        # The live server starts with the agent in control: the owner must
        # take over first, and nothing is pressed.
        cookie = self._cookie()
        for name in ('Allow', "Don't Allow", 'Quit'):
            status, body, _ = self.req('/consent', method='POST', body={'button': name, 'confirm': True},
                                       headers={'Cookie': cookie})
            self.assertEqual(409, status)


class TestEndSession(PanelTestBase):
    """The human must be able to END the remote view, not just hand back.

    "Done - continue" only returns the desktop to Hermes; the tunnel keeps
    publishing the Mac's screen until the idle timeout. Ending the session
    has to tear down the whole group.
    """

    def test_end_session_requires_the_human_actor(self):
        status, body, _ = self.req("/control?t=" + self.token, method="POST",
                                   body={"action": "end_session"})
        self.assertEqual(403, status)
        self.assertIn(b"human", body.lower())

    def test_agent_cannot_end_the_session_either(self):
        """An agent that can end the session can end its own supervision."""
        status, body, _ = self.req("/control", method="POST",
                                   body={"action": "end_session"})
        self.assertEqual(401, status)


class TestNoCredentialInSource(unittest.TestCase):
    """Static guards: the credential must never end up in tracked files."""

    def test_token_file_is_gitignored(self):
        ignore = (PROJECT / ".gitignore").read_text()
        for name in ("token.txt", "state.json", "takeover-url.txt"):
            self.assertIn(name, ignore, f"{name} must be gitignored")

    def test_source_contains_no_bearer_token_pattern(self):
        """A 43-char urlsafe token must not be hardcoded anywhere.

        The pattern must look like a real credential, not a run of
        characters: a separator line of dashes is 43 chars of urlsafe
        alphabet but is obviously not a token. Require at least one digit
        and at least one letter, and reject all-same-character runs.
        """
        pattern = re.compile(r"[A-Za-z0-9_-]{43}")
        for path in list(PROJECT.glob("*.py")) + [PROJECT / "index.html"]:
            if not path.exists():
                continue
            for line in path.read_text(errors="replace").splitlines():
                for match in pattern.findall(line):
                    has_digit = any(c.isdigit() for c in match)
                    has_alpha = any(c.isalpha() for c in match)
                    distinct = len(set(match))
                    looks_like_credential = (has_digit and has_alpha
                                             and distinct >= 12)
                    self.assertFalse(
                        looks_like_credential,
                        f"possible hardcoded token in {path.name}: {match!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestPreCommitGuard(unittest.TestCase):
    """The credential guard must stay strict while ignoring self-identifying non-secrets."""

    def scan(self, text):
        import importlib.util, tempfile, os
        spec = importlib.util.spec_from_file_location('guard', PROJECT / 'scripts' / 'pre_commit_guard.py')
        guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
        with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as fh:
            fh.write(text)
        self.addCleanup(os.unlink, fh.name)
        problems = []
        guard.scan_file(fh.name, problems)
        return problems

    def test_real_token_shapes_are_still_blocked(self):
        import secrets
        for _ in range(50):
            tok = secrets.token_urlsafe(32)
            if not any(c.isdigit() for c in tok) or len(set(tok)) < 12:
                continue
            self.assertTrue(self.scan(f"TOKEN = '{tok}'\n"), tok)
            self.assertTrue(self.scan(f"url = 'https://x.trycloudflare.com/?t={tok}'\n"), tok)

    def test_checksums_integrity_hashes_and_png_fixtures_pass(self):
        self.assertEqual(self.scan("SHA = '9d4612de6a42214499e301494a3ecc2be0abdd9de44e663bda63f1152fad1bf4'\n"), [])
        self.assertEqual(self.scan('"integrity": "sha512-CJnEAEpghOV29cBCQCLUptZOwW4ttzFuSvGsRHwSbbSb03C/mo5crQ=="\n'), [])
        self.assertEqual(self.scan("PNG = 'iVBORw0KGgoAAAANSUhEUgAAABAAAAAJCAAAAAAeQfPuAAAAFklEQVR4nGNQ'\n"), [])
        self.assertEqual(self.scan("h = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000c800000064')\n"), [])
        self.assertEqual(self.scan("    def test_approval_after_91_seconds_keeps_review_and_dispatches_once(self):\n"), [])
