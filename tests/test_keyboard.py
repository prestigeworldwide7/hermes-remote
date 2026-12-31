"""Offline panel tests. Run: uv run --with playwright python tests/test_keyboard.py"""
import unittest
from pathlib import Path
from playwright.sync_api import expect, sync_playwright


class Keyboard(unittest.TestCase):
    def setUp(self):
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch(channel='chrome', headless=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={'width': 390, 'height': 700}, has_touch=True)
        self.posts = []
        self.fields = []
        self.page.route('**/*', self.route)
        self.page.goto('https://panel.invalid/')
        self.box = self.page.locator('#kbin')

    def route(self, r):
        from urllib.parse import urlsplit
        path = urlsplit(r.request.url).path
        if path == '/':
            html = (Path(__file__).resolve().parents[1] / 'index.html').read_text()
            # Test-only seam: exercise production handlers without a desktop or frame.
            html = html.replace('  startPolling();', '  window.probe = {post,kbRaise,kbFieldAt,kbPollFields};\n  startPolling();')
            return r.fulfill(body=html, content_type='text/html')
        if path == '/control':
            return r.fulfill(json={'ok': True, 'control': {'mode': 'human'}})
        if path == '/frame.jpg':
            return r.fulfill(content_type='image/svg+xml', body='<svg xmlns="http://www.w3.org/2000/svg" width="300" height="200"/>')
        if path == '/fields':
            return r.fulfill(json={'ok': True, 'fields': self.fields, 'focus': {'text_field': False}})
        if path == '/input':
            self.posts.append(r.request.post_data_json)
            return r.fulfill(json={'ok': True})
        r.abort()

    def settle(self):
        self.page.wait_for_timeout(250)

    def test_key_row_rides_above_the_phone_keyboard(self):
        self.page.add_init_script("Object.defineProperty(window.visualViewport,'height',{get:()=>390})")
        self.page.reload()
        self.page.evaluate("visualViewport.dispatchEvent(new Event('resize'))")
        self.page.locator('#kbBtn').tap()
        expect(self.box).to_be_focused()
        bounds = self.page.locator('#keyrow').bounding_box()
        self.assertLessEqual(bounds['y'] + bounds['height'], 390)
        self.assertGreater(bounds['y'], 200, 'key row should ride near the visible bottom')
        self.page.locator('#kbHide').tap()
        expect(self.page.locator('#keyrow')).to_be_hidden()
        expect(self.page.locator('#doneBtn')).to_be_visible()

    def test_field_hints_expire_and_raising_the_keyboard_never_unmasks(self):
        expect(self.box).to_be_enabled()
        self.page.clock.install()
        self.fields = [{'x':5, 'y':5, 'w':10, 'h':10, 'secure':False}]
        self.page.evaluate('probe.kbPollFields()')
        self.page.wait_for_function('probe.kbFieldAt(10,10)')
        self.page.evaluate('probe.kbRaise(false)')
        self.assertTrue(self.box.evaluate('(el) => document.activeElement === el'))
        self.page.clock.set_system_time('2040-01-01T00:00:00Z')
        self.assertIsNone(self.page.evaluate('probe.kbFieldAt(10,10)'))
        self.assertEqual(self.box.get_attribute('type'), 'password')

    def test_keys_go_straight_to_the_mac_in_order_and_nothing_stays_on_the_phone(self):
        self.page.locator('#kbBtn').tap()
        expect(self.box).to_be_focused()
        self.page.keyboard.type('hi there')
        self.page.keyboard.press('Backspace')
        self.page.keyboard.press('Enter')
        self.settle()
        kinds = [p['action'] for p in self.posts]
        self.assertEqual(''.join(p['text'] for p in self.posts if p['action'] == 'type_into_focused'), 'hi there')
        self.assertTrue(all(p['secure'] is True for p in self.posts if p['action'] == 'type_into_focused'))  # never logged
        self.assertEqual([p['key'] for p in self.posts if p['action'] == 'key'], ['delete', 'return'])
        self.assertEqual(kinds[-2:], ['key', 'key'], 'text is delivered before the keys typed after it')
        self.assertEqual(self.box.evaluate('el => el.value'), '​')   # no draft, no echo

    def test_modifier_then_letter_is_a_shortcut(self):
        self.page.locator('#kbBtn').tap()
        expect(self.box).to_be_focused()
        cmd = self.page.locator('[data-mod=cmd]')
        cmd.tap()
        expect(cmd).to_have_attribute('aria-pressed', 'true')
        expect(self.box).to_be_focused()                     # tapping a key keeps the keyboard up
        self.page.keyboard.type('c')
        self.settle()
        self.assertEqual(self.posts, [{'action': 'key', 'scope': 'desktop', 'key': 'c', 'modifiers': ['cmd']}])
        expect(cmd).to_have_attribute('aria-pressed', 'false')

    def test_failed_click_blocks_typing_until_successful_reselection(self):
        expect(self.box).to_be_enabled()
        self.page.route('**/input', lambda r: r.fulfill(status=409, json={'error': 'response-body-marker'}))
        click = "probe.post('/input', {action:'click_at',x:10,y:10}).catch(()=>{})"
        self.page.evaluate(click)
        self.page.unroute('**/input')
        self.box.fill('fixture')
        self.settle()
        self.assertFalse(self.posts, 'must not deliver to a possibly different field')
        status = self.page.locator('#deliveryStatus')
        self.assertTrue(status.is_visible())
        self.assertNotIn('response-body-marker', status.inner_text())
        self.page.evaluate(click)
        self.box.fill('fixture')
        self.settle()
        self.assertEqual([x['action'] for x in self.posts], ['click_at','type_into_focused'])

    def test_typing_waits_for_the_tap_that_chose_its_target(self):
        expect(self.box).to_be_enabled()
        held = []
        self.page.route('**/input', lambda r: held.append(r))
        self.page.evaluate("void probe.post('/input', {action:'click_at',x:10,y:10}).catch(()=>{})")
        self.page.locator('#kbBtn').tap()
        self.page.keyboard.type('ab')
        self.settle()
        self.assertEqual(len(held), 1, 'keys must not overtake the click that is still landing')
        self.page.unroute('**/input')
        held[0].fulfill(json={'ok': True})
        self.settle()
        self.assertEqual(''.join(p['text'] for p in self.posts), 'ab')

    def test_send_text_sheet_delivers_once(self):
        self.page.locator('#pasteBtn').tap()
        draft = self.page.locator('#pasteInput')
        expect(draft).to_be_focused()
        self.assertEqual(draft.get_attribute('type'), 'password')
        draft.fill('fixture')
        self.page.get_by_role('button', name='Send', exact=True).tap()
        expect(self.page.locator('#sheet')).to_be_hidden()
        self.settle()
        self.assertEqual(self.posts, [{'action': 'type_into_focused', 'scope': 'desktop', 'text': 'fixture', 'secure': True}])
        self.assertEqual(draft.evaluate('el => el.value'), '')

    def test_new_plain_prompt_never_reveals_old_secure_draft(self):
        ctrl = {'mode': 'awaiting_human', 'secure': True, 'prompt': 'first'}
        self.page.route('**/control?*', lambda r: r.fulfill(json={'control': ctrl}))
        box = self.page.locator('#askInput')
        box.fill('fixture', timeout=5000)
        ctrl.update(secure=False, prompt='second')
        self.page.wait_for_function("document.querySelector('#askInput').type === 'text'")
        self.assertEqual(box.input_value(), '')


if __name__ == '__main__':
    unittest.main()
