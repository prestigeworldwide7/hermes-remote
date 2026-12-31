"""What the server asks of cua-driver must be something the driver accepts.

The driver's input tools refuse any argument they do not declare
(`additionalProperties: false`). A phone action that forwards one extra field is
therefore not degraded but dead: swipe-to-scroll sent the frame's capture_id to
`scroll`, which does not take one, and every scroll came back "desktop input
failed". Nothing offline noticed, because the stand-in driver accepted anything.

DRIVER below is the argument list each tool declares, recorded from the installed
driver's `tools/list` (cua-driver 0.52.0). No real driver is used here.
"""
import io
import json
import re
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock

import server

COMMON = {'delivery_mode', 'pid', 'post_action_wait', 'scope', 'session', 'target', 'window_id'}
DRIVER = {
    'click': dict(required=set(), args=COMMON | {'action', 'button', 'capture_id', 'count', 'debug_image_out',
                                                 'element_token', 'from_zoom', 'modifier', 'x', 'y'}),
    'scroll': dict(required={'direction'}, args=COMMON | {'amount', 'by', 'direction', 'element_token', 'x', 'y'}),
    'drag': dict(required={'from_x', 'from_y', 'to_x', 'to_y'},
                 args=COMMON | {'button', 'duration_ms', 'from_x', 'from_y', 'from_zoom', 'modifier', 'steps', 'to_x', 'to_y'}),
    'press_key': dict(required={'key'}, args=COMMON | {'element_token', 'key', 'modifiers', 'x', 'y'}),
    'type_text': dict(required={'text'}, args=COMMON | {'delay_ms', 'element_token', 'text', 'x', 'y'}),
    'hotkey': dict(required={'keys'}, args=COMMON | {'keys', 'x', 'y'}),
}
ENUMS = {'scope': {'window', 'desktop'}, 'delivery_mode': {'background', 'foreground'},
         'button': {'left', 'right', 'middle'}, 'direction': {'up', 'down', 'left', 'right'}}

# Every body the panel sends to /input, as index.html builds it.
PANEL = {
    'tap': {'action': 'click', 'scope': 'desktop', 'x': 500, 'y': 313, 'capture_id': 'cap-1'},
    'double-tap': {'action': 'click', 'scope': 'desktop', 'x': 500, 'y': 313, 'capture_id': 'cap-1', 'count': 2},
    'touch and hold': {'action': 'click', 'scope': 'desktop', 'x': 500, 'y': 313, 'capture_id': 'cap-1', 'button': 'right'},
    'tap without frame metadata': {'action': 'click_at', 'x': 720, 'y': 450},
    'command-tap': {'action': 'click', 'scope': 'desktop', 'x': 500, 'y': 313, 'capture_id': 'cap-1', 'modifier': ['cmd']},
    'shift-tap without frame metadata': {'action': 'click_at', 'x': 720, 'y': 450, 'modifier': ['shift']},
    'command-drag': {'action': 'drag', 'scope': 'desktop', 'from_x': 100, 'from_y': 100, 'to_x': 300, 'to_y': 200,
                     'capture_id': 'cap-1', 'duration_ms': 400, 'modifier': ['cmd', 'shift']},
    'swipe': {'action': 'scroll', 'scope': 'desktop', 'x': 500, 'y': 313, 'direction': 'down', 'amount': 3, 'capture_id': 'cap-1'},
    'drag': {'action': 'drag', 'scope': 'desktop', 'from_x': 100, 'from_y': 100, 'to_x': 300, 'to_y': 200,
             'capture_id': 'cap-1', 'duration_ms': 400},
    'live typing': {'action': 'type_into_focused', 'scope': 'desktop', 'text': 'fixture', 'secure': True},
    'requested field': {'action': 'type', 'scope': 'desktop', 'text': 'fixture', 'secure': True},
    'key': {'action': 'key', 'scope': 'desktop', 'key': 'return'},
    'shortcut': {'action': 'key', 'scope': 'desktop', 'key': 'c', 'modifiers': ['cmd']},
}


class Recorder:
    def __init__(self):
        self.calls = []

    def call(self, tool, args):
        self.calls.append((tool, dict(args)))
        return {'ok': True}

    def desktop_frame(self, size):
        return b'', 'cap-fresh', 1000, 625


def dispatch(body):
    handler, driver = Mock(), Recorder()
    handler.session.driver = driver
    handler.session.viewport.screen_w, handler.session.viewport.screen_h = 1440, 900
    server.Handler._dispatch(handler, body['action'], body)
    return driver.calls


