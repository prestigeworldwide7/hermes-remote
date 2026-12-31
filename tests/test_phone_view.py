"""The phone's view of the Mac, in Chromium with touch. Every HTTP call is intercepted:
no desktop, no session, no real capture."""
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect
from test_takeover_ux import PhoneFixture

FRAME = ('<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="625">'
         '<rect width="100%" height="100%" fill="#345"/><circle cx="500" cy="312" r="90" fill="#9cf"/></svg>')
TRANSFORM = """() => { const m = new DOMMatrix(getComputedStyle(document.getElementById('world')).transform);
  return {x: m.e, y: m.f, k: m.a}; }"""


class ViewFixture(PhoneFixture):
    def setUp(self):
        super().setUp()
        self.owner = {'mode': 'human'}
        self.frames, self.views = [], []
        self.digest, self.cursor, self.view_status = 'a' * 16, (720, 450), 200

    def route(self, route):
        u = urlsplit(route.request.url)
        if u.netloc == 'phone.invalid' and route.request.method == 'GET' and u.path in ('/frame.jpg', '/view.jpg'):
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == '/frame.jpg':
                self.frames.append(q)
                headers = {'X-Capture-Id': 'cap-%d' % len(self.frames), 'X-Frame-Width': '1000', 'X-Frame-Height': '625',
                           'X-Screen-W': '1440', 'X-Screen-H': '900', 'X-Frame-Digest': self.digest,
                           'X-Cursor-X': str(self.cursor[0]), 'X-Cursor-Y': str(self.cursor[1])}
                if q.get('have') == self.digest:
                    return route.fulfill(status=204, headers=headers)
                return route.fulfill(content_type='image/svg+xml', headers=headers, body=FRAME)
            self.views.append(q)
            if self.view_status != 200:
                return route.fulfill(status=self.view_status, json={'error': 'fixture: crop unavailable'})
            box = {k: float(q[k]) for k in 'xywh'}
            return route.fulfill(content_type='image/svg+xml',
                                 headers={'X-Region-' + k.upper(): str(v) for k, v in box.items()},
                                 body=f'<svg xmlns="http://www.w3.org/2000/svg" width="{box["w"]}" height="{box["h"]}">'
                                      '<rect width="100%" height="100%" fill="#27a"/></svg>')
        return super().route(route)

    def ready(self):
        self.open()
        expect(self.page.locator('#dot')).to_have_class('live')
        expect(self.page.locator('#kbin')).to_be_enabled()
        self.stage = self.page.locator('#stage').bounding_box()
        self.cx = self.stage['x'] + self.stage['width'] / 2
        self.cy = self.stage['y'] + self.stage['height'] / 2
        self.cdp = self.page.context.new_cdp_session(self.page)

    def touch(self, kind, *points):
        self.cdp.send('Input.dispatchTouchEvent', dict(type=kind, touchPoints=[
            dict(id=i + 1, x=x, y=y) for i, (x, y) in enumerate(points)]))

    def transform(self):
        return self.page.evaluate(TRANSFORM)

    def inputs(self):
        return [p for path, p in self.posts if path == '/input']


class FrameFeed(ViewFixture):
    def test_missing_pointer_does_not_block_tap_but_keychain_does(self):
        self.cursor = ('',''); self.ready()
        expect(self.page.locator('#cursor')).to_be_hidden()
        self.page.touchscreen.tap(self.cx,self.cy)
        self.page.wait_for_timeout(200)
        self.assertEqual([p['action'] for p in self.inputs()], ['click'])
        self.consent={'text':'Keychain request','buttons':[{'name':'Allow'}]}
        expect(self.page.locator('#modeText')).to_have_text('Mac prompt blocks taps')
        expect(self.page.locator('#doneBtn')).to_be_disabled()
        self.page.touchscreen.tap(self.cx,self.cy)
        self.assertEqual(len(self.inputs()),1)
        self.consent=None
        expect(self.page.locator('#modeText')).to_have_text('You have control')
        self.page.touchscreen.tap(self.cx,self.cy); self.page.wait_for_timeout(200)
        self.assertEqual(len(self.inputs()),2)

    def test_still_screen_costs_no_image_and_keeps_the_capture_fresh(self):
        self.ready()
        self.page.wait_for_function("document.querySelector('#screen').src.startsWith('blob:')")
        shown = self.page.evaluate("document.querySelector('#screen').src")
        self.page.wait_for_timeout(700)
        self.assertEqual([f.get('have') for f in self.frames[1:4]], [self.digest] * 3)   # it says what it already shows
        self.assertEqual(self.page.evaluate("document.querySelector('#screen').src"), shown)  # no image was swapped in
        self.page.touchscreen.tap(self.cx, self.cy)
        self.page.wait_for_timeout(200)
        click, = self.inputs()
        self.assertEqual((click['action'], click['x'], click['y']), ('click', 500, 313))
        self.assertNotEqual(click['capture_id'], 'cap-1')   # the capture id advanced with each empty answer

    def test_pointer_is_drawn_where_the_mac_reports_it(self):
        self.cursor = (360, 225)
        self.ready()
        k = self.stage['width'] / 1440
        at = self.page.evaluate("(() => { const r = document.getElementById('cursor').getBoundingClientRect(); return [r.left, r.top]; })()")
        self.assertAlmostEqual(at[0], self.stage['x'] + 360 * k, delta=1)
        self.assertAlmostEqual(at[1], self.cy + (225 - 450) * k, delta=1)
        size = "document.querySelector('#cursor svg').getBoundingClientRect().height"
        self.assertAlmostEqual(self.page.evaluate(size), 12, delta=0.5)        # small at fit, not a 22px slab
        self.page.evaluate("for (let i = 0; i < 12; i++) document.getElementById('zin').click()")
        self.page.wait_for_timeout(450)
        self.assertAlmostEqual(self.page.evaluate(size), 22, delta=0.5)        # the Mac's own scale, capped

    def test_a_failing_crop_never_takes_the_view_down(self):
        self.view_status = 503
        self.ready()
        self.page.evaluate("document.getElementById('zin').click(); document.getElementById('zin').click()")
        self.page.wait_for_timeout(1500)
        expect(self.page.locator('#banner')).to_be_hidden()
        expect(self.page.locator('#dot')).to_have_class('live')
        self.assertEqual(self.page.locator('#sharp').count(), 0)
        self.assertLessEqual(len(self.views), 2, 'a broken crop is retried later, not hammered')
        self.page.touchscreen.tap(self.cx, self.cy)             # and the soft view still drives
        self.page.wait_for_timeout(200)
        self.assertEqual([p['action'] for p in self.inputs()], ['click'])


