import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('remote_mobile_fixture', Path(__file__).resolve().parents[1] / 'scripts/remote_telegram/__init__.py')
assert spec and spec.loader
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


class Mobile(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.host = 'mac.test.ts.net'
        self.headers = {'host': self.host, 'x-forwarded-proto': 'https', 'x-forwarded-host': self.host,
                        'x-forwarded-for': '100.64.1.3', 'tailscale-user-login': 'owner@example.invalid'}
        self.ws = NS(headers=self.headers, scope={'path': '/api/ws', 'type': 'websocket'})
        self.src = NS(platform=NS(value='local'))
        self.ref = NS(profile_id=str(p.HOME), session_id='one')
        self.actor = NS(profile_id=str(p.HOME), capabilities={'session:operator','session:control','session:read'})
        self.c = NS(subscriptions={},actor=self.actor, authority=NS(profile_id=str(p.HOME),instance_id='inst',sessions={'one':NS(source=self.src)}),
                    transport=NS(_ws=self.ws,auth_identity={'user_id':'owner','provider':'oauth','profile_scope':'host'}))
        self.peer = {'Online':True,'UserID':9,'OS':'iOS','TailscaleIPs':['100.64.1.3']}
        ts = Mock()
        ts.tail_origin.return_value = 'https://' + self.host + ':8443'
        self.route = {'TCP':{'443':{'HTTPS':True}},'Web':{self.host+':443':{'Handlers':{'/':{'Proxy':'http://127.0.0.1:9120'}}}}}
        ts.ts_json.side_effect = lambda *a: self.route if a[0]=='serve' else {'Self':{'UserID':9},'User':{'9':{'LoginName':'owner@example.invalid'}},'Peer':{'phone':self.peer}}
        self.enterContext(patch.object(p,'lifecycle',return_value=ts))
        self.launch = self.enterContext(patch.object(p,'launch',return_value='https://mac.test.ts.net:8443/open#fixture012345678901234567890123456789'))
        async def execute(c,ref,params,*,dispatch=False):
            if params.get('reject'): raise PermissionError()
            arg = params.get('arg','') if dispatch else params['command'].partition(' ')[2]
            return {'type':'exec','output':await asyncio.to_thread(p.command,arg,source=self.src,platform='local',session_id='one')}
        self.api = NS(execute_command=execute)
        p.bind_mobile(self.api)

    async def run_cmd(self, text='/remote'):
        return (await self.api.execute_command(self.c,self.ref,{'command':text})).get('output','')

    async def test_authenticated_mobile(self):
        self.assertIn(self.launch.return_value, await self.run_cmd())
        self.launch.assert_called_once_with(watch=False)
        self.assertNotIn('fixture',p.command('',source=self.src,platform='local',session_id='one'))

    def attach(self):
        self.frames = []
        async def send(frames, current):
            if current():
                self.frames.extend(frames)
            return True
        self.c.transport.write_many_if_current_async = send
        self.c.transport.closed = False
        self.c.subscriptions = {'one':'sub'}
        self.actor.transport_id = 'phone'
        self.c.authority.events = {'phone':self.c.transport}
        self.c.authority._handle = Mock(return_value=NS(execution_state='idle'))
        live = self.c.authority.sessions['one']
        live.subscribers = {'sub':self.actor}
        live.event_stream = NS(execution={},publish=Mock(side_effect=AssertionError('no fanout')))

    async def test_private_markdown_reply(self):
        self.attach()
        with patch.object(p,'post_notice',create=True) as notice:
            result = await self.run_cmd()
        self.assertEqual(len(self.frames),1)
        notice.assert_not_called()
        self.assertEqual(result,'')
        frame, = self.frames
        self.assertEqual(frame['method'],'event')
        self.assertEqual(frame['params']['session_id'],'one')
        self.assertEqual(frame['params']['type'],'message.complete')
        self.assertIn('[🖥 Open Mac desktop]('+self.launch.return_value+')',frame['params']['payload']['text'])
        self.assertNotIn('seq',frame['params'])
        self.c.authority.sessions['one'].event_stream.publish.assert_not_called()
        self.launch.assert_called_once_with(watch=False)

    async def test_no_terminal_event_during_a_real_turn_or_after_detach(self):
        self.attach()
        live = self.c.authority.sessions['one']
        for state in ('running', 'unknown'):
            self.c.authority._handle.return_value.execution_state = state
            self.assertIn('fixture', await self.run_cmd())
        self.c.authority._handle.return_value.execution_state = 'idle'
        live.event_stream.execution = {'admission_id':'real'}
        self.assertIn('fixture',await self.run_cmd())
        live.event_stream.execution = {}
        send = self.c.transport.write_many_if_current_async
        async def detach(frames, guard):
            self.c.subscriptions.clear()
            return await send(frames, guard)
        self.c.transport.write_many_if_current_async = detach
        self.assertIn('fixture',await self.run_cmd())
        self.assertFalse(self.frames)

    async def test_dispatch_shows_link_only_once(self):
        self.attach()
        result = await self.api.execute_command(self.c,self.ref,{'name':'remote','arg':''},dispatch=True)
        self.assertEqual(result,{'type':'exec','output':''})
        self.assertEqual(len(self.frames),1)
        self.assertIn(self.launch.return_value,self.frames[0]['params']['payload']['text'])

    async def test_failed_send_keeps_command_fallback(self):
        self.attach()
        async def failed(frames, guard):
            self.assertTrue(guard())
            return False
        self.c.transport.write_many_if_current_async = failed
        self.assertIn(self.launch.return_value,await self.run_cmd())
        self.launch.assert_called_once()

    async def test_no_notice_or_chat_on_denial_or_foreign_url(self):
        self.attach()
        with patch.dict(self.headers,{'x-forwarded-proto':'http'}):
            self.assertEqual(await self.run_cmd(),p.MOBILE_DENIED)
        self.launch.assert_not_called()
        for url in ('https://elsewhere.test.ts.net:8443/open#'+'x'*36,
                    self.launch.return_value + ') [bad](https://example.invalid)'):
            self.launch.return_value = url
            self.assertNotIn(url, await self.run_cmd())
        self.assertFalse(self.frames)

    async def test_socket_failure_keeps_fallback_and_mints_only_once(self):
        self.attach()
        async def offline(*args):
            raise OSError('offline')
        self.c.transport.write_many_if_current_async = offline
        with self.assertLogs('remote-telegram',level='WARNING') as logs:
            self.assertIn('fixture',await self.run_cmd())
        self.assertNotIn('fixture',str(logs.output))
        self.launch.assert_called_once()

    # ---- one gateway process serves several profiles, and a cloned profile carries its own copy
    # of this plugin. Each copy is a separate module that binds the same process-wide dispatcher.

    @staticmethod
    def another_copy(name):
        other = importlib.util.spec_from_file_location(name, Path(p.__file__))
        module = importlib.util.module_from_spec(other)
        other.loader.exec_module(module)
        return module

    @staticmethod
    def bind_as_build_1_5_1(api):
        """The boundary exactly as a stale copy installs it: its own private ticket."""
        original = getattr(api.execute_command, '_remote_original', api.execute_command)

        async def routed(connection, ref, params, *, dispatch=False):
            return await original(connection, ref, params, dispatch=dispatch)

        setattr(routed, '_remote_original', original)
        api.execute_command = routed

    async def test_another_profiles_copy_registering_later_does_not_lock_the_owner_out(self):
        self.attach()
        clone = self.another_copy('remote_mobile_clone')
        self.enterContext(patch.object(clone, 'launch', side_effect=AssertionError('the clone never mints')))
        for _ in range(3):                      # the clone's profile is rescanned: it registers again and again
            clone.bind_mobile(self.api)
        self.assertEqual(await self.run_cmd(), '')
        self.assertEqual(len(self.frames), 1)
        self.assertIn(self.launch.return_value, self.frames[0]['params']['payload']['text'])
        self.launch.assert_called_once_with(watch=False)

    async def test_a_stale_copy_registering_later_does_not_lock_the_owner_out(self):
        self.attach()
        self.bind_as_build_1_5_1(self.api)
        self.bind_as_build_1_5_1(self.api)
        self.assertEqual(await self.run_cmd(), '')
        self.assertEqual(len(self.frames), 1)
        self.launch.assert_called_once_with(watch=False)

    async def test_registering_again_replaces_every_earlier_boundary(self):
        calls = []
        async def base(c, ref, params, *, dispatch=False):
            calls.append(params)
            return {'type': 'exec', 'output': 'base'}
        api = NS(execute_command=base)
        clone = self.another_copy('remote_mobile_clone_two')
        for bind in (p.bind_mobile, self.bind_as_build_1_5_1, clone.bind_mobile, p.bind_mobile,
                     self.bind_as_build_1_5_1, p.bind_mobile):
            bind(api)
        depth, fn = 0, api.execute_command
        while (inner := getattr(fn, '_remote_mobile_base', None) or getattr(fn, '_remote_original', None)):
            depth, fn = depth + 1, inner
        self.assertEqual(depth, 1, 'one boundary, however many copies registered')
        self.assertIs(fn, base)
        self.assertEqual(await api.execute_command(self.c, self.ref, {'command': '/remote'}),
                         {'type': 'exec', 'output': 'base'})
        self.assertEqual(len(calls), 1)

    async def test_a_refusal_names_its_gate_in_the_log_and_nothing_else(self):
        with patch.dict(self.headers, {'x-forwarded-proto': 'http'}), \
                self.assertLogs('remote-telegram', level='INFO') as logs:
            self.assertEqual(await self.run_cmd(), p.MOBILE_DENIED)
        line, = [x for x in logs.output if 'refused' in x]
        self.assertRegex(line, r'remote mobile: refused at verify_mobile:\d+ \(ValueError\)$')
        for secret in (self.host, 'owner@example.invalid', '100.64.1.3', 'fixture'):
            self.assertNotIn(secret, line)
        with self.assertLogs('remote-telegram', level='INFO') as logs:
            self.assertEqual(p.command('', source=self.src, platform='local', session_id='one'), p.MOBILE_DENIED)
        self.assertRegex(logs.output[-1], r'refused at mobile_command:\d+ \(AttributeError\)$')

    async def test_denies_unverified_transport(self):
        for field in list(self.headers):
            with patch.dict(self.headers,{field:'invalid'}):
                self.assertNotIn('fixture', await self.run_cmd())
        for field,value in [('Online',False),('UserID',8),('OS','linux')]:
            with patch.dict(self.peer,{field:value}):
                self.assertNotIn('fixture',await self.run_cmd())
        for field,value in [('user_id',''),('provider','session-token'),('profile_scope','profile'),('instance_id','wrong')]:
            with patch.dict(self.c.transport.auth_identity,{field:value}):
                self.assertNotIn('fixture',await self.run_cmd())
        with patch.dict(self.route,{'AllowFunnel':{self.host+':443':True}}):
            self.assertNotIn('fixture',await self.run_cmd())
        self.actor.capabilities.remove('session:operator')
        self.assertNotIn('fixture',await self.run_cmd())
        self.launch.assert_not_called()

    async def test_dispatch_and_no_double_wrap(self):
        p.bind_mobile(self.api)
        result = await self.api.execute_command(self.c,self.ref,{'name':'remote','arg':'watch'},dispatch=True)
        self.assertIn('fixture',result['output'])
        self.launch.assert_called_once_with(watch=True)

    async def test_controls_and_refusals(self):
        with patch.object(p,'stop_session',return_value='ended'), patch.object(p,'session_status',return_value='live'):
            self.assertEqual(await self.run_cmd('/remote stop'),'ended')
            self.assertEqual(await self.run_cmd('/remote status'),'live')
        with self.assertRaises(PermissionError):
            await self.api.execute_command(self.c,self.ref,{'command':'/remote','reject':True})
        for name in ('/other','/remote bad','/remote stop now'):
            self.assertNotIn('fixture',await self.run_cmd(name))
        self.launch.assert_not_called()

    async def test_foreign_ref_and_source(self):
        self.ref.session_id = 'two'
        self.assertNotIn('fixture',await self.run_cmd())
        self.ref.session_id = 'one'
        self.c.authority.sessions['one'].source = NS(platform=NS(value='local'))
        self.assertNotIn('fixture',await self.run_cmd())
        self.launch.assert_not_called()

    async def test_real_hermes_router(self):
        try:
            from gateway import session_commands as api
            from gateway.run_inbound_hooks import GatewayInboundHooksMixin
            from gateway.session import SessionSource
            from gateway.config import Platform
            from contextlib import nullcontext
        except ModuleNotFoundError as exc:
            self.skipTest('run via hermes --run-module unittest: ' + exc.name)
        self.src = SessionSource(platform=Platform.LOCAL,chat_id='local-test',user_id='operator')
        runner = GatewayInboundHooksMixin()
        runner.config = NS()
        runner.session_store = NS(lookup_by_session_key=lambda key:NS(session_id='one'))
        runner._session_env_scope = lambda *a:nullcontext()
        runner._session_key_for_source = lambda *a:'local-test'
        runner._resident_agent_for = lambda *a:None
        runner._run_in_executor_with_context = asyncio.to_thread
        self.c.authority.runner = runner
        live = self.c.authority.sessions['one'] = NS(source=self.src,route='local-test')
        self.c.authority.authorize = Mock()
        self.c.authority._require_admission_open = Mock()
        for target, val in [('gateway.run._profile_runtime_scope',nullcontext()),('gateway.session_commands._session_workspace',nullcontext()),
                            ('gateway.session_commands._resolve_alias',('remote','watch')),('gateway.session_commands._runner_command',('plugin','remote')),
                            ('gateway.session_local.authorize_local_source',True),('gateway.session_history_mount.is_history_mount',False),
                            ('gateway.plugin_command_choice.viewer_choices',nullcontext()),('gateway.plugin_command_choice.chat_choices',nullcontext()),
                            ('hermes_cli.plugins.get_plugin_command_handler',p.command),('gateway.run_inbound_hooks.build_session_context',NS(session_id='one',session_key='local-test'))]:
            self.enterContext(patch(target,return_value=val))
        self.enterContext(patch.object(api,'execute_command',api.execute_command))
        p.bind_mobile(api)
        from tui_gateway.ws import WSTransport
        from unittest.mock import AsyncMock
        import json
        from markdown_it import MarkdownIt
        from websockets.asyncio.client import connect
        from websockets.asyncio.server import serve
        # Local fixture only: exercise the actual serializer and wire on a disposable socket.
        queue = asyncio.Queue()
        async def receive(ws):
            async for item in ws:
                await queue.put(item)
        server = await self.enterAsyncContext(serve(receive, '127.0.0.1', 0))
        port = server.sockets[0].getsockname()[1]
        socket = await self.enterAsyncContext(connect(f'ws://127.0.0.1:{port}'))
        self.ws.send_text = AsyncMock(side_effect=socket.send)
        self.c.transport = WSTransport(self.ws,asyncio.get_running_loop(),auth_identity=self.c.transport.auth_identity)
        self.c.subscriptions = {'one':'sub'}
        self.actor.transport_id = 'phone'
        self.c.authority.events = {'phone':self.c.transport}
        self.c.authority._handle = Mock(return_value=NS(execution_state='idle'))
        live.subscribers = {'sub':self.actor}
        live.event_stream = NS(execution={},publish=Mock())
        result = await api.execute_command(self.c,self.ref,{'command':'/remote watch'})
        self.assertEqual(result,{})
        self.ws.send_text.assert_awaited_once()
        wire = json.loads(await asyncio.wait_for(queue.get(),2))['params']
        self.assertEqual(wire['session_id'],'one')
        self.assertEqual(wire['type'],'message.complete')
        self.assertIn('[🖥 Open Mac desktop]('+self.launch.return_value+')', wire['payload']['text'])
        html = MarkdownIt().render(wire['payload']['text'])
        self.assertIn('<a href="'+self.launch.return_value+'">🖥 Open Mac desktop</a>',html)
        live.event_stream.publish.assert_not_called()
        self.c.authority.authorize.assert_any_call(self.actor,self.ref,'session:control')
        self.launch.assert_called_once_with(watch=True)
