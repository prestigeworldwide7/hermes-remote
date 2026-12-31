"""Offline mobile UI, intercepted requests only. No live desktop, session or service."""
from pathlib import Path
import os
import unittest

from playwright.sync_api import expect
from test_takeover_ux import PhoneFixture



# Hand-drawn, fictional export window. This fixture must never load a real capture.
SAMPLE_FRAME = """<svg xmlns="http://www.w3.org/2000/svg" width="840" height="525" viewBox="0 0 840 525">
 <rect width="840" height="525" fill="#efba88"/><circle cx="638" cy="132" r="82" fill="#ffe7aa"/>
 <path d="M0 289Q114 282 254 162T499 159T840 218V525H0" fill="#c67e62"/>
 <path d="M0 194Q135 180 292 300T582 265T840 216V525H0" fill="#a4594d"/>
 <path d="M0 358Q168 214 361 335T689 330T840 323V525H0" fill="#684d4a"/>
 <path d="M0 403Q132 367 298 446T577 406T840 360V525H0" fill="#344546"/>
 <g font-family="Helvetica,Arial,sans-serif"><rect width="840" height="27" fill="#f4d7b9"/>
 <text x="21" y="19" font-size="13" font-weight="700" fill="#462e25">Studio</text><text x="80" y="19" font-size="13" fill="#462e25">File　 Edit　 View</text>
 <text x="823" y="19" text-anchor="end" font-size="12" fill="#462e25">Sample desktop</text>
 <rect x="194" y="105" width="452" height="309" rx="15" fill="#4a302c" opacity=".25"/>
 <rect x="194" y="99" width="452" height="309" rx="15" fill="#fff9ed"/>
 <path d="M194 140H646" stroke="#d6cdbd"/><g fill="#c7bba9"><circle cx="214" cy="119" r="5"/><circle cx="231" cy="119" r="5"/><circle cx="248" cy="119" r="5"/></g>
 <text x="420" y="125" text-anchor="middle" fill="#5b564d" font-size="15">Export</text>
 <text x="229" y="189" fill="#302e28" font-size="29" font-weight="700">Export document</text><text x="229" y="221" fill="#666056" font-size="17">Choose a format for the sample file.</text>
 <text x="230" y="264" font-size="13" fill="#635e55" font-weight="700">FORMAT</text>
 <rect x="229" y="275" width="382" height="44" rx="6" fill="#f0ecdf" stroke="#c6bdad"/><text x="244" y="304" font-size="21" fill="#37342e">PDF document</text><path d="m581 294 7 7 7-7" fill="none" stroke="#49483e" stroke-width="2"/>
 <rect x="495" y="344" width="116" height="41" rx="8" fill="#39594d"/><text x="554" y="371" text-anchor="middle" font-size="18" fill="white">Export</text></g>
 </svg>"""


class PhoneSupervision(PhoneFixture):
    def test_handoff_shows_reason_instruction_and_dedicated_done(self):
        self.owner = {'mode': 'awaiting_human', 'resume_token': 'test-request',
                      'supervision': {'phase': 'WAITING_FOR_USER', 'step': 'Choose an export format',
                                      'handoff': {'reason': 'There are two export formats.',
                                                  'user_instruction': 'Select PDF in the export window.'}}}
        self.open()
        expect(self.page.get_by_role('heading', name='Your Mac')).to_be_visible(timeout=1500)
        expect(self.page.locator('#stepText')).to_have_text('Choose an export format')
        expect(self.page.locator('#askReason')).to_have_text('There are two export formats.')
        expect(self.page.locator('#askPrompt')).to_have_text('Select PDF in the export window.')
        expect(self.page.locator('#askInput')).to_have_attribute('type', 'password')
        done = self.page.get_by_role('button', name='Done — hand back to Hermes')
        expect(done).to_be_enabled()
        expect(self.page.locator('#modeNote')).to_contain_text('local model on your Mac')
        self.owner = {'mode': 'agent'}
        done.tap()
        expect(self.page.locator('#modeText')).to_have_text('Hermes has control')
        self.assertEqual(self.posts, [('/control', {'action': 'hand_back', 'resume_token': 'test-request'})])
        expect(done).to_be_hidden()
    def test_paused_and_done_disable_stale_human_inputs_but_end_remains_available(self):
        self.owner = {'mode': 'human'}
        self.open()
        box = self.page.locator('#kbin')
        self.page.locator('#pasteBtn').tap()
        draft = self.page.locator('#pasteInput')
        draft.fill('synthetic draft')
        for phase, label, step in [('PAUSED', 'Paused', 'Waiting for the operator.'), ('DONE', 'Done', 'Export complete.')]:
            self.owner = {'mode': 'human', 'phase': phase, 'step': step}
            expect(self.page.locator('#modePill')).to_have_text(label, timeout=2500)
            expect(self.page.locator('#stepText')).to_have_text(step)
            expect(box).to_be_disabled()
            expect(draft).to_have_value('')
            expect(self.page.locator('#sheet')).to_be_hidden()
            expect(self.page.locator('#doneBtn')).to_be_hidden()
            expect(self.page.locator('#endBtn')).to_be_enabled()
            expect(self.page.get_by_role('button', name='Take control')).to_be_enabled()
            self.page.locator('#stage').tap()
        self.assertEqual(self.posts, [])

    def test_pending_model_approval_has_no_phone_operation(self):
        # Public projection deliberately omits private model proposals.
        self.owner = {'mode': 'human', 'supervision': {
            'phase': 'WAITING_FOR_USER', 'step': 'Review on the Mac', 'handoff': None}}
        self.open()
        expect(self.page.locator('#stepText')).to_have_text('Review on the Mac')
        expect(self.page.locator('#doneBtn')).to_be_hidden()
        expect(self.page.locator('#askInput')).to_be_hidden()
        expect(self.page.locator('#kbin')).to_be_disabled()
        self.assertEqual(self.page.get_by_role('button', name='Approve').count(), 0)
        self.assertEqual(self.page.get_by_role('button', name='Pause').count(), 0)
        self.assertEqual(self.posts, [])
    def test_pause_only_with_explicit_capability_and_takeover_from_pause(self):
        self.owner = {'mode': 'agent', 'supervision': {'phase': 'AGENT_DRIVING', 'step': 'Preparing export'}}
        self.open()
        pause = self.page.get_by_role('button', name='Pause', exact=True)
        expect(self.page.locator('#stepText')).to_have_text('Preparing export')
        expect(pause).to_be_hidden()
        self.owner['supervision']['capabilities'] = ['pause']
        expect(pause).to_be_enabled(timeout=2500)
        self.owner = {'mode': 'human', 'supervision': {'phase': 'PAUSED', 'capabilities': ['pause']}}
        pause.tap()
        expect(self.page.locator('#modePill')).to_have_text('Paused')
        expect(pause).to_be_hidden()
        self.owner = {'mode': 'human', 'supervision': {'phase': 'USER_DRIVING'}}
        self.page.get_by_role('button', name='Take control').tap()
        expect(self.page.locator('#kbin')).to_be_enabled()
        self.assertEqual(self.posts, [('/control', {'action': 'pause'}), ('/control', {'action': 'take_over'})])

    def test_keyboard_keeps_one_composer_during_handoff(self):
        self.owner = {'mode': 'awaiting_human', 'prompt': 'Complete the sample step'}
        self.open()
        expect(self.page.locator('#askInput')).to_be_visible()
        expect(self.page.locator('#keyrow')).to_be_hidden()   # one composer: the key row waits for the keyboard
        self.page.locator('#askInput').fill('fixture')
        self.page.locator('#askInput').press('Enter')
        expect(self.page.locator('#askInput')).to_have_value('')
        self.assertEqual(self.posts, [('/input', {'action':'type', 'scope':'desktop', 'secure':True, 'text':'fixture'})])

    def test_handoff_field_tap_raises_masked_keyboard_synchronously(self):
        self.owner = {'mode': 'awaiting_human', 'secure': False, 'prompt': 'Select the sample field'}
        self.page.route('**/fields?*', lambda r: r.fulfill(json={'fields': [
            {'x': 0, 'y': 0, 'w': 1440, 'h': 900, 'secure': True}]}))
        self.open()
        expect(self.page.locator('#dot')).to_have_class('live')
        expect(self.page.locator('#askInput')).to_have_attribute('type', 'text')
        self.page.locator('#stage').tap()
        box = self.page.locator('#kbin')
        expect(box).to_be_focused()
        expect(box).to_have_attribute('type', 'password')
        expect(self.page.locator('#askInput')).to_be_hidden()   # typing now goes to the tapped Mac field
        self.page.get_by_role('button', name='Requested field').tap()
        expect(self.page.locator('#askInput')).to_be_focused()
        self.assertEqual([payload['action'] for _, payload in self.posts], ['click_at'])

    def test_mobile_preview_layout(self):
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.page.route('**/frame.jpg?*', lambda r: r.fulfill(content_type='image/svg+xml', body=SAMPLE_FRAME))
        self.owner = {'mode': 'awaiting_human', 'supervision': {
            'phase': 'WAITING_FOR_USER', 'step': 'Export the sample document',
            'handoff': {'reason': 'The export format needs your choice.',
                        'user_instruction': 'Select PDF, then click Export on the Mac.'}}}
        self.open()
        expect(self.page.locator('#dot')).to_have_class('live')
        done = self.page.locator('#doneBtn')
        expect(done).to_be_in_viewport(ratio=1)
        expect(self.page.locator('#askInput')).to_be_in_viewport(ratio=1)
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)
        if os.environ.get('RENDER_PHONE_PREVIEW') == '1':
            dest = Path(__file__).resolve().parents[1] / 'docs' / 'phone-control-preview.png'
            dest.parent.mkdir(exist_ok=True)
            self.page.screenshot(path=dest, animations='disabled')


if __name__ == '__main__':
    unittest.main()