class DriverContract(unittest.TestCase):
    def test_every_phone_action_sends_only_arguments_the_driver_declares(self):
        for name, body in PANEL.items():
            with self.subTest(gesture=name):
                calls = dispatch(body)
                self.assertTrue(calls, 'the action reached the driver')
                for tool, args in calls:
                    spec = DRIVER[tool]
                    self.assertEqual(set(args) - spec['args'], set(), f'{tool} refuses undeclared arguments')
                    self.assertEqual(spec['required'] - set(args), set())
                    for key, allowed in ENUMS.items():
                        if key in args:
                            self.assertIn(args[key], allowed)
                    for key in ('x', 'y', 'from_x', 'from_y', 'to_x', 'to_y', 'amount', 'count', 'duration_ms'):
                        if key in args:
                            self.assertIs(type(args[key]), int)

    def test_the_list_above_covers_every_action_the_panel_can_send(self):
        html = (Path(__file__).resolve().parents[1] / 'index.html').read_text()
        sent = set(re.findall(r'action:\s*"([a-z_]+)"', html)) - {'take_over', 'hand_back', 'pause', 'end_session'}
        self.assertTrue(sent)
        self.assertEqual(sent - {body['action'] for body in PANEL.values()}, set(),
                         'a new panel action needs a row in PANEL so its driver arguments are checked')
        self.assertLessEqual(sent, server.INPUT_ACTIONS)

    def test_click_keeps_the_capture_id_and_scroll_and_drag_do_not_forward_it(self):
        (_, click), = dispatch(PANEL['tap'])
        self.assertEqual(click['capture_id'], 'cap-1')   # the one tool that binds a point to a frame
        for name in ('swipe', 'drag'):
            (_, args), = dispatch(PANEL[name])
            self.assertNotIn('capture_id', args)

    def test_scroll_is_bounded_and_takes_only_real_directions(self):
        (_, args), = dispatch({**PANEL['swipe'], 'amount': 10_000})
        self.assertEqual(args['amount'], 50)
        (_, args), = dispatch({**PANEL['swipe'], 'amount': 0})
        self.assertEqual(args['amount'], 1)
        for bad in ('sideways', '', None, ['down'], {'a': 1}):
            with self.subTest(direction=bad), self.assertRaises(server.DriverError):
                dispatch({**PANEL['swipe'], 'direction': bad})


class HeldModifiers(unittest.TestCase):
    """⌘-tap and ⇧-tap select several items: the held keys travel with the pointer action."""

    def test_a_held_key_reaches_every_pointer_action(self):
        for name, held in (('command-tap', ['cmd']), ('shift-tap without frame metadata', ['shift']),
                           ('command-drag', ['cmd', 'shift'])):
            with self.subTest(gesture=name):
                tool, args = dispatch(PANEL[name])[-1]
                self.assertEqual(args['modifier'], held)
                self.assertEqual(args['delivery_mode'], 'foreground')   # the driver requires it for a modified click
        tool, args = dispatch({**PANEL['double-tap'], 'action': 'double_click', 'modifier': ['alt']})[-1]
        self.assertEqual((tool, args['count'], args['modifier']), ('click', 2, ['alt']))

    def test_without_a_held_key_nothing_is_added(self):
        for name in ('tap', 'tap without frame metadata', 'drag', 'touch and hold'):
            self.assertNotIn('modifier', dispatch(PANEL[name])[-1][1])
        self.assertNotIn('modifier', dispatch({**PANEL['tap'], 'modifier': []})[-1][1])

    def test_only_real_modifier_keys_are_forwarded_and_each_once(self):
        tool, args = dispatch({**PANEL['tap'], 'modifier': ['shift', 'cmd', 'shift', 'option', 'ctrl']})[-1]
        self.assertEqual(args['modifier'], ['shift', 'cmd', 'option', 'ctrl'])
        for bad in ('cmd', ['fn'], ['cmd', 'return'], ['CMD'], [1], [['cmd']], {'cmd': True}, ['cmd'] * 9, None, 0):
            with self.subTest(modifier=bad):
                handler, driver = Mock(), Recorder()
                handler.session.driver = driver
                if bad in (None, 0):
                    server.Handler._dispatch(handler, 'click', {**PANEL['tap'], 'modifier': bad})
                    self.assertNotIn('modifier', driver.calls[-1][1])
                    continue
                with self.assertRaises(server.DriverError):
                    server.Handler._dispatch(handler, 'click', {**PANEL['tap'], 'modifier': bad})
                self.assertEqual(driver.calls, [], 'a click with an unknown key held is not sent bare')


class FailureIsNamedNotQuoted(unittest.TestCase):
    """A failed input says which kind of action failed, and nothing the driver or the phone said."""

    def post(self, body, failure):
        h = Mock()
        h.path, h.verbose = '/input', True
        h.headers = {'Content-Length': str(len(json.dumps(body)))}
        h.rfile = io.BytesIO(json.dumps(body).encode())
        h.client_address = ('127.0.0.1', 1)
        h.session.locked_out.return_value = h.session.expired.return_value = False
        h.session.ending.is_set.return_value = False
        h.session.lock = threading.Lock()
        h.session.supervisor = None
        h.session.control.get.return_value = {'mode': 'human', 'agent_paused': True}
        h._actor.return_value = 'human'
        h._client_ip.return_value = '127.0.0.1'
        h._dispatch.side_effect = failure
        self.dispatched = h._dispatch
        h._log_action = lambda kind, extra=None: server.Handler._log_action(h, kind, extra)
        err = io.StringIO()
        with redirect_stderr(err):
            server.Handler.do_POST(h)
        return h._json.call_args.args, err.getvalue()

    def test_a_failed_action_is_logged_by_kind_without_any_of_its_content(self):
        secret = 'fixture-secret-text'
        reply, log = self.post({'action': 'type_into_focused', 'text': secret, 'secure': True},
                               server.DriverError('driver said: ' + secret))
        self.dispatched.assert_called_once()              # the failure is the driver's, not this fixture's
        self.assertEqual(reply, (502, {'error': 'desktop input failed'}))
        self.assertIn('"kind": "input_failed"', log)
        self.assertIn('"action": "type_into_focused"', log)
        self.assertIn('"error": "DriverError"', log)
        self.assertNotIn(secret, log)

    def test_an_unknown_action_name_is_never_echoed_into_the_log(self):
        reply, log = self.post({'action': 'fixture-injected\nname'}, server.DriverError('unknown action'))
        self.assertEqual(reply[0], 502)
        self.assertIn('"action": "other"', log)
        self.assertNotIn('fixture-injected', log)


if __name__ == '__main__':
    unittest.main()