class Gestures(ViewFixture):
    def test_upper_left_corner_stays_clickable_on_legacy_crop_server(self):
        self.ready()
        # Wheel zoom anchors at the top-left painted desktop point, as pinch does.
        box=self.page.locator('#screen').bounding_box()
        x,y=box['x']+4,box['y']+4
        self.page.mouse.move(x,y); self.page.keyboard.down('Control')
        self.page.mouse.wheel(0,-650); self.page.keyboard.up('Control')
        expect(self.page.locator('#sharp')).to_be_attached()
        q=self.views[-1]
        self.assertEqual(float(q['y']),0)
        self.assertGreaterEqual(float(q['x']),1,'old servers interpret a zero/zero crop as desktop center')
        box=self.page.locator('#screen').bounding_box()
        target=(box['x']+box['width']*.025,box['y']+box['height']*.04)
        self.page.touchscreen.tap(*target); self.page.wait_for_timeout(200)
        click,=self.inputs(); self.assertEqual((click['x'],click['y']),(25,25))

    def test_pinch_follows_the_fingers_at_once_and_sharpens_at_rest(self):
        self.ready()
        fit = self.transform()['k']
        self.touch('touchStart', (self.cx - 40, self.cy), (self.cx + 40, self.cy))
        for spread in (60, 80, 100, 120):
            self.touch('touchMove', (self.cx - spread, self.cy), (self.cx + spread, self.cy))
        self.page.wait_for_timeout(60)
        during = self.transform()
        self.assertGreater(during['k'], fit * 2)           # moved with the fingers...
        self.assertEqual(self.views, [])                   # ...before any crop was asked for
        self.touch('touchEnd')
        sharp = self.page.locator('#sharp')
        expect(sharp).to_be_attached()
        view = self.views[-1]
        self.assertEqual(view['cursor'], '0')
        # The crop covers what is on screen: the stage centre is still the screen centre.
        self.assertLess(float(view['x']), 720); self.assertGreater(float(view['x']) + float(view['w']), 720)
        self.assertEqual(sharp.evaluate('el => el.style.left'), view['x'] + 'px')
        expect(self.page.locator('#cursor svg')).to_be_visible()   # the crop carries no pointer; the last one known stays
        expect(self.page.locator('#zfit')).to_be_visible()
        self.assertEqual(self.inputs(), [])
        self.page.locator('#zfit').tap()
        expect(self.page.locator('#zfit')).to_be_hidden()
        self.page.wait_for_timeout(450)                     # the zoom-out animation
        self.assertAlmostEqual(self.transform()['k'], fit, places=3)
        self.assertEqual(self.inputs(), [])

    def test_two_finger_slide_moves_the_view_exactly_with_the_fingers(self):
        self.ready()
        self.page.locator('#moreBtn').tap()
        plus = self.page.get_by_role('button', name='Zoom in')
        plus.tap(); plus.tap()
        self.page.locator('#scrim').tap(position={'x': 10, 'y': 10})
        expect(self.page.locator('#zoomlevel')).to_have_text('2.3×')
        self.page.wait_for_timeout(400)                     # zoom animation
        start = self.transform()
        self.touch('touchStart', (self.cx - 40, self.cy), (self.cx + 40, self.cy))
        for dx, dy in ((30, 20), (-28, -14), (0, 0)):
            self.touch('touchMove', (self.cx - 40 + dx, self.cy + dy), (self.cx + 40 + dx, self.cy + dy))
            self.page.wait_for_timeout(60)
            now = self.transform()
            self.assertAlmostEqual(now['x'] - start['x'], dx, delta=0.6)
            self.assertAlmostEqual(now['y'] - start['y'], dy, delta=0.6)
            self.assertAlmostEqual(now['k'], start['k'], places=4)
        self.touch('touchEnd')
        self.page.wait_for_timeout(100)
        self.assertEqual(self.inputs(), [])

    def test_swipe_scrolls_the_mac_when_the_view_has_nowhere_to_go(self):
        self.ready()
        self.touch('touchStart', (self.cx, self.cy + 30))
        for dy in (10, -20, -50, -70):
            self.touch('touchMove', (self.cx, self.cy + dy))
        self.touch('touchEnd')
        self.page.wait_for_timeout(300)
        sent = self.inputs()
        self.assertTrue(sent)
        self.assertEqual({(p['action'], p['direction']) for p in sent}, {('scroll', 'down')})
        self.assertTrue(all(re.fullmatch(r'cap-\d+', p['capture_id']) and 1 <= p['amount'] <= 30 for p in sent))
        expect(self.page.locator('#scrollHint')).to_be_hidden()

    def test_touch_and_hold_right_clicks(self):
        self.ready()
        fire = """([kind, x, y]) => document.getElementById('stage').dispatchEvent(new PointerEvent(kind, {pointerId: 5,
            isPrimary: true, pointerType: 'touch', bubbles: true, cancelable: true, clientX: x, clientY: y}))"""
        self.page.evaluate(fire, ['pointerdown', self.cx, self.cy])
        expect(self.page.locator('#marks .hold')).to_be_attached()
        self.page.evaluate(fire, ['pointerup', self.cx, self.cy])
        self.page.wait_for_timeout(200)
        click, = self.inputs()
        self.assertEqual((click['action'], click['button']), ('click', 'right'))
        self.assertEqual(self.page.locator('#marks .hold').count(), 0)

    def test_double_tap_double_clicks_when_driving_and_zooms_when_watching(self):
        self.ready()
        self.page.touchscreen.tap(self.cx, self.cy); self.page.touchscreen.tap(self.cx + 2, self.cy + 1)
        self.page.wait_for_timeout(300)
        self.assertEqual([(p['action'], p.get('count')) for p in self.inputs()], [('click', None), ('click', 2)])
        self.posts.clear()
        self.owner = {'mode': 'agent'}
        expect(self.page.locator('#modeText')).to_have_text('Hermes has control')
        self.page.wait_for_timeout(400)
        self.page.touchscreen.tap(self.cx, self.cy); self.page.touchscreen.tap(self.cx + 2, self.cy + 1)
        expect(self.page.locator('#zoomlevel')).to_have_text('2.5×')
        self.assertEqual(self.inputs(), [])


if __name__ == '__main__':
    import unittest
    unittest.main()
