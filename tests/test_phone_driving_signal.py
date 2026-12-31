"""The Mac's control bar must not take pointer input while the owner drives from the phone.

The companion's bar floats above every window and is hidden from screen capture, so the
phone never sees it. A phone tap is real pointer input on the Mac: under the bar it was
swallowed (Chrome's tabs and address bar sit there), or could press a bar button unseen.
The coordinator therefore tells the companion when the phone is driving, and the
companion lets pointer input through for exactly that long.

Fixture clock, capture and input only; never the desktop.
"""
from http.client import HTTPConnection
import json
import threading
from contextlib import closing
from unittest.mock import Mock, patch

import pytest
import server
import supervisor


def make(tmp_path, phone):
    tmp_path.mkdir(exist_ok=True)
    control = server.ControlState(tmp_path / 'owner')
    return supervisor.Supervisor(control, threading.RLock(), capture=Mock(return_value=(b'px', 'image/png')),
                                 send=Mock(), clock=Mock(return_value=100.0), audit=Mock(), phone=phone)


def ui(model, op, **fields):
    return model.request('companion', {'op': op, **fields})['state']


def test_the_bar_yields_only_while_the_phone_is_attached_and_may_send_input(tmp_path):
    attached = Mock(return_value=True)
    model = make(tmp_path, attached)
    assert ui(model, 'take_control')['phase'] == 'USER_DRIVING'
    assert ui(model, 'status')['phone'] is True

    attached.return_value = False                      # the phone tab was closed or put away
    assert ui(model, 'status')['phone'] is False
    attached.return_value = True

    assert ui(model, 'pause')['phase'] == 'PAUSED'       # nobody is driving: the bar is the Mac's again
    assert ui(model, 'status')['phone'] is False
    ui(model, 'monitor', healthy=True)
    assert ui(model, 'hand_back')['phase'] == 'AGENT_DRIVING'
    assert ui(model, 'status')['phone'] is False
    assert ui(model, 'stop')['phase'] == 'DONE'
    assert ui(model, 'status')['phone'] is False


def test_an_agent_request_for_help_admits_the_phone_but_an_approval_never_does(tmp_path):
    model = make(tmp_path, Mock(return_value=True))
    ui(model, 'monitor', healthy=True)
    ui(model, 'hand_back')
    model.legacy_control('agent', 'request_human', {'prompt': 'fixture step', 'secure': False})
    state = ui(model, 'status')
    assert state['phase'] == 'WAITING_FOR_USER' and state['handoff'] and state['phone'] is True
    # An approval prompt is the same phase without a handoff. Its buttons are consent,
    # the phone may not send input then, and the bar must stay clickable on the Mac.
    model.handoff, model.pending = None, {'id': 'one', 'label': 'fixture', 'approved': False}
    assert model._state()['phone'] is False


def test_no_phone_and_a_failing_probe_both_leave_the_bar_alone(tmp_path):
    assert ui(make(tmp_path / 'a', lambda: False), 'take_control')['phone'] is False
    def broken(): raise RuntimeError('fixture')
    assert ui(make(tmp_path / 'b', broken), 'take_control')['phone'] is False
    control = server.ControlState(tmp_path / 'owner')    # the default: no probe at all
    plain = supervisor.Supervisor(control, threading.RLock(), capture=Mock(), send=Mock(), audit=Mock())
    assert ui(plain, 'take_control')['phone'] is False


def test_the_phone_view_of_the_state_does_not_grow(tmp_path):
    model = make(tmp_path, Mock(return_value=True))
    ui(model, 'take_control')
    assert 'phone' not in model.phone_control()['supervision']


@pytest.fixture
def site(tmp_path):
    with patch.object(server, 'Viewport'), patch.object(server, 'CuaDriver'):
        s = server.Session('fixture', 600, 600, str(tmp_path / 'owner'))
        s.enable_supervision(capture=Mock(return_value=(b'fixture', 'image/png')), send=Mock())
    http = server.make_server(s, '127.0.0.1', 0, False)
    t = threading.Thread(target=http.serve_forever, kwargs={'poll_interval': .01}); t.start()
    def call(path, body=None, headers=None):
        with closing(HTTPConnection(*http.server_address)) as c:
            c.request('POST' if body is not None else 'GET', path,
                      json.dumps(body) if body is not None else None, headers or {})
            r = c.getresponse()
            return r.status, r.read(), r.headers
    try:
        yield s, call
    finally:
        http.shutdown(); http.server_close(); t.join()


def companion_sees(s):
    return s.supervisor.request('companion', {'op': 'status'})['state']['phone']


def test_only_the_paired_phone_counts_as_attached_and_only_while_it_keeps_asking(site):
    s, call = site
    s.supervisor.request('companion', {'op': 'take_control'})
    assert s.control_view()['supervision']['phase'] == 'USER_DRIVING'
    assert not s.phone_attached() and companion_sees(s) is False

    # The local master (the agent, the launcher) is not a phone.
    assert call('/status?t=fixture')[0] == 200
    ticket = json.loads(call('/launch?t=fixture', {})[1])['ticket']
    assert not s.phone_attached() and companion_sees(s) is False
    # Neither is a stranger, nor a wrong cookie.
    assert call('/status')[0] == 401 and call('/status', headers={'Cookie': 'sess=nope'})[0] == 401
    assert not s.phone_attached()

    cookie = call('/redeem', {'ticket': ticket})[2]['Set-Cookie'].split(';')[0]
    assert not s.phone_attached()                         # pairing alone is not watching
    assert call('/status', headers={'Cookie': cookie})[0] == 200
    assert s.phone_attached() and companion_sees(s) is True

    with patch.object(server.time, 'monotonic', return_value=server.time.monotonic() + server.PHONE_ATTACHED_SECONDS + 1):
        assert not s.phone_attached() and companion_sees(s) is False
    assert s.phone_attached()

    # Handing back from the phone ends it at once, whatever the phone is still showing.
    assert call('/control', {'action': 'hand_back'}, {'Cookie': cookie})[0] == 200
    assert s.phone_attached() and companion_sees(s) is False
