"""Wire regressions for both the paired human and the legacy direct master."""
from http.client import HTTPConnection
import json
import threading
from contextlib import closing
from unittest.mock import Mock, patch

import pytest
import server


@pytest.fixture
def site(tmp_path):
    with patch.object(server,'Viewport'),patch.object(server,'CuaDriver') as drv:
        s = server.Session('fixture',600,600,str(tmp_path/'owner'))
        s.enable_supervision(capture=Mock(return_value=(b'fixture','image/png')),send=Mock())
    http = server.make_server(s,'127.0.0.1',0,False)
    t = threading.Thread(target=http.serve_forever,kwargs={'poll_interval':.01}); t.start()
    def http_call(path, body=None, headers=None):
        with closing(HTTPConnection(*http.server_address)) as c:
            c.request('POST' if body is not None else 'GET', path,
                      json.dumps(body) if body is not None else None, headers or {})
            r = c.getresponse()
            return r.status,json.loads(r.read()),r.headers
    try:
        ticket = http_call('/launch?t=fixture',{})[1]['ticket']
        cookie = http_call('/redeem',{'ticket':ticket})[2]['Set-Cookie'].split(';')[0]
        yield s,http_call,{'Cookie':cookie},drv.return_value
    finally:
        http.shutdown(); http.server_close(); t.join()


def test_owned_http_never_drives_or_observes_as_agent(site):
    s, req, human, driver = site
    s.supervisor.request('companion',{'op':'monitor','healthy':True})
    s.supervisor.request('companion',{'op':'hand_back'})
    for path in ['/fields','/focus','/consent','/view.jpg','/frame.jpg']:
        assert req(path+'?t=fixture')[0] in (403,409)
    assert req('/input?t=fixture',{'action':'type','text':'fixture'})[0] in (403,409)
    assert req('/control',{'action':'approve','id':'no'},human)[0] in (400,403)
    assert req('/control',{'action':'pause'},human)[0] == 200
    assert req('/control?t=fixture',{'action':'set_mode','mode':'agent'})[0] == 409
    assert not driver.mock_calls


def test_legacy_handoff_and_phone_input_roundtrip_share_authority(site):
    s, req, human, driver = site
    sup = s.supervisor
    def ui(op,**fields): return sup.request('companion',dict(op=op,**fields))
    ui('set_task',task='private-task-marker')
    ui('monitor',healthy=True); e=ui('hand_back')['state']['epoch']
    s.driver.call.return_value={'ok':True}
    _, content, _ = req('/status',headers=human)
    supervision = content['control']['supervision']
    assert set(supervision) == {'phase','epoch','summary','step','handoff','checking','capabilities'}
    assert 'private-task-marker' not in json.dumps(content)
    assert 'pause' in supervision['capabilities']
    asked=req('/control?t=fixture',dict(action='request_human',prompt='fixture step',secure=False))
    assert asked[0] == 200 and asked[1]['control']['secure'] is False
    assert req('/control',dict(action='take_over'),human)[1]['control']['mode'] == 'awaiting_human'
    assert req('/input',dict(action='key',key='Tab'),human)[0] == 200
    assert req('/control',dict(action='hand_back',resume_token='wrong'),human)[0] == 409
    accepted=req('/control',dict(action='hand_back',resume_token=asked[1]['control']['resume_token']),human)
    assert accepted[0] == 200 and accepted[1]['control']['supervision']['phase'] == 'PAUSED'
    parked=ui('status')['state']; assert parked['arm_requested']
    assert not sup.request('agent',dict(op='frame',epoch=parked['epoch']))['ok']
    ui('monitor',healthy=True)
    assert ui('hand_back',epoch=parked['epoch'])['state']['phase']=='AGENT_DRIVING'
    assert not sup.request('agent',dict(op='frame',epoch=e))['ok']
    assert req('/input',dict(action='key',key='Tab'),human)[0] == 409
    driver.call.assert_called_once()
