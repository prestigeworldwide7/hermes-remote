"""Offline contract with the installed Hermes and Telegram SDK; no network or real identities."""
import asyncio
import contextlib
import importlib.util
from pathlib import Path
import sqlite3
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

try:
    from telegram import Message, Bot, User
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from gateway.config import PlatformConfig, GatewayConfig
    from gateway.platforms.event import MessageType
    from gateway.run_inbound_hooks import GatewayInboundHooksMixin
except ImportError:
    TelegramAdapter = None

spec=importlib.util.spec_from_file_location('fixture_remote_plugin', Path(__file__).resolve().parents[1]/'scripts/remote_telegram/__init__.py')
p=importlib.util.module_from_spec(spec);spec.loader.exec_module(p)

@unittest.skipIf(TelegramAdapter is None,'run via hermes --run-module unittest discover -s tests -p test_native_remote_dispatch.py')
class NativeDispatch(unittest.TestCase):
    def test_first_command_from_new_topic_uses_native_message_and_gateway_dispatch(self):
        bot=Bot('555:synthetic')
        object.__setattr__(bot, '_bot_user', User(555,'fixture bot', True))
        def msg(number, **kw):
            return Message.de_json(dict(chat={'id':111,'type':'private','first_name':'Fixture'},from_={},message_id=number,date=1700000000,**{'from':{'id':111,'first_name':'Fixture','is_bot':False}},**kw),bot)
        adapter=TelegramAdapter(PlatformConfig())
        opening=msg(444, text='/remote'); create=msg(333,message_thread_id=333,forum_topic_created={'name':'fixture','icon_color':0})
        with patch.object(adapter,'_is_user_authorized_from_message', return_value=True):
            adapter._admit_topic_follow(create)
            event=adapter._build_message_event(opening,MessageType.TEXT, update_id=1)
        self.assertEqual(event.source.thread_id,'333');self.assertIsNone(opening.message_thread_id)
        runner=Mock();runner._adapter_for_source.return_value=adapter;runner._session_key_for_source.return_value='fixture-native-key'
        # The gateway asks the runner which conversations are busy; a real
        # runner answers with a mapping, and a bare Mock is not iterable.
        runner._running_agents={}
        runner.config=GatewayConfig();runner.session_store=None;runner._session_env_scope.return_value=contextlib.nullcontext()
        async def execute(call): return call()
        runner._run_in_executor_with_context=execute
        db=sqlite3.connect(':memory:'); self.addCleanup(db.close);db.execute('CREATE TABLE telegram_dm_topic_bindings (profile_name,chat_id,thread_id,user_id,session_id,session_key)');conn=Mock(wraps=db);conn.close=Mock()
        p.observe(event=event,gateway=runner)
        with patch.object(p.sqlite3,'connect',return_value=conn), patch.object(p,'config',return_value=('111',{'111'},'555:synthetic')), patch.object(p,'claim',return_value=True), patch.object(p,'launch',return_value='fixture-invitation'),patch.object(p,'send',return_value=None) as send:
            result=asyncio.run(GatewayInboundHooksMixin._hm_run_plugin_handler(runner,p.command,event,event.source))
            self.assertIsNone(result)
            send.assert_called_once_with('555:synthetic',111,333,444,'fixture-invitation')

if __name__=='__main__': unittest.main()
