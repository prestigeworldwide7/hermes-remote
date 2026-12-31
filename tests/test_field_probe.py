"""Reading the Mac's text fields must never hold up a tap or a frame.

The panel polls /fields so a tap can raise the phone keyboard. That read walks
the frontmost window's accessibility tree, which takes a second or more on a
busy Mac. It used to run on the one driver pipe that also carries screen
captures and input, once per poll, with polls overlapping: taps and frames
queued behind it until the phone gave up ("Delivery not confirmed", "Screen
unavailable"). No real driver, screen or accessibility server is used here.
"""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlparse

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import server  # noqa: E402

WINDOW = {'layer': 0, 'is_on_screen': True, 'on_current_space': True, 'pid': 7, 'window_id': 70, 'z_index': 1}
FIELD = {'role': 'AXTextField', 'label': 'Search', 'frame': {'x': 10, 'y': 20, 'w': 200, 'h': 24}}


class Pipe:
    """A driver with one pipe: a call holds it for as long as the call takes, as CuaDriver does."""

    def __init__(self, gate=None):
        self.lock = threading.Lock()
        self.gate = gate              # a walk waits here, as a slow accessibility tree would
        self.calls = []
        self.entered = threading.Event()

    def call(self, tool, args):
        with self.lock:
            self.calls.append((tool, dict(args)))
            if tool == 'list_windows':
                return {'windows': [] if 'pid' in args else [WINDOW]}
            if tool == 'get_window_state':
                self.entered.set()
                if self.gate is not None:
                    self.gate.wait(5)
                return {'elements': [FIELD, {'role': 'AXButton', 'frame': {'x': 1, 'y': 1, 'w': 9, 'h': 9}}]}
            return {'ok': True}

    def desktop_frame(self, size):
        with self.lock:
            return b'png', 'cap-1', 1000, 625

    def walks(self):
        return [args for tool, args in self.calls if tool == 'get_window_state']


def handler(control, fields):
    h = Mock()
    h.session.driver = control
    h.session.fields = fields
    h.session.viewport.screen_w, h.session.viewport.screen_h = 1440, 900
    return h


def get_fields(h):
    server.Handler._read_route(h, '/fields', urlparse('/fields?t=1'))
    code, payload = h._json.call_args.args
    return code, payload


class FieldsStayOffTheControlPipe(unittest.TestCase):
    def setUp(self):
        self.addCleanup(lambda: setattr(server, '_LOGINWINDOW', {'pids': [], 'at': 0.0}))
        server._LOGINWINDOW.update(pids=[1], at=time.monotonic())   # no pgrep in a unit test

    def test_fields_are_read_through_their_own_driver(self):
        control, own = Pipe(), Pipe()
        code, payload = get_fields(handler(control, server.FieldProbe(own)))
        self.assertEqual(code, 200)
        self.assertEqual(payload['fields'], [{'x': 10.0, 'y': 20.0, 'w': 200.0, 'h': 24.0,
                                              'role': 'AXTextField', 'secure': False, 'label': 'Search'}])
        self.assertEqual(control.calls, [], 'the pipe that carries taps and frames was not used')
        self.assertTrue(own.walks())

    def test_a_tap_and_a_frame_do_not_wait_for_a_slow_walk(self):
        gate = threading.Event()
        control, own = Pipe(), Pipe(gate)
        h = handler(control, server.FieldProbe(own))
        poll = threading.Thread(target=get_fields, args=(h,), daemon=True)
        poll.start()
        self.assertTrue(own.entered.wait(2), 'the walk is in flight')
        done = []

        def tap():
            server.Handler._dispatch(h, 'click', {'action': 'click', 'x': 5, 'y': 5, 'capture_id': 'cap-1'})
            control.desktop_frame(1000)
            done.append(True)

        worker = threading.Thread(target=tap, daemon=True)
        worker.start()
        worker.join(1)
        try:
            self.assertEqual(done, [True], 'the tap and the frame finished while the walk was still running')
        finally:
            gate.set()
            poll.join(2)

    def test_overlapping_polls_share_one_walk(self):
        gate = threading.Event()
        own = Pipe(gate)
        probe = server.FieldProbe(own)
        results = []
        polls = [threading.Thread(target=lambda: results.append(probe.read()), daemon=True) for _ in range(6)]
        polls[0].start()
        self.assertTrue(own.entered.wait(2))
        for poll in polls[1:]:
            poll.start()
        time.sleep(0.05)
        gate.set()
        for poll in polls:
            poll.join(2)
        self.assertEqual(len(own.walks()), 1, 'six polls, one accessibility walk')
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r['fields'] == results[0]['fields'] and r['fields'] for r in results))

    def test_a_poll_reports_how_old_its_answer_is(self):
        clock = [100.0]
        probe = server.FieldProbe(Pipe(), clock=lambda: clock[0])
        first = probe.read()
        self.assertEqual(first['age_ms'], 0)
        self.assertNotIn('focus', first, 'the panel never read it; it cost a second walk per poll')

    def test_one_walk_per_poll_and_it_is_bounded(self):
        own = Pipe()
        server.FieldProbe(own).read()
        walk, = own.walks()
        self.assertEqual(walk['include_screenshot'], False)
        self.assertLessEqual(walk['timeout_ms'], 1200)
        self.assertNotIn('since', walk)

    def test_a_failed_walk_answers_empty_and_the_next_poll_walks_again(self):
        own = Pipe()
        original = own.call
        own.call = Mock(side_effect=server.DriverError('fixture: driver gone'))
        probe = server.FieldProbe(own)
        self.assertEqual(probe.read()['fields'], [])
        own.call = original
        self.assertTrue(probe.read()['fields'])

    def test_a_walk_never_overlaps_a_permission_prompt_press(self):
        # consent.py: an accessibility read that overlaps a press can swallow it.
        ax = threading.RLock()
        own = Pipe()
        probe = server.FieldProbe(own, ax=ax)
        held, release = threading.Event(), threading.Event()

        def press():
            with ax:
                held.set()
                release.wait(5)

        presser = threading.Thread(target=press, daemon=True)
        presser.start()
        self.assertTrue(held.wait(2))
        poll = threading.Thread(target=probe.read, daemon=True)
        poll.start()
        time.sleep(0.1)
        self.assertEqual(own.walks(), [], 'no walk while the press holds the accessibility server')
        release.set()
        poll.join(2)
        presser.join(2)
        self.assertEqual(len(own.walks()), 1)


class SessionWiring(unittest.TestCase):
    def test_the_session_gives_field_reads_a_driver_of_their_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = server.Session('t' * 43, 60, 60, control_path=str(Path(tmp) / 'control.json'))
            self.assertIsInstance(session.fields, server.FieldProbe)
            self.assertIsNot(session.fields.driver, session.driver)
            self.assertIs(session.fields.ax, session.consent.press_window())


if __name__ == '__main__':
    unittest.main()