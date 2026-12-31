"""Real Chromium, real loopback HTTP, synthetic desktop boundaries; no tunnel or live computer input."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.request
from playwright.sync_api import sync_playwright
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class BrowserLaunch(unittest.TestCase):
    def test_link_to_panel_handback_and_expired_link(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, 'CuaDriver'), patch.object(server, 'Viewport'), patch.object(server, 'ConsentProbe'):
            session = server.Session('test-only', 300, 300, str(Path(tmp) / 'owner'))
            session.control.request_human('Complete the sample step')
            session.driver.desktop_frame.side_effect = RuntimeError('fixture screen offline')
            session.consent.detect.return_value = None
            session.viewport.capture_region.side_effect = RuntimeError('fixture screen offline')
            http = server.make_server(session, '127.0.0.1', 0, False)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                base = 'http://127.0.0.1:' + str(http.server_port)
                with urllib.request.urlopen(urllib.request.Request(base + '/launch?t=test-only', data=b'{}'), timeout=2) as resp:
                    ticket = json.load(resp)['ticket']
                with sync_playwright() as pw, patch.object(server, 'focused_text_state', return_value={}), patch.object(server, 'text_field_rects', return_value=[]):
                    browser = pw.chromium.launch(channel='chrome', headless=True)
                    context = browser.new_context(viewport={'width':390,'height':844},has_touch=True)
                    page = context.new_page()
                    requests, errors = [], []
                    page.on('request', lambda r: requests.append(r.url))
                    page.on('pageerror', lambda _: errors.append(True))
                    page.goto(base + '/open#' + ticket)
                    page.wait_for_url(base + '/')
                    page.locator('#askInput').wait_for(state='visible')
                    self.assertEqual(page.locator('#askInput').get_attribute('type'), 'password')
                    self.assertFalse(any(ticket in u.split('#')[0] for u in requests))
                    self.assertTrue(context.cookies()[0]['httpOnly'])
                    self.assertEqual(page.evaluate('location.hash'), '')
                    # Read the real handback through the same cookie session.
                    handback = page.evaluate("""async () => {const c=(await(await fetch('/control')).json()).control;
                       const r=await fetch('/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'hand_back',resume_token:c.resume_token})});return r.status}""")
                    self.assertEqual(handback, 200)
                    self.assertEqual(session.control.get()['mode'], 'agent')
                    self.assertFalse(errors)
                    other = browser.new_context().new_page()
                    other.goto(base + '/open#' + ticket)
                    other.get_by_text('Send /remote', exact=False).wait_for()
                    self.assertNotIn(ticket, other.url)
                    browser.close()
            finally:
                http.shutdown(); thread.join(); http.server_close()


if __name__ == '__main__':
    unittest.main()
