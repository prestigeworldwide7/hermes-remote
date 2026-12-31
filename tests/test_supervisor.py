"""Authority tests; fixture clock and capture/input only, never the desktop."""
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import server


@pytest.fixture
def env(tmp_path):
    import supervisor
    control = server.ControlState(tmp_path / 'owner')
    clock = Mock(return_value=100.0)
    capture = Mock(return_value=(b'synthetic pixels', 'image/png'))
    send = Mock()
    model = supervisor.Supervisor(control, threading.RLock(), capture=capture, send=send,
                                  clock=clock, audit=Mock())
    return model, clock, capture, send


def cmd(model, op, role='companion', **fields):
    return model.request(role, {'op': op, **fields})


def test_done_allows_new_explicit_task_but_not_replay_or_expired_session(env):
    model, _, capture, send = env
    cmd(model,'set_task',task='first task')
    original = drive(model)
    done = cmd(model,'finish','agent',epoch=original)['state']['epoch']
    assert not cmd(model,'hand_back',epoch=done)['ok']
    assert not cmd(model,'set_task',task='missing epoch')['ok']
    assert not cmd(model,'set_task','agent',epoch=done,task='not owner')['ok']
    parked = cmd(model,'set_task',epoch=done,task='second task')['state']
    assert parked['phase']=='PAUSED' and parked['task']=='second task' and parked['epoch']!=done
    assert not parked['monitor_healthy'] and not cmd(model,'hand_back',epoch=parked['epoch'])['ok']
    second = drive(model)
    assert not cmd(model,'frame','agent',epoch=original)['ok']
    assert cmd(model,'finish','agent',epoch=second)['ok']
    assert cmd(model,'take_control')['state']['phase']=='USER_DRIVING'
    assert not model.task
    model.ended = lambda: True
    closed=cmd(model,'status')['state']['epoch']
    assert not cmd(model,'set_task',epoch=closed,task='not after expiry')['ok']
    assert not cmd(model,'take_control')['ok']
    capture.assert_not_called(); send.assert_not_called()


def test_start_and_monitor_never_hand_back_on_their_own(env):
    model, clock, capture, send = env
    assert cmd(model, 'status')['state']['phase'] == 'PAUSED'
    assert not cmd(model, 'hand_back')['ok']
    assert cmd(model, 'monitor', healthy=True)['state']['phase'] == 'PAUSED'
    assert not cmd(model, 'hand_back', 'agent')['ok']
    state = cmd(model, 'hand_back')['state']
    assert state['phase'] == 'AGENT_DRIVING' and state['checking']
    assert model.control.get()['mode'] == 'agent'
    clock.return_value += 60
    assert cmd(model, 'monitor', healthy=True)['state']['phase'] == 'PAUSED'
    assert not cmd(model, 'frame', 'agent', epoch=state['epoch'])['ok']
    capture.assert_not_called(); send.assert_not_called()


ACTION = {'kind': 'click', 'x': .3, 'y': .6}


def drive(m):
    cmd(m, 'monitor', healthy=True)
    return cmd(m, 'hand_back')['state']['epoch']


def propose(m, epoch, action=None):
    frame = cmd(m, 'frame', 'agent', epoch=epoch)
    assert frame['ok'], frame
    ctx = dict(epoch=epoch, frame_id=frame['frame_id'])
    assert cmd(m, 'plan', 'agent', **ctx, summary='Inspect', step='Select item')['ok']
    return cmd(m, 'propose', 'agent', **ctx, action=action or ACTION, label='Select item')


@pytest.mark.parametrize('action',[ACTION, {'kind':'key','key':'Return'}, {'kind':'type','text':'fixture'}])
def test_exact_one_use_approval_with_fresh_replan(env, action):
    m, _, capture, send = env
    e = drive(m)
    pending = propose(m, e, action)['state']
    p = pending['pending']
    assert pending['phase'] == 'WAITING_FOR_USER' and p['action'] == action and not p['approved']
    assert not cmd(m, 'execute', 'agent', epoch=e, id=p['id'])['ok']
    assert not cmd(m, 'approve', 'agent', id=p['id'])['ok']
    resumed = cmd(m, 'approve', id=p['id'])['state']
    assert resumed['pending']['approved'] and resumed['epoch'] != e
    e = resumed['epoch']
    assert not cmd(m, 'execute', 'agent', epoch=e, id=p['id'])['ok']
    assert propose(m, e, action)['ok']
    assert cmd(m, 'execute', 'agent', epoch=e, id=p['id'])['ok']
    assert not cmd(m, 'execute', 'agent', epoch=e, id=p['id'])['ok']
    send.assert_called_once_with(action)
    assert capture.call_count >= 3


