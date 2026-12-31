"""The phone takeover must fence the Hermes agent's own desktop lease.

Never touches the real ~/.hermes lease: unit tests use a fake, and the
integration test runs Hermes' real lease code against a temporary home.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_lease  # noqa: E402
from server import ControlState  # noqa: E402


class FakeLease:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def pause_agent(self, reason=''):
        self.calls.append(('pause', reason)); return self.ok

    def resume_agent(self):
        self.calls.append(('resume',)); return True


class ControlStateFence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.control = ControlState(Path(self.tmp.name) / 'ctl.json')

    def test_no_bridge_reports_unknown_and_changes_nothing(self):
        self.control.set(mode='human')
        self.assertIsNone(self.control.get()['agent_paused'])

    def test_takeover_pauses_before_publish_and_handback_resumes(self):
        lease = FakeLease(); self.control.attach_lease(lease)
        self.assertEqual(lease.calls, [('resume',)])  # starts as agent: lease brought in line
        seen = []
        orig = lease.pause_agent
        lease.pause_agent = lambda reason='': (seen.append(self.control.state['mode']), orig(reason))[1]
        self.control.set(mode='human')
        self.assertEqual(seen, ['agent'], 'agent must be fenced before human ownership is published')
        self.assertTrue(self.control.get()['agent_paused'])
        self.control.set(mode='human')  # no transition: no second lease write
        self.assertEqual(sum(c[0] == 'pause' for c in lease.calls), 1)
        token = self.control.request_human('Sign in to the bank site')['resume_token']
        self.assertEqual(lease.calls[-1][0], 'pause')  # awaiting_human is still the human's turn
        self.assertTrue(self.control.complete(token))
        self.assertEqual(lease.calls[-1], ('resume',))
        self.assertFalse(self.control.get()['agent_paused'])

    def test_lease_follows_driving_not_legacy_mode(self):
        lease = FakeLease(); self.control.attach_lease(lease)
        self.control.set(mode='human', human_driving=True)
        self.assertEqual(lease.calls[-1][0], 'pause')
        self.control.set(mode='human', human_driving=False)  # handed back: nobody driving
        self.assertEqual(lease.calls[-1], ('resume',))
        self.control.set(mode='human')  # a plain mode change follows the mode again
        self.assertEqual(lease.calls[-1][0], 'pause')

    def test_failed_fence_is_reported_and_retried(self):
        lease = FakeLease(ok=False); self.control.attach_lease(lease)
        self.control.set(mode='human')
        self.assertIs(self.control.get()['agent_paused'], False)
        lease.ok = True
        self.control.set(mode='human')  # same owner, but the fence is retried
        self.assertTrue(self.control.get()['agent_paused'])

    def test_teardown_releases(self):
        lease = FakeLease(); self.control.attach_lease(lease); self.control.set(mode='human')
        self.control.release_lease()
        self.assertEqual(lease.calls[-1], ('resume',))
        self.assertIsNone(self.control.lease)


class Helper(unittest.TestCase):
    def test_missing_runtime_fails_closed_without_raising(self):
        lease = agent_lease.AgentLease(src=Path('/nonexistent'), python=Path('/nonexistent/python3'))
        self.assertFalse(lease.pause_agent())
        self.assertFalse(lease.resume_agent())

    @unittest.skipUnless(agent_lease._python() and agent_lease.HERMES_SRC.is_dir(), 'Hermes runtime not installed')
    def test_real_hermes_lease_code_against_temporary_home(self):
        with tempfile.TemporaryDirectory() as home:
            lease = agent_lease.AgentLease(home=Path(home))
            self.assertTrue(lease.pause_agent('owner typing'))
            data = json.loads((Path(home) / 'bot-desktop' / 'lease.json').read_text())
            self.assertEqual((data['holder'], data['viewer_id']), ('human', agent_lease.VIEWER_ID))
            self.assertTrue(lease.resume_agent())
            data = json.loads((Path(home) / 'bot-desktop' / 'lease.json').read_text())
            self.assertEqual(data['holder'], 'agent')
        self.assertNotEqual(Path(home), Path.home() / '.hermes')


if __name__ == '__main__':
    unittest.main()
