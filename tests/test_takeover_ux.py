"""Phone takeover, no server: uv run --offline --with playwright python tests/test_takeover_ux.py"""
import re
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


class PhoneFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel='chrome', headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        ctx = self.browser.new_context(viewport={'width': 375, 'height': 667},
                                       has_touch=True, is_mobile=True, service_workers='block')
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.owner = {'mode': 'agent'}
        self.consent = None
        self.control_status = self.frame_status = 200
        self.posts, self.unexpected, self.errors = [], [], []
        self.reads = []
        self.pending = None
        self.hold_controls = False
        self.fail_input = False
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        ctx.route('**/*', self.route)
        self.addCleanup(self.assertEqual, self.unexpected, [])
        self.addCleanup(self.assertEqual, self.errors, [])

    def route(self, route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.netloc == 'phone.invalid':
            if req.method == 'GET':
                self.reads.append(path)
                if path == '/':
                    return route.fulfill(path=Path(__file__).resolve().parents[1] / 'index.html',
                                         content_type='text/html')
                if path == '/control':
                    return route.fulfill(status=self.control_status, json={'ok': True, 'control': self.owner})
                if path == '/frame.jpg':
                    return route.fulfill(status=self.frame_status, content_type='image/svg+xml',
                                         body='<svg xmlns="http://www.w3.org/2000/svg" width="300" height="200"/>')
                if path == '/fields':
                    return route.fulfill(json={'fields': []})
                if path == '/consent':
                    return route.fulfill(json={'ok': True, 'consent': self.consent})
            if req.method == 'POST' and path == '/consent':
                self.posts.append((path, req.post_data_json))
                return route.fulfill(json={'ok': True, 'still_open': False})
            if req.method == 'POST' and path in ('/input', '/control'):
                payload = req.post_data_json
                self.posts.append((path, payload))
                if path == '/input' and self.fail_input:
                    return route.abort('connectionreset')
                if path == '/control' and self.hold_controls:
                    self.pending = route
                    return
                return route.fulfill(json={'ok': True, 'control': self.owner})
        self.unexpected.append((req.method, url.netloc, path))
        route.abort()

    def open(self):
        self.page.goto('https://phone.invalid/')


class StalePointer(PhoneFixture):
    """iOS can drop a finger's pointerup mid-pinch; later taps must still click."""
    JS = """([kind, id, primary]) => {
      const st = document.getElementById('stage'), r = st.getBoundingClientRect();
      st.dispatchEvent(new PointerEvent(kind, {pointerId:id, isPrimary:primary, pointerType:'touch', bubbles:true,
        cancelable:true, clientX:r.left + r.width/2, clientY:r.top + r.height/2}));
    }"""

    def test_fresh_tap_clicks_after_a_lost_pointerup(self):
        self.owner = {'mode': 'human'}
        self.open()
        expect(self.page.locator('#modeText')).to_contain_text('You have control')
        self.page.wait_for_timeout(600)
        ev = lambda *a: self.page.evaluate(self.JS, list(a))
        ev('pointerdown', 11, True); ev('pointerdown', 12, False); ev('pointerup', 12, False)  # 11 never lifts
        self.posts.clear()
        ev('pointerdown', 13, True); ev('pointerup', 13, True)
        self.page.wait_for_timeout(300)
        self.assertEqual([p[1]['action'] for p in self.posts if p[0] == '/input'], ['click_at'])

    def test_tap_without_control_says_why(self):
        self.owner = {'mode': 'agent'}
        self.open()
        expect(self.page.locator('#modeText')).to_contain_text('Hermes has control')
        self.page.locator('#stage').tap()
        expect(self.page.locator('#deliveryStatus')).to_contain_text('take control first')
        self.assertFalse([p for p in self.posts if p[0] == '/input'])


class TakeoverUX(PhoneFixture):
    def test_credential_prompt_offers_only_a_refusal(self):
        self.owner = {'mode':'human'}
        self.consent = {'text':'Enter the login keychain password.', 'buttons':[{'name':'Allow'}]}
        self.open(); notice = self.page.locator('#consent')
        expect(notice.get_by_role('button', name='Allow')).to_have_count(0)
        expect(notice.get_by_role('button', name='Deny')).to_have_count(0)
        expect(self.page.locator('#consentNote')).to_contain_text('refuse it on the Mac')

    def test_credential_prompt_with_a_denial_button_refuses_in_one_tap(self):
        self.owner = {'mode':'human'}
        self.consent = {'text':'Chrome Safe Storage', 'protected':True,
                        'buttons':[{'name':'Deny','kind':'deny'}]}
        self.open(); notice = self.page.locator('#consent')
        deny = notice.get_by_role('button', name='Deny')
        expect(deny).to_be_enabled()
        expect(notice.get_by_role('button', name='Allow')).to_have_count(0)
        deny.tap(); self.page.wait_for_timeout(200)
        self.assertEqual([x for x in self.posts if x[0]=='/consent'],
                         [('/consent', {'button':'Deny','confirm':False})])
        self.assertFalse([x for x in self.posts if x[0]=='/input'])

    def test_a_refusal_says_it_was_refused(self):
        self.owner = {'mode':'human'}
        self.consent = {'text':'Chrome Safe Storage', 'protected':True,
                        'buttons':[{'name':'Deny','kind':'deny'}]}
        self.open()
        self.page.locator('#consent').get_by_role('button', name='Deny').tap()
        expect(self.page.locator('#deliveryStatus')).to_contain_text('Refused on your Mac')

    def test_a_blocked_tap_points_at_the_refusal(self):
        # The owner reported "Tap not sent: answer the macOS prompt first"
        # with no way forward. The message must name the way out.
        self.owner = {'mode':'human'}
        self.consent = {'text':'Chrome Safe Storage', 'protected':True,
                        'buttons':[{'name':'Deny','kind':'deny'}]}
        self.open()
        self.page.wait_for_timeout(2600)
        self.page.locator('#stage').tap()
        expect(self.page.locator('#deliveryStatus')).to_contain_text('Refuse withholds access')
        expect(self.page.locator('#stepText')).to_contain_text('Refuse to withhold access')
        self.assertFalse([x for x in self.posts if x[0]=='/input'])

    def test_a_grant_still_needs_a_second_tap_on_an_ordinary_prompt(self):
        self.owner = {'mode':'human'}
        self.consent = {'text':'Chrome would like to use your camera.',
                        'buttons':[{'name':"Don't Allow",'kind':'deny'},{'name':'Allow','kind':'grant'}]}
        self.open(); notice = self.page.locator('#consent')
        notice.get_by_role('button', name='Allow', exact=True).tap()
        expect(notice.get_by_role('button', name='Tap again to allow')).to_be_visible()
        self.assertEqual([x for x in self.posts if x[0]=='/consent'], [])
        # A desktop tap while the proposal is armed must not answer it.
        self.page.locator('#stage').tap()
        self.assertEqual(len([x for x in self.posts if x[0]=='/consent']), 0)

    def test_agent_is_view_only_until_takeover_is_confirmed(self):
        self.hold_controls = True
        self.open()
        owner = self.page.locator('#modeText')
        mode = self.page.locator('#modeBtn')
        expect(owner).to_contain_text('Hermes has control')
        expect(self.page.locator('#kbin')).to_be_disabled()
        self.page.locator('#stage').tap()
        mode.tap()
        expect(mode).to_be_disabled()
        self.page.wait_for_timeout(100)
        self.assertEqual(self.posts, [('/control', {'action': 'take_over'})])
        self.owner = {'mode': 'human'}
        self.pending.fulfill(json={'ok': True, 'control': self.owner})
        expect(owner).to_contain_text('You have control')
        expect(self.page.locator('#kbin')).to_be_enabled()

    def test_owner_answers_permission_prompt_with_confirmation_for_allow(self):
        self.owner = {'mode': 'awaiting_human', 'prompt': 'Complete the site sign-in'}
        self.consent = {'text': 'Fixture permission request', 'buttons': [{'name': "Don't Allow"}, {'name': 'Allow'}]}
        self.open()
        notice = self.page.locator('#consent')
        expect(notice).to_contain_text('Fixture permission request')
        allow = notice.get_by_role('button', name='Allow', exact=True)
        expect(allow).to_be_enabled()
        expect(self.page.locator('#kbin')).to_be_disabled()  # desktop input pauses while macOS asks
        self.page.locator('#stage').tap()
        allow.tap()
        expect(notice.get_by_role('button', name='Tap again to allow')).to_be_visible()
        self.assertEqual([x for x in self.posts if x[0] == '/consent'], [])  # first tap only arms
        notice.get_by_role('button', name='Tap again to allow').tap()
        self.page.wait_for_timeout(200)
        self.assertEqual([x for x in self.posts if x[0] == '/consent'], [('/consent', {'button': 'Allow', 'confirm': True})])
        self.assertFalse([x for x in self.posts if x[0] == '/input'])

    def test_deny_is_one_tap_and_watching_cannot_answer(self):
        self.owner = {'mode': 'agent'}
        self.consent = {'text': 'Fixture permission request', 'buttons': [{'name': "Don't Allow"}, {'name': 'Allow'}]}
        self.open()
        notice = self.page.locator('#consent')
        expect(notice).to_contain_text('Take control to answer')
        expect(notice.get_by_role('button', name="Don't Allow")).to_be_disabled()
        self.owner = {'mode': 'human'}
        expect(notice.get_by_role('button', name="Don't Allow")).to_be_enabled()
        notice.get_by_role('button', name="Don't Allow").tap()
        self.page.wait_for_timeout(200)
        self.assertEqual([x for x in self.posts if x[0] == '/consent'], [('/consent', {'button': "Don't Allow", 'confirm': False})])
        self.consent = None
        expect(notice).to_be_hidden()

    def test_stale_frame_clears_draft_and_recovery_does_not_send(self):
        self.owner = {'mode': 'human'}
        self.open()
        self.page.wait_for_selector('#dot.live')
        box = self.page.locator('#kbin')
        self.page.locator('#pasteBtn').tap()
        draft = self.page.locator('#pasteInput')
        draft.fill('fixture draft')
        self.frame_status = 503
        expect(self.page.locator('#banner')).to_contain_text('Check your connection')
        expect(box).to_be_disabled()
        expect(draft).to_have_value('')
        expect(self.page.locator('#sheet')).to_be_hidden()
        # Tapping the old frame must not become a click on recovery.
        self.page.locator('#banner').tap()
        self.frame_status = 200
        expect(box).to_be_enabled()
        self.assertEqual(self.posts, [])

    def test_owner_poll_failure_and_expired_link_do_not_look_live(self):
        self.owner = {'mode': 'human'}
        self.open()
        expect(self.page.locator('#modeText')).to_contain_text('You have control')
        self.control_status = 503
        expect(self.page.locator('#modeText')).to_contain_text('Check your connection')
        expect(self.page.locator('#modeBtn')).to_be_disabled()
        self.control_status = 401
        expect(self.page.locator('#banner')).to_contain_text('current private link')
        self.control_status = 200
        self.page.wait_for_timeout(1400)
        expect(self.page.locator('#kbin')).to_be_disabled()
        self.assertEqual(self.posts, [])

    def test_handback_keeps_view_and_end_needs_confirmation(self):
        self.owner = {'mode': 'awaiting_human', 'resume_token': 'fixture-request'}
        self.open()
        expect(self.page.locator('#mode')).to_contain_text('keeps the view open')
        self.owner = {'mode': 'agent'}
        self.page.get_by_role('button', name='Done — hand back to Hermes').tap()
        expect(self.page.locator('#modeText')).to_contain_text('Hermes has control')
        self.page.get_by_role('button', name='End session', exact=True).tap()
        self.assertEqual(self.posts, [('/control', {'action': 'hand_back', 'resume_token': 'fixture-request'})])
        expect(self.page.locator('#mode')).to_contain_text('stops remote viewing and control')
        self.page.locator('#endBtn').tap()
        expect(self.page.locator('body')).to_contain_text('End request accepted')
        self.assertEqual(self.posts[-1], ('/control', {'action': 'end_session'}))
        reads = len(self.reads)
        self.page.wait_for_timeout(2700)
        self.assertEqual(len(self.reads), reads, 'ending must stop all read polls')

    def test_unacknowledged_typing_is_not_sent_again_on_reconnect(self):
        self.owner = {'mode': 'human'}
        self.fail_input = True
        self.open()
        box = self.page.locator('#kbin')
        expect(box).to_be_enabled()
        box.fill('fixture')
        expect(self.page.locator('#deliveryStatus')).to_contain_text('not confirmed')
        self.control_status = 503
        expect(box).to_be_disabled()
        self.fail_input = False
        self.control_status = 200
        expect(box).to_be_enabled()
        self.page.wait_for_timeout(500)
        self.assertEqual(self.posts, [('/input', {'action': 'type_into_focused', 'scope': 'desktop',
                                                  'secure': True, 'text': 'fixture'})])

    def test_ambiguous_key_is_not_replayed_with_next_key(self):
        self.owner = {'mode': 'human'}
        self.fail_input = True
        self.open()
        self.page.locator('#kbBtn').tap()   # the key row rides with the keyboard
        expect(self.page.locator('#kbin')).to_be_focused()
        self.page.locator('[data-mod=shift]').tap()
        self.page.locator('[data-key=tab]').tap()
        expect(self.page.locator('#deliveryStatus')).to_contain_text('not confirmed')
        self.fail_input = False
        self.page.locator('[data-key=escape]').tap()
        expect(self.page.locator('#deliveryStatus')).to_have_text('')
        self.assertEqual([payload.get('modifiers') for _, payload in self.posts], [['shift'], None])

    def test_end_confirmation_does_not_survive_an_owner_change(self):
        self.open()
        end = self.page.locator('#endBtn')
        end.tap()
        expect(end).to_have_class(re.compile('confirm'))
        self.owner = {'mode': 'human'}
        expect(self.page.locator('#modeText')).to_contain_text('You have control')
        expect(end).not_to_have_class(re.compile('confirm'))
        end.tap()
        expect(end).to_have_attribute('aria-label', 'Confirm end session')
        self.assertEqual(self.posts, [])


if __name__ == '__main__':
    unittest.main()
