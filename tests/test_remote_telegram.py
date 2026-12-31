"""Mock-only tests; never load gateway state, create a ticket, or contact Telegram."""
import importlib.util
import json
import inspect
import sqlite3
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1] / 'scripts/remote_telegram/__init__.py'
spec = importlib.util.spec_from_file_location('remote_telegram_test_plugin', PLUGIN)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
# Load the panel's real lifecycle by path, exactly as the plugin does, so the
# suite passes when this file is run directly (sys.path[0] is tests/, not the
# project root) and never depends on the caller's working directory.
_panel_spec = importlib.util.spec_from_file_location('test_panel_lifecycle',
                                                    Path(__file__).resolve().parents[1] / 'lifecycle.py')
PANEL = importlib.util.module_from_spec(_panel_spec)
_panel_spec.loader.exec_module(PANEL)
BASE = 'https://synthetic-host.test.ts.net:8443'
MASTER = 'M' * 43
TICKET = 'T' * 43
BOT = '555:' + 'B' * 35


def inbound():
    s = NS(platform=NS(value='telegram'), chat_id='111', chat_type='dm', user_id='111',
           message_id='444', thread_id='333', is_bot=False, profile=None,
           delivered_via_upstream_relay=False, profile_route_rejected=False)
    m = NS(text='/remote', chat=NS(id=111, type='private'), from_user=NS(id=111, is_bot=False),
           message_id=444, message_thread_id=333, is_topic_message=True, get_bot=lambda: NS(id=555),
           forward_origin=None, edit_date=None, sender_chat=None, via_bot=None)
    return NS(text='/remote', source=s, raw_message=m, message_id='444', internal=False,
              allow_gateway_control=True, edit_revision=None)