@pytest.mark.parametrize('change', ['image','action','physical','task','monitor','pause','stop','deny','execute_frame'])
def test_no_surviving_grant_on_change(env, change):
    m, _, capture, send = env
    p = propose(m, drive(m))['state']['pending']['id']
    if change == 'deny':
        assert cmd(m, 'deny', id=p)['ok']
        assert not cmd(m, 'approve', id=p)['ok']
        return
    e = cmd(m, 'approve', id=p)['state']['epoch']
    if change == 'image':
        capture.return_value = (b'changed', 'image/png')
        assert not cmd(m,'frame','agent',epoch=e)['ok']
    elif change == 'action':
        assert not propose(m, e, {'kind':'key','key':'Tab'})['ok']
    else:
        assert propose(m,e)['ok']
        if change == 'physical':
            assert cmd(m,'physical_input')['state']['phase'] == 'USER_DRIVING'
            cmd(m,'hand_back')
        elif change == 'task': cmd(m,'set_task',task='different')
        elif change == 'monitor': cmd(m,'monitor',healthy=False)
        elif change == 'execute_frame': capture.side_effect = RuntimeError('private')
        else: cmd(m,change)
    result = cmd(m,'execute','agent',epoch=e,id=p)
    assert not result['ok'] and result['state']['pending'] is None
    send.assert_not_called()


def test_stale_frame_without_plan_handoff_and_finish(env):
    m, _, _, send = env
    e = drive(m)
    old = cmd(m,'frame','agent',epoch=e)['frame_id']
    f = cmd(m,'frame','agent',epoch=e)['frame_id']
    assert not cmd(m,'plan','agent',epoch=e,frame_id=old,step='a',summary='b')['ok']
    assert not cmd(m,'propose','agent',epoch=e,frame_id=f,action=ACTION,label='test')['ok']
    h = dict(reason='Sign in', user_instruction='Sign in on the Mac', resume_plan='Check again')
    assert cmd(m,'handoff','agent',epoch=e,**h)['state']['handoff'] == h
    assert m.control.get()['mode'] == 'awaiting_human'
    e2 = cmd(m,'hand_back')['state']['epoch']
    assert not cmd(m,'finish','agent',epoch=e)['ok']
    assert cmd(m,'finish','agent',epoch=e2)['state']['phase'] == 'DONE'
    assert not cmd(m,'hand_back')['ok']
    send.assert_not_called()


@pytest.mark.parametrize('kind',['frame','execute'])
def test_takeover_during_privacy_check_discards_bytes_and_action(env,kind):
    m, _, capture, send = env
    e = drive(m)
    args = {}
    if kind=='execute':
        p=propose(m,e)['state']['pending']['id']
        e=cmd(m,'approve',id=p)['state']['epoch']
        assert propose(m,e)['ok']
        args['id']=p
    entered, release = threading.Event(), threading.Event()
    def block():
        entered.set(); assert release.wait(2)
        return b'synthetic pixels','image/png'
    capture.side_effect=block
    out=[]
    thread=threading.Thread(target=lambda: out.append(cmd(m,kind,'agent',epoch=e,**args)))
    thread.start(); assert entered.wait(1)
    assert cmd(m,'physical_input')['state']['phase']=='USER_DRIVING'
    cmd(m,'hand_back')
    release.set(); thread.join(2)
    assert not out[0]['ok'] and 'image' not in out[0]
    send.assert_not_called()


def test_execute_is_immutable_even_when_extra_action_supplied(env):
    m,_,_,send=env
    p=propose(m,drive(m))['state']['pending']['id']
    e=cmd(m,'approve',id=p)['state']['epoch']
    assert propose(m,e)['ok']
    assert not cmd(m,'execute','agent',epoch=e,id=p,action={'kind':'key','key':'other'})['ok']
    send.assert_not_called()


def test_failed_dispatch_has_fixed_audit_reason_and_cannot_be_replayed(env):
    m, _, _, send = env
    action={'kind':'type','text':'sensitive-fixture'}
    p=propose(m,drive(m),action)['state']['pending']['id']
    e=cmd(m,'approve',id=p)['state']['epoch']
    assert propose(m,e,action)['ok']
    send.side_effect=RuntimeError(action['text'])
    r=cmd(m,'execute','agent',id=p,epoch=e)
    assert not r['ok'] and r['state']['phase']=='PAUSED' and action['text'] not in repr(r)
    assert not cmd(m,'execute','agent',id=p,epoch=e)['ok']
    send.assert_called_once()
    for call in m.audit.call_args_list:
        event, meta = call.args
        assert event=='supervisor' and set(meta)=={'ts','epoch','op','result'}
        assert action['text'] not in repr(meta)


def test_handback_releases_the_hermes_agent_lease(tmp_path):
    """I'm done must let the Telegram agent act again, even though the
    supervised PAUSED phase keeps the legacy mode 'human'."""
    import supervisor
    calls = []

    class Lease:
        def pause_agent(self, reason=''): calls.append('pause'); return True
        def resume_agent(self): calls.append('resume'); return True

    control = server.ControlState(tmp_path / 'owner')
    control.attach_lease(Lease())
    model = supervisor.Supervisor(control, threading.RLock(), capture=Mock(), send=Mock(),
                                  clock=Mock(return_value=100.0), audit=Mock())
    model.legacy_control('human', 'take_over', {})
    assert control.get()['agent_paused'] is True and calls[-1] == 'pause'
    model.legacy_control('human', 'hand_back', {'resume_token': ''})
    assert model.phase == supervisor.PAUSED and control.get()['mode'] == 'human'
    assert calls[-1] == 'resume' and control.get()['agent_paused'] is False
    model.legacy_control('human', 'take_over', {})  # retaking fences again
    assert calls[-1] == 'pause' and control.get()['agent_paused'] is True
