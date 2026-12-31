"""Selecting several items from the phone: a held ⌘ or ⇧ rides on each tap.

Real panel in a real browser at phone size, no server and no desktop.
Run: uv run --offline --with playwright python -m unittest tests/test_multi_select.py
"""
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect

from test_takeover_ux import PhoneFixture


class HeldKeys(PhoneFixture):
    def setUp(self):
        super().setUp()
        self.owner = {'mode': 'human'}
        self.open()
        expect(self.page.locator('#modeText')).to_contain_text('You have control')
        self.stage = self.page.locator('#stage')
        expect(self.page.locator('#screen')).to_have_attribute('src', __import__('re').compile('^blob:'))

    def tap_screen(self, dx):
        box = self.stage.bounding_box()
        self.page.touchscreen.tap(box['x'] + box['width'] / 2 + dx, box['y'] + box['height'] / 2)

    def inputs(self):
        return [payload for path, payload in self.posts if path == '/input']

    def test_the_held_keys_are_offered_while_driving_without_raising_the_keyboard(self):
        row = self.page.locator('#modrow')
        expect(row).to_be_visible()
        for key in ('cmd', 'shift', 'alt', 'ctrl'):
            expect(row.locator(f'[data-hold={key}]')).to_be_enabled()
        expect(self.page.locator('#keyrow')).to_be_hidden()
        expect(self.page.locator('#doneBtn')).to_be_visible()      # nothing was pushed off the dock
        box, dock = row.bounding_box(), self.page.locator('#mode').bounding_box()
        self.assertLessEqual(box['x'] + box['width'], dock['x'] + dock['width'] + 0.5)

    def test_command_stays_held_across_taps_until_it_is_tapped_again(self):
        cmd = self.page.locator('#modrow [data-hold=cmd]')
        cmd.tap()
        expect(cmd).to_have_attribute('aria-pressed', 'true')
        expect(self.page.locator('#modHint')).to_contain_text('held')
        for dx in (-60, 0, 60):
            self.tap_screen(dx)
            self.page.wait_for_timeout(450)                          # three taps, not a double-tap
        expect(cmd).to_have_attribute('aria-pressed', 'true')
        cmd.tap()
        expect(cmd).to_have_attribute('aria-pressed', 'false')
        self.tap_screen(30)
        self.page.wait_for_timeout(300)
        sent = self.inputs()
        self.assertEqual([p.get('modifier') for p in sent], [['cmd'], ['cmd'], ['cmd'], None])
        self.assertTrue(all(p['action'] in ('click', 'click_at') for p in sent))

    def test_shift_and_command_can_be_held_together(self):
        self.page.locator('#modrow [data-hold=shift]').tap()
        self.page.locator('#modrow [data-hold=cmd]').tap()
        self.tap_screen(0)
        self.page.wait_for_timeout(300)
        self.assertEqual(self.inputs()[0]['modifier'], ['shift', 'cmd'])

    def test_handing_back_releases_the_keys_and_the_row_goes_away(self):
        cmd = self.page.locator('#modrow [data-hold=cmd]')
        cmd.tap()
        expect(cmd).to_have_attribute('aria-pressed', 'true')
        self.owner = {'mode': 'agent'}
        expect(self.page.locator('#modrow')).to_be_hidden()
        expect(cmd).to_have_attribute('aria-pressed', 'false')

    def test_the_keyboard_key_row_and_the_tap_row_show_the_same_key(self):
        self.page.locator('#modrow [data-hold=cmd]').tap()
        self.page.locator('#kbBtn').tap()
        expect(self.page.locator('#kbin')).to_be_focused()
        expect(self.page.locator('#modrow')).to_be_hidden()         # one set of keys at a time
        expect(self.page.locator('#keys [data-mod=cmd]')).to_have_attribute('aria-pressed', 'true')


class FieldPolling(PhoneFixture):
    """A slow Mac must not collect a pile of unanswered field reads."""

    def setUp(self):
        super().setUp()
        self.owner = {'mode': 'human'}
        self.held = []

    def route(self, route):
        url = urlsplit(route.request.url)
        if url.path == '/fields':
            self.reads.append(url.path)
            self.held.append(route)
            return
        return super().route(route)

    def test_one_field_read_at_a_time(self):
        self.open()
        expect(self.page.locator('#modeText')).to_contain_text('You have control')
        self.page.wait_for_timeout(3200)                             # three poll periods
        self.assertEqual(len(self.held), 1, 'no second read is sent while the first is unanswered')
        self.held[0].fulfill(json={'ok': True, 'fields': [], 'age_ms': 0})
        self.page.wait_for_function('true')
        self.page.wait_for_timeout(1200)
        self.assertEqual(len(self.held), 2, 'polling resumes once the read is answered')
        for route in self.held[1:]:
            route.fulfill(json={'ok': True, 'fields': []})


if __name__ == '__main__':
    unittest.main()