class Boundary(unittest.TestCase):
    def setUp(self):
        self.native = self.mock('native_message', return_value=True)
        self.config = self.mock('config', return_value=('111', {'111'}, BOT))
        self.bound = self.mock('bound', return_value=True)
        self.claim = self.mock('claim', return_value=True)
        self.page = self.mock('landing_bytes', return_value=b'<html><script>fetch("/redeem")</script></html>')
        self.prepare = self.mock('ensure_started')
        self.panel = self.mock('panel', return_value=(BASE, MASTER, 555, 'P', 777, 'T'))
        self.calls = []
        self.change = lambda x: x
        self.launch = (200, 'application/json', json.dumps({'ticket': TICKET, 'expires_in': 90}).encode())
        self.landing = (200, 'text/html', b'<html><script>fetch("/redeem")</script></html>')
        self.status = {'ok':True, 'control': {'mode': 'awaiting_human'}}
        self.network = self.mock('request', side_effect=self.respond)
        # The delivery worker runs off the update lane. Collect its threads so
        # a test can join them and assert on what was actually delivered.
        self.workers = []
        real_thread = threading.Thread

        def spawn_worker(*args, **kwargs):
            worker = real_thread(*args, **kwargs)
            self.workers.append(worker)
            return worker
        patcher = patch.object(p.threading, 'Thread', spawn_worker)
        self.addCleanup(patcher.stop)
        patcher.start()
        # The issuing lock is module-level and outlives one test. Release it
        # between tests so a case that never finished its worker cannot make
        # the next one look busy.
        def unlock():
            if p.ISSUING.locked():
                p.ISSUING.release()
        self.addCleanup(unlock)
        unlock()
        # The worker reports what the human was told. Capture it so a test
        # can assert on the outcome the way it did when delivery was inline.
        self.outcomes = []
        real_issue = p.issue

        def capture(target, watch):
            outcome = real_issue(target, watch)
            self.outcomes.append(outcome)
            return outcome
        patcher = patch.object(p, 'issue', side_effect=capture)
        self.addCleanup(patcher.stop)
        patcher.start()

    def settle(self):
        """Wait for every delivery worker to finish."""
        for worker in self.workers:
            if worker is threading.current_thread():
                continue
            worker.join(10)
            self.assertFalse(worker.is_alive(), 'the delivery worker did not finish')
        self.workers.clear()

    def mock(self, name, **kwargs):
        patcher = patch.object(p, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def respond(self, base, path, data=None, *, verify=None):
        if base == p.LOOP: verify()
        self.calls.append((base, path, data))
        if base == BASE and path == '/': return 401, 'application/json', b'{"error":"unauthorized"}'
        if base == BASE and path == '/open': return self.landing
        if base == p.LOOP and path == '/status?t=' + MASTER: return 200, 'application/json', json.dumps(self.status).encode()
        if base == p.LOOP and path == '/control?t=' + MASTER and data == {'action':'take_over'}:
            self.status['control']['mode']='human'; return 200,'application/json',json.dumps(self.status).encode()
        if base == p.LOOP and path == '/launch?t=' + MASTER and data == {}: return self.launch
        if base != 'https://api.telegram.org' or path != '/bot' + BOT + '/sendMessage': self.fail('unexpected request')
        # The shape Telegram really returns (verified live, 2026-12-10): a DM
        # topic receipt carries chat/date/entities/from/has_protected_content/
        # is_topic_message/message_id/message_thread_id/reply_markup/
        # reply_to_message/text, and NO link_preview_options key.
        result = {'ok': True, 'result': {'message_id': 123, 'chat': {'type': 'private', 'id': 111},
                  'text': p.CARD, 'reply_markup': data['reply_markup'], 'has_protected_content':True,
                  'entities': [{'type': 'bot_command', 'offset': 0, 'length': 7}],
                  **({'message_thread_id': data['message_thread_id']} if 'message_thread_id' in data else {}),
                  'reply_to_message': {'message_id': 444}}}
        return 200, 'application/json', json.dumps(self.change(result)).encode()

    def delivered(self):
        """What the user was told, or None when the card itself was delivered.

        The delivery worker reports the outcome as its own Telegram message
        once the tunnel is up, so the outcome is no longer the command's
        return value.
        """
        posted = [c[2] for c in self.calls if c[0] == p.TELEGRAM]
        for body in reversed(posted):
            if 'reply_markup' in body:
                return None  # the card
            return body['text']  # a plain status notice
        return None

    def cards(self):
        """Every card-shaped Telegram message that was actually sent.

        A card carries the one-use link. A plain notice carries only a
        status sentence, so "no card was sent" is the property that matters:
        no link ever reached the human.
        """
        return [c[2] for c in self.calls if c[0] == p.TELEGRAM and 'reply_markup' in c[2]]

    def links(self):
        """Every Telegram message that carried a link."""
        return [c for c in self.calls if c[0] == p.TELEGRAM and 'http' in str(c[2])]

    def invoke(self, e=None, args='', attest=True):
        e = e or inbound()
        if attest: p.observe(event=e)
        result = p.command(args, source=e.source, session_id='fake-session', session_key='fake-key', platform='telegram')
        self.settle()
        if result is not None:
            return result
        # The delivery worker reports the outcome once the tunnel is up.
        return self.outcomes[-1] if self.outcomes else None

    def test_the_link_is_delivered_off_the_update_lane(self):
        # Cloudflare publishes a Quick Tunnel's hostname minutes after the
        # connector registers. The command handler must return at once: the
        # Telegram adapter dispatches one chat's updates in order and treats a
        # chat with no dispatch progress for four heartbeats as wedged, so a
        # handler that waited for the provider would deafen the chat and get
        # the adapter rebuilt underneath it.
        released = []
        gate = threading.Event()
        def slow_start(notify=None):
            # The provider takes minutes to publish the name.
            gate.wait(5)
            released.append(True)
            return {'public_url': BASE, 'tunnel_pid': 777}
        self.prepare.side_effect = slow_start
        e = inbound()
        p.observe(event=e)
        result = p.command('', source=e.source, session_id='fake-session',
                            session_key='fake-key', platform='telegram')
        self.assertIsNone(result)  # returns before the tunnel is up
        self.assertFalse(self.cards())  # and before any card exists
        gate.set()
        self.settle()
        self.assertEqual(len(self.cards()), 1)  # the card arrives afterwards

    def test_a_second_remote_while_one_is_connecting_is_refused(self):
        # The issuing lock is held by the worker until it has delivered, so a
        # second /remote cannot start a second tunnel.
        def during_start(notify=None):
            self.assertIn('R5-BUSY', self.invoke())
            return {'public_url': BASE, 'tunnel_pid': 777}
        self.prepare.side_effect = during_start
        self.assertIsNone(self.invoke())
        self.assertEqual(len(self.cards()), 1)

    def test_only_fragment_delivered_to_verified_topic(self):
        self.assertIsNone(self.invoke())  # Direct send, no ordinary assistant reply.
        self.bound.assert_called_once_with('111', '333', 'fake-session', 'fake-key', native_key=None)
        body = self.calls[-1][2]
        self.assertEqual(body, {'chat_id': 111, 'protect_content':True, 'message_thread_id': 333, 'reply_parameters': {'message_id': 444,
             'allow_sending_without_reply': False}, 'text': p.CARD, 'link_preview_options': {'is_disabled': True},
             'reply_markup': {'inline_keyboard': [[{'text': p.LABEL, 'url': BASE + '/open#' + TICKET}]]}})
        self.assertEqual([(b, path) for b,path,_ in self.calls if b == BASE], [(BASE, '/'), (BASE, '/open')])
        self.assertNotIn(MASTER, str([c for c in self.calls if c[0] != p.LOOP]))
        self.assertEqual(sum(c[0] == 'https://api.telegram.org' for c in self.calls), 1)

    def test_no_gateway_receipt_and_spoofed_or_forwarded_requests_stop_before_panel(self):
        self.assertEqual(self.invoke(attest=False), p.REFUSED)
        self.native.return_value = False; self.assertEqual(self.invoke(), p.REFUSED); self.native.return_value = True
        self.assertEqual(self.invoke(args='222'), p.REFUSED)
        for target, k, v in [('raw_message','forward_origin', object()), ('raw_message','edit_date', object()),
             ('source','chat_type','group'), ('source','user_id','222'), ('source','message_id','999'),
             ('source','thread_id','888'), ('source','delivered_via_upstream_relay', True), ('source','profile','other'),
             ('raw_message','text','/remote 222'), ('raw_message','is_topic_message',False)]:
            with self.subTest(k=k):
                e = inbound(); setattr(getattr(e,target), k, v)
                self.assertEqual(self.invoke(e), p.REFUSED)
        self.config.return_value = ('222', {'111'}, BOT); self.assertEqual(self.invoke(), p.OWNER_ERROR)
        self.config.return_value = ('111', set(), BOT); self.assertEqual(self.invoke(), p.OWNER_ERROR)
        self.config.return_value = ('111', {'111'}, '222:'+ 'Z'*35); self.assertEqual(self.invoke(), p.OWNER_ERROR)
        self.config.return_value = ('111', {'111'}, BOT); self.bound.return_value = False
        self.assertEqual(self.invoke(), p.TOPIC_ERROR)
        self.prepare.assert_not_called(); self.panel.assert_not_called(); self.network.assert_not_called()

    def test_pre_send_errors_identify_failed_stage_without_exposing_values(self):
        self.assertIn('R1', self.invoke(attest=False))
        self.config.side_effect = ValueError('private marker')
        self.assertIn('R2', self.invoke()); self.config.side_effect = None
        self.bound.return_value = False
        self.assertIn('R3', self.invoke()); self.bound.return_value = True
        self.prepare.side_effect = RuntimeError('private marker')
        result = self.invoke(); self.assertIn('R5', result); self.assertNotIn('private marker', result)
        # No link and no value ever leaves the Mac on a refused request.
        self.assertFalse(self.links())
        self.assertNotIn('private marker', str(self.calls))

    def test_agent_yields_then_status_rechecked_before_issue(self):
        self.status['control']['mode']='agent'
        self.assertIsNone(self.invoke())
        self.assertEqual([k.split('?')[0] for b,k,_ in self.calls if b==p.LOOP], ['/status','/control','/status','/launch'])
        self.prepare.assert_called_once()

    def test_existing_human_and_pending_never_changed(self):
        for mode in ('human','awaiting_human'):
            self.calls.clear(); self.status['control']['mode']=mode; self.assertIsNone(self.invoke())
            self.assertEqual([k.split('?')[0] for b,k,_ in self.calls if b==p.LOOP], ['/status','/launch'])

    def test_start_failure_or_unconfirmed_yield_never_issues(self):
        # A launcher that would not start is a LOCAL failure; a session whose
        # control state cannot be confirmed is a SAFETY failure. Neither may
        # ever issue a link.
        self.prepare.side_effect=TimeoutError('launcher')
        self.assertIn('R5-LOCAL', self.invoke()); self.assertFalse(self.links())
        self.prepare.side_effect=None; self.status['control']['mode']='agent'
        def stale(base,path,data=None,**kw):
            if base==p.LOOP and path.startswith('/control?'):
                return 200,'application/json',b'{"ok":true,"control":{"mode":"human"}}'
            return self.respond(base,path,data,**kw)
        self.network.side_effect=stale
        self.assertEqual(self.invoke(),p.PANEL_ERROR)
        self.assertFalse(any('/launch' in path for base,path,_ in self.calls))
        self.assertFalse(self.links())

    def test_panel_replaced_or_listener_lost_stops_delivery(self):
        self.panel.side_effect=[self.panel.return_value,self.panel.return_value,ValueError('unowned')]
        self.assertEqual(self.invoke(),p.PANEL_ERROR)
        self.assertFalse(any('/launch' in path for base,path,_ in self.calls))
        self.assertFalse(self.links())

    def test_old_or_unverified_panel_never_sends(self):
        for launch in [(404,'text/plain', b''), (200,'application/json', b'{}'),
                (200,'application/json',json.dumps({'ticket': MASTER, 'expires_in':90}).encode()),
                (200,'application/json',json.dumps({'ticket': TICKET, 'expires_in':91}).encode())]:
            self.launch = launch; self.assertEqual(self.invoke(), p.PANEL_ERROR)
        self.landing = (200,'text/html', b'<html><title>Open Mac desktop</title></html>')
        self.assertEqual(self.invoke(), p.PANEL_ERROR)
        self.status = {'control': {'mode':'agent'}}; self.assertEqual(self.invoke(), p.PANEL_ERROR)
        # No link may reach the human: a status sentence is fine, a card is not.
        self.assertFalse(self.cards())
        self.assertFalse(self.links())

    def test_same_message_never_retried_even_with_new_source(self):
        self.claim.side_effect = [True, False]
        self.assertIsNone(self.invoke()); self.calls.clear()
        self.assertEqual(self.invoke(), p.DUPLICATE)
        self.assertEqual(self.calls, [])

    def test_lookalike_landing_not_acceptable(self):
        self.landing = (200, 'text/html', b'<html>not the vetted page /redeem</html>')
        self.assertEqual(self.invoke(), p.PANEL_ERROR)
        self.assertFalse(any(c[0] == p.LOOP for c in self.calls))

    def test_only_matching_telegram_rejection_is_definite(self):
        for code, body, result in [(400, b'{"ok":false,"error_code":400}', p.REJECTED),
                    (500,b'{"ok":false,"error_code":500}', p.AMBIGUOUS), (400,b'invalid', p.AMBIGUOUS),
                    (200,b'{"ok":true}', p.AMBIGUOUS), (302,b'follow me',p.AMBIGUOUS)]:
            with self.subTest(code=code):
                self.network.side_effect=lambda b,path,data=None,**kw: ((code,'application/json',body) if b == p.TELEGRAM else self.respond(b,path,data,**kw))
                self.assertEqual(self.invoke(),result)

    def test_post_send_uncertainty_never_looks_like_rejection(self):
        for k,v in [('chat', {'id':111,'type':'group'}), ('message_id',True), ('message_thread_id',222),
                    ('reply_markup',{'inline_keyboard':[]}), ('text','other'), ('reply_to_message',{}),
                    ('link_preview_options',{'is_disabled':False}),('has_protected_content',False)]:
            with self.subTest(k=k):
                self.change = lambda resp: (resp['result'].update({k:v}) or resp)
                self.calls.clear(); self.assertEqual(self.invoke(), p.AMBIGUOUS)
                # The card is written at most once: an uncertain receipt is
                # never a reason to send the link again.
                self.assertEqual(len(self.cards()), 1)
        self.change = Mock(side_effect=TimeoutError('sensitive synthetic text'))
        self.assertEqual(self.invoke(), p.NO_RECEIPT)

    def test_receipt_without_preview_options_is_accepted_but_a_preview_is_not(self):
        # Telegram omits link_preview_options from a receipt when the message
        # body carries no link, so the card must not be called undelivered for
        # that. A receipt that DOES report previews enabled is still ambiguous.
        self.assertIsNone(self.invoke())
        self.change = lambda resp: (resp['result'].update({'link_preview_options': {'is_disabled': False}}) or resp)
        self.assertEqual(self.invoke(), p.AMBIGUOUS)
        self.change = lambda resp: (resp['result'].update({'link_preview_options': {'is_disabled': True}}) or resp)
        self.assertIsNone(self.invoke())
        # A body that CAN render a preview is not safe without the disabled flag.
        self.change = lambda resp: (resp['result'].update({'entities': [{'type': 'url', 'offset': 0, 'length': 4}]}) or resp)
        self.assertEqual(self.invoke(), p.AMBIGUOUS)
        # Nor is a body that simply carries a link with no entity list at all.
        self.change = lambda resp: (resp['result'].update({'text': p.CARD + ' https://example.invalid/x',
                                                             'entities': []}) or resp)
        self.assertEqual(self.invoke(), p.AMBIGUOUS)

    def test_preview_flag_is_not_the_thing_that_proves_delivery(self):
        # The gate is the whole receipt: chat, topic, anchor, text, one button
        # with the issued URL, and protection. Removing the preview flag from
        # the receipt must not change any of those.
        base = {'ok': True, 'result': {'message_id': 123, 'chat': {'type': 'private', 'id': 111},
                  'text': p.CARD, 'reply_markup': {'inline_keyboard': [[{'text': p.LABEL, 'url': BASE + '/open#' + TICKET}]]},
                  'has_protected_content': True, 'message_thread_id': 333,
                  'reply_to_message': {'message_id': 444}}}
        for k, v in [('chat', {'type': 'group', 'id': 111}), ('message_thread_id', 999),
                     ('reply_to_message', {'message_id': 1}), ('text', 'other'),
                     ('has_protected_content', False)]:
            with self.subTest(k=k):
                receipt = json.loads(json.dumps(base)); receipt['result'][k] = v
                self.network.side_effect = lambda b, path, data=None, **kw: (
                    (200, 'application/json', json.dumps(receipt).encode()) if b == p.TELEGRAM
                    else self.respond(b, path, data, **kw))
                self.assertEqual(self.invoke(), p.AMBIGUOUS)

    def test_plain_private_chat_without_topic_gets_link(self):
        e = inbound(); e.source.thread_id = None; e.raw_message.message_thread_id = None; e.raw_message.is_topic_message = None
        self.assertIsNone(self.invoke(e))
        self.bound.assert_called_once_with('111', None, 'fake-session', 'fake-key', native_key=None)
        body = self.calls[-1][2]
        self.assertNotIn('message_thread_id', body)
        self.assertEqual(body['reply_markup']['inline_keyboard'][0][0]['url'], BASE + '/open#' + TICKET)
        # A receipt that lands in some topic is not the plain chat we asked for.
        self.change = lambda resp: (resp['result'].update({'message_thread_id': 9}) or resp)
        self.assertEqual(self.invoke(e), p.AMBIGUOUS)

    def test_plain_chat_cannot_claim_a_topic_it_was_not_sent_in(self):
        e = inbound(); e.raw_message.message_thread_id = None; e.raw_message.is_topic_message = None  # source still says 333
        self.assertEqual(self.invoke(e), p.REFUSED)

    def test_stop_and_status_use_same_gates_and_never_issue_a_link(self):
        stop = self.mock('stop_session', return_value=p.STOPPED)
        status = self.mock('session_status', return_value='live')
        e = inbound(); e.text = e.raw_message.text = '/remote stop'
        self.assertEqual(self.invoke(e, args='stop'), p.STOPPED)
        e = inbound(); e.text = e.raw_message.text = '/remote end'
        self.assertEqual(self.invoke(e, args='end'), p.STOPPED)
        e = inbound(); e.text = e.raw_message.text = '/remote status'
        self.assertEqual(self.invoke(e, args='status'), 'live')
        self.assertEqual((stop.call_count, status.call_count), (2, 1))
        self.prepare.assert_not_called(); self.network.assert_not_called()
        # The handler's arguments must match what was sealed from the native update.
        e = inbound(); e.text = e.raw_message.text = '/remote status'
        self.assertEqual(self.invoke(e, args='stop'), p.REFUSED)
        self.assertEqual(stop.call_count, 2)
        # An outsider is refused before the kill switch runs.
        self.config.return_value = ('222', {'222'}, BOT)
        e = inbound(); e.text = e.raw_message.text = '/remote stop'
        self.assertEqual(self.invoke(e, args='stop'), p.OWNER_ERROR); self.assertEqual(stop.call_count, 2)

    def test_watch_preserves_agent_until_explicit_takeover(self):
        self.status['control']['mode']='agent'
        e=inbound(); e.text=e.raw_message.text='/remote watch'
        self.assertIsNone(self.invoke(e,args='watch'))
        self.assertFalse(any(path.startswith('/control') for _,path,_ in self.calls))
        self.assertEqual(self.status['control']['mode'],'agent')
        self.assertEqual(self.calls[-1][2]['text'],p.CARD)

    def test_live_status_requires_a_reachable_public_panel(self):
        self.landing=(502,'text/html',b'offline')
        e=inbound(); e.text=e.raw_message.text='/remote status'
        result=self.invoke(e,args='status')
        self.assertNotIn('🟢',result)
        self.assertIn('/remote stop',result)
        self.assertFalse(any(path.startswith('/launch') for _,path,_ in self.calls))

    def test_transient_route_recovers_before_issuing_exactly_once(self):
        failures = [502, 503]
        def reconnect(base, path, data=None, **kwargs):
            if base == BASE and failures:
                return failures.pop(), 'text/html', b'private marker'
            return self.respond(base, path, data, **kwargs)
        self.network.side_effect = reconnect
        with patch.object(p.time, 'sleep') as sleep:
            self.assertIsNone(self.invoke())
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        self.assertEqual(sum(path.startswith('/launch') for _,path,_ in self.calls), 1)

    def test_dead_connector_repairs_observed_generation_before_issue(self):
        self.prepare.return_value = {'public_url': BASE, 'tunnel_pid': 777}
        self.panel.side_effect = [ProcessLookupError(), *([self.panel.return_value] * 5)]
        with patch.object(p, 'lifecycle') as api, patch.object(p.subprocess, 'run') as cli, patch.object(p,'notice'):
            api.return_value.generation.return_value = 'a' * 64
            self.assertIsNone(self.invoke())
            cli.assert_called_once()
            self.assertEqual(cli.call_args.args[0][1:], ['start', '--repair', 'a' * 64])
            self.assertNotIn(MASTER, repr(cli.call_args))
            self.assertEqual(sum(path.startswith('/launch') for _,path,_ in self.calls), 1)

    def test_unreachable_live_route_gets_one_repair_only(self):
        self.prepare.return_value = {'public_url':BASE, 'tunnel_pid':777}
        self.landing = (502, 'text/html', b'untrusted')
        with patch.object(p,'lifecycle'), patch.object(p.subprocess,'run') as cli, patch.object(p,'notice'), patch.object(p.time,'sleep'):
            self.assertIn('R5-ROUTE', self.invoke())
            cli.assert_called_once()
        self.assertFalse(any(path.startswith('/launch') for _,path,_ in self.calls))

    def test_tls_refusal_does_not_replace_or_send(self):
        self.prepare.return_value = {'public_url': BASE, 'tunnel_pid': 777}
        self.network.side_effect = p.ssl.SSLCertVerificationError('private marker')
        with patch.object(p.subprocess, 'run') as cli:
            result = self.invoke()
            self.assertIn('R5-TLS', result)
            self.assertNotIn('private marker', result)
            cli.assert_not_called()
            self.assertEqual(len(self.cards()), 0)

    def test_concurrent_request_cannot_invalidate_first_invitation(self):
        def during_start(*a, **kw):
            self.prepare.side_effect = None
            self.assertIn('R5-BUSY', self.invoke())
        self.prepare.side_effect = during_start
        self.assertIsNone(self.invoke())
        self.assertEqual(sum(path.startswith('/launch') for _,path,_ in self.calls), 1)

    def test_offline_mac_keeps_previous_tunnel_on_network_change(self):
        self.prepare.return_value = {'public_url':BASE, 'tunnel_pid':777}
        self.network.side_effect = p.socket.gaierror()
        with patch.object(p.time,'sleep'), patch.object(p.subprocess,'run') as cli, patch.object(p.http.client,'HTTPSConnection') as network:
            network.return_value.connect.side_effect = p.socket.gaierror()
            self.assertIn('R5-DNS', self.invoke())
            cli.assert_not_called()

    def test_unpublished_hostname_does_not_blame_the_mac(self):
        self.prepare.side_effect=p.subprocess.CalledProcessError(51,['start'])
        result=self.invoke()
        self.assertIn('DNS',result)
        self.assertNotIn('awake',result)
        self.assertFalse(self.links())

    def test_unknown_subcommand_is_not_attested(self):
        for text in ('/remote please', '/remotestop', '/remote stop now'):
            e = inbound(); e.text = e.raw_message.text = text
            p.observe(event=e); self.assertFalse(hasattr(e.source, '_private_remote_receipt'))

    def test_cold_start_posts_a_progress_notice_without_credentials(self):
        self.prepare.side_effect = lambda notify=None: notify(p.STARTING)
        self.assertIsNone(self.invoke())
        tg = [c for c in self.calls if c[0] == p.TELEGRAM]
        self.assertEqual([c[2]['text'] for c in tg], [p.STARTING, p.CARD])
        self.assertNotIn(TICKET, str(tg[0])); self.assertNotIn(MASTER, str(tg))

    def test_all_tls_routes_fail_without_sending_any_http(self):
        with patch.object(p.http.client,'HTTPSConnection') as new, patch.object(p.socket,'create_connection',side_effect=OSError('offline')) as dial:
            conn = new.return_value
            self.network.side_effect = lambda *a, **k: p.telegram_connection() if a[0] == p.TELEGRAM else self.respond(*a, **k)
            self.assertEqual(self.invoke(), p.NO_ROUTE)
            # Two delivery attempts (the card, then the failure notice) each
            # try all three routes, and neither ever writes HTTP bytes.
            self.assertEqual(dial.call_count, 6); conn.request.assert_not_called()

class OfflinePrimitives(unittest.TestCase):
    def test_telegram_route_recovers_before_send_and_never_replays_after_write(self):
        # No network; the TLS socket can fail, the request cannot be replayed.
        from unittest.mock import MagicMock
        with patch.object(p.http.client, 'HTTPSConnection') as new, patch.object(p.socket,'create_connection',side_effect=[OSError('offline'),MagicMock()]) as dial, patch.object(p.ssl,'create_default_context') as tls:
            first, second = Mock(), Mock(); new.side_effect = [first, second]

            first.request.side_effect = TimeoutError('implicit lazy connection failed')
            second.getresponse.side_effect = TimeoutError('fixture after write')
            with self.assertRaises(TimeoutError):
                p.request(p.TELEGRAM, '/fixture', {'x': 'fixture'})
            first.request.assert_not_called(); second.request.assert_called_once()
            self.assertFalse(second.auto_open)
            self.assertEqual(new.call_count, 2)
            for call in new.call_args_list: self.assertEqual(call.args[0], 'api.telegram.org')
            self.assertEqual(tls.return_value.wrap_socket.call_args.kwargs['server_hostname'], 'api.telegram.org')
            self.assertNotEqual(dial.call_args_list[0].args, dial.call_args_list[1].args)

    def test_cold_start_only_for_missing_or_confirmed_absent_state(self):
        api=Mock()
        with patch.object(p,'lifecycle',return_value=api), patch.object(p.subprocess,'run') as start:
            for missing, absent, expected in [(True,False,1),(False,True,1),(False,False,0)]:
                api.read_record.side_effect=FileNotFoundError if missing else None
                api.all_absent.return_value=absent; start.reset_mock(); p.ensure_started()
                self.assertEqual(start.call_count,expected)
                if expected: self.assertEqual(start.call_args.args[0], [str(p.PROJECT/'hermes-remote'),'start'])
            api.read_record.side_effect=ValueError('unsafe'); start.reset_mock()
            with self.assertRaises(ValueError): p.ensure_started()
            start.assert_not_called()

    def test_listener_or_identity_mismatch_fails_before_secret_read(self):
        st={'port':8799,'public_url':BASE,'pid':22,'tunnel_pid':23,'identities':{'pid':'a','tunnel_pid':'b'},'token':MASTER}
        api=Mock(); api.read_record.return_value=st
        for ids, owned in [(['a','b'],False),(['changed','b'],True),(['a','changed'],True)]:
            api.identity.side_effect=ids; api.owns_listener.return_value=owned
            with patch.object(p,'lifecycle',return_value=api), patch.object(p,'private_read') as token:
                with self.assertRaises(ValueError): p.panel()
                token.assert_not_called()

    def test_auth_connection_checked_after_connect_before_any_bytes(self):
        with patch.object(p.http.client,'HTTPConnection') as factory:
            conn=factory.return_value
            def deny():
                conn.connect.assert_called_once(); conn.request.assert_not_called(); raise ValueError('unowned')
            with self.assertRaises(ValueError): p.request(p.LOOP,'/status?t='+MASTER,verify=deny)
            conn.request.assert_not_called(); conn.close.assert_called_once()

    def test_config_uses_gateway_scoped_resolver_not_shell_environment(self):
        values = {'TELEGRAM_HOME_CHANNEL':'111', 'TELEGRAM_ALLOWED_USERS':'111, 222', 'TELEGRAM_BOT_TOKEN':BOT}
        modules = {'hermes_constants':NS(get_hermes_home=lambda:p.HOME), 'gateway.platform_env':NS(getenv=values.get)}
        with patch.dict('sys.modules', modules), patch.object(p.os, 'environ', {}):
            self.assertEqual(p.config(), ('111', {'111','222'}, BOT))
            modules['hermes_constants'].get_hermes_home = lambda:p.HOME/'profiles/other'
            with self.assertRaises(ValueError): p.config()

    def test_native_first_command_needs_no_preexisting_agent_session(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE telegram_dm_topic_bindings (profile_name,chat_id,thread_id,user_id,session_id,session_key)')
        connection = Mock(wraps=db); connection.close = Mock()
        with patch.object(p.sqlite3, 'connect', return_value=connection):
            self.assertTrue(p.bound('111','333','','K', native_key='K'))
            self.assertFalse(p.bound('111','333','','other', native_key='K'))
            self.assertFalse(p.bound('111','333','','K'))
            self.assertTrue(p.bound('111', None, '', 'K', native_key='K'))
            self.assertFalse(p.bound('111', None, '', 'other', native_key='K'))
            self.assertFalse(p.bound('111', None, 'S', 'K'))
            db.execute("INSERT INTO telegram_dm_topic_bindings VALUES ('another','111','333','111','S','K')")
            self.assertFalse(p.bound('111','333','','K', native_key='K'))

    def test_first_native_topic_opener_requires_exact_adapter_decision(self):
        e=inbound(); m=e.raw_message; m.message_thread_id=None; m.is_topic_message=None
        gateway=Mock(); gateway._session_key_for_source.return_value='K'
        adapter=gateway._adapter_for_source.return_value
        with patch.object(p,'native_message',return_value=True):
            for decisions, wanted in [({},False),({('111',443):'333'},False),({('111',444):'444'},False),({('111',444):'333'},True)]:
                adapter._topic_follow_decisions=decisions
                p.observe(event=e,gateway=gateway)
                self.assertEqual(hasattr(e.source,'_private_remote_receipt'),wanted)

    def test_binding_is_profile_chat_thread_session_key_and_user_specific(self):
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE telegram_dm_topic_bindings (profile_name,chat_id,thread_id,user_id,session_id,session_key)')
        db.execute("INSERT INTO telegram_dm_topic_bindings VALUES ('default','111','333','111','S','K')")
        connection = Mock(wraps=db); connection.close = Mock()
        with patch.object(p.sqlite3, 'connect', return_value=connection) as factory:
            self.assertTrue(p.bound('111','333','S','K'))
            for args in [('222','333','S','K'), ('111','444','S','K'), ('111','333','X','K'), ('111','333','S','X')]:
                self.assertFalse(p.bound(*args))
            db.execute("UPDATE telegram_dm_topic_bindings SET profile_name='other'"); self.assertFalse(p.bound('111','333','S','K'))
            db.execute("UPDATE telegram_dm_topic_bindings SET profile_name='default',user_id='222'"); self.assertFalse(p.bound('111','333','S','K'))
            self.assertIn('?mode=ro', factory.call_args.args[0])
        db.close()

    def test_panel_base_fails_before_any_probe(self):
        for base in ['https://old.trycloudflare.com', 'http://bad.trycloudflare.com', BASE + '?t=x', BASE + '/x', BASE + '.invalid', 'https://user@x.trycloudflare.com']:
            state = {'public_url':base,'pid':22,'tunnel_pid':23,'port':8799}
            with patch.object(p,'lifecycle',return_value=NS(read_record=lambda _:state,TAIL_ORIGIN=PANEL.TAIL_ORIGIN)), patch.object(p.os,'kill') as probe:
                with self.assertRaises(ValueError): p.panel()
                probe.assert_not_called()

    def test_registration_is_hook_plus_command_not_a_model_tool(self):
        ctx=Mock()
        with self.assertLogs('remote-telegram', level='INFO') as output:
            p.register(ctx)
        self.assertIn('registered build=1.5.2 pid=', output.output[0])
        ctx.register_hook.assert_called_once_with('pre_gateway_dispatch',p.observe)
        self.assertEqual(ctx.register_command.call_args.args, ('remote',))
        self.assertIs(ctx.register_command.call_args.kwargs['handler'], p.command)
        self.assertFalse(inspect.iscoroutinefunction(p.command))  # dispatcher offloads sync handlers
        ctx.register_tool.assert_not_called()

if __name__ == '__main__': unittest.main()