"""Offline consent-button policy. No AppleScript runs and no dialog is touched."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import consent  # noqa: E402

KEYCHAIN = (
    'HOST|SecurityAgent\n'
    'BTN|2|Always Allow|598|321|104|26\n'
    'BTN|3|Deny|746|321|81|26\n'
    'BTN|4|Allow|837|321|81|26\n'
    'TXT|security wants to use your confidential information stored in '
    '“Chrome Safe Storage” in your keychain. Password:'
)
TCC = (
    'HOST|UserNotificationCenter\n'
    'BTN|1|Don’t Allow|300|200|90|26\n'
    'BTN|2|Allow|400|200|90|26\n'
    'TXT|Chrome would like to use your camera.'
)


class ExposedButtons(unittest.TestCase):
    def test_the_apple_scripts_compile(self):
        # A script that does not compile reports success while pressing
        # nothing, so the refusal route fails silently.
        import shutil
        import subprocess
        import tempfile
        compiler = shutil.which('osacompile')
        if not compiler:
            self.skipTest('osacompile is required')
        with tempfile.TemporaryDirectory() as tmp:
            for script in ('consent_find.applescript', 'consent_click.applescript'):
                with self.subTest(script=script):
                    out = Path(tmp) / (script + '.scpt')
                    result = subprocess.run([compiler, '-o', str(out), str(consent.HERE / script)],
                                           capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr[:400])

    def test_credential_prompt_offers_only_a_refusal(self):
        parsed = consent._parse(KEYCHAIN)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed['protected'])
        self.assertEqual([(b['name'], b['kind']) for b in parsed['buttons']], [('Deny', 'deny')])

    def test_ordinary_prompt_offers_both_choices_with_kinds(self):
        parsed = consent._parse(TCC)
        self.assertIsNotNone(parsed)
        self.assertFalse(parsed['protected'])
        self.assertEqual([(b['name'], b['kind']) for b in parsed['buttons']],
                         [('Don’t Allow', 'deny'), ('Allow', 'grant')])

    def test_a_notification_without_a_decision_is_not_a_prompt(self):
        self.assertIsNone(consent._parse('HOST|UserNotificationCenter\nBTN|1|Close|1|2|3|4\nTXT|hi'))
        self.assertIsNone(consent._parse('NONE'))


class Answering(unittest.TestCase):
    def probe(self, parsed):
        probe = Mock()
        # The prompt is gone once it has been answered: the first read sees
        # it, the read after the press does not.
        probe.detect_now.side_effect = [parsed, None]
        return probe

    def test_unavailable_verification_never_confirms_dismissal(self):
        parsed = consent._parse(KEYCHAIN)
        for count in (1, 2, 3):
            probe = Mock()
            probe.detect_now.side_effect = [parsed] * count + [{'broken': True}]
            with patch.object(consent, '_run_osascript', return_value='CLICKED|SecurityAgent|Deny'), patch.object(consent.time, 'sleep'):
                self.assertFalse(consent.answer(probe, 'Deny', False).ok)

    def test_a_refusal_needs_no_second_tap(self):
        parsed = consent._parse(KEYCHAIN)
        with patch.object(consent, '_run_osascript', return_value='CLICKED|SecurityAgent|Deny') as press, \
             patch.object(consent.time, 'sleep'):
            result = consent.answer(self.probe(parsed), 'Deny', False)
        self.assertTrue(result.ok, result.reason)
        # The press is pinned to the wording of the prompt that was shown.
        press.assert_called_once_with(consent.CLICK_SCRIPT, 'Deny', 'Chrome Safe Storage')

    def test_the_press_is_pinned_to_the_prompt_wording(self):
        self.assertEqual(consent._token('security wants to use your confidential '
                                         'information stored in “Chrome Safe Storage” in your '
                                         'keychain. Password:'), 'Chrome Safe Storage')
        self.assertEqual(consent._token('Chrome would like to use your camera.'), 'camera')
        self.assertEqual(consent._token('fixture'), 'fixture')
        self.assertEqual(consent._token(''), '')
        self.assertEqual(consent._token(None), '')

    def test_a_grant_on_a_credential_prompt_is_not_offered_or_pressed(self):
        parsed = consent._parse(KEYCHAIN)
        with patch.object(consent, '_run_osascript') as press:
            self.assertFalse(consent.answer(self.probe(parsed), 'Allow', True).ok)
            self.assertFalse(consent.answer(self.probe(parsed), 'Always Allow', True).ok)
        press.assert_not_called()

    def test_a_grant_elsewhere_still_needs_confirmation(self):
        parsed = consent._parse(TCC)
        with patch.object(consent, '_run_osascript') as press:
            result = consent.answer(self.probe(parsed), 'Allow', False)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'confirmation required')
        press.assert_not_called()

    def test_a_button_that_is_not_on_the_live_dialog_is_never_pressed(self):
        parsed = consent._parse(TCC)
        with patch.object(consent, '_run_osascript') as press:
            self.assertFalse(consent.answer(self.probe(parsed), 'Cancel', True).ok)
        press.assert_not_called()

    def test_nothing_open_means_nothing_pressed(self):
        with patch.object(consent, '_run_osascript') as press:
            self.assertFalse(consent.answer(self.probe(None), 'Deny', False).ok)
        press.assert_not_called()

    def test_a_prompt_that_survives_the_press_is_pressed_again(self):
        # Some alerts own a modal session and need a second press to
        # commit. The owner is not left staring at a dialog that was
        # reported as answered.
        parsed = consent._parse(KEYCHAIN)
        probe = Mock()
        probe.detect_now.side_effect = [parsed, parsed, parsed, None]
        with patch.object(consent, '_run_osascript',
                          return_value='CLICKED|SecurityAgent|Deny') as press, \
             patch.object(consent.time, 'sleep'):
            result = consent.answer(probe, 'Deny', False)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(press.call_count, 2)
        self.assertFalse(result.still_open)

    def test_a_prompt_that_never_goes_away_is_reported_as_still_open(self):
        parsed = consent._parse(KEYCHAIN)
        probe = Mock()
        probe.detect_now.return_value = parsed
        with patch.object(consent, '_run_osascript',
                          return_value='CLICKED|SecurityAgent|Deny') as press, \
             patch.object(consent.time, 'sleep'):
            result = consent.answer(probe, 'Deny', False)
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(result.still_open)
        self.assertGreaterEqual(press.call_count, 1)

    def test_a_failed_press_is_reported_rather_than_claimed(self):
        parsed = consent._parse(KEYCHAIN)
        with patch.object(consent, '_run_osascript', return_value='NO_DIALOG') as press, \
             patch.object(consent.time, 'sleep'):
            result = consent.answer(self.probe(parsed), 'Deny', False)
        self.assertFalse(result.ok)
        self.assertIn('did not accept', result.reason)


if __name__ == '__main__':
    unittest.main()
