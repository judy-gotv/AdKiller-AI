"""Group /config command cleanup is source-bound and only after panel send."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest
from adkiller.panel import cmd_config, handle_callback

class ConfigCleanupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat=NS(id=-100123, type="supergroup", title="test")
        self.msg=NS(chat=self.chat,message_id=42,text="/config@Shendunju_bot",
                    sender_chat=None,is_automatic_forward=False,
                    reply_to_message=NS(message_id=99),reply_text=AsyncMock(return_value=NS(message_id=43)))
        self.user=NS(id=1)
        self.engine=NS(is_group_allowed=Mock(return_value=True),
                       check_message_admin_perm=AsyncMock(return_value=True),
                       check_admin_perm=AsyncMock(return_value=True),
                       mark_command_handled=Mock(),get_group_settings=Mock(),
                       clear_admin_input_state=Mock(), pending_admin_input={})
        self.bot=NS(username="Shendunju_bot",delete_message=AsyncMock(return_value=True))
        self.ctx=NS(application=NS(bot_data={"engine":self.engine}),bot=self.bot,args=[])
        self.render=patch("adkiller.panel.build_panel_view",return_value=("真实管理面板",None))
        self.render.start();self.addCleanup(self.render.stop)
    async def run_cmd(self):
        await cmd_config(NS(message=self.msg,effective_user=self.user),self.ctx)
    async def test_confirmed_send_then_exact_delete(self):
        events=[]
        self.msg.reply_text.side_effect=lambda *a,**kw: events.append("send") or NS(message_id=43)
        self.bot.delete_message.side_effect=lambda *a,**kw: events.append("delete") or True
        await self.run_cmd()
        self.assertEqual(events,["send","delete"])
        self.bot.delete_message.assert_awaited_once_with(chat_id=self.chat.id,message_id=42)
        self.msg.reply_text.assert_awaited_once_with("真实管理面板",reply_markup=None,do_quote=False)
        self.engine.mark_command_handled.assert_called_once_with(self.chat.id,42)
    async def test_plain_command(self):
        self.msg.text="/config"
        await self.run_cmd()
        self.bot.delete_message.assert_awaited_once_with(chat_id=self.chat.id,message_id=42)
    async def test_send_failed_does_not_delete(self):
        self.msg.reply_text.side_effect=BadRequest("cannot send")
        with self.assertRaises(BadRequest): await self.run_cmd()
        self.bot.delete_message.assert_not_awaited()
    async def test_delete_failure_does_not_break_panel(self):
        self.bot.delete_message.side_effect=BadRequest("not enough rights")
        await self.run_cmd()
        self.msg.reply_text.assert_awaited_once()
    async def test_non_admin_not_deleted(self):
        self.engine.check_message_admin_perm.return_value=False
        await self.run_cmd()
        self.bot.delete_message.assert_not_awaited();self.msg.reply_text.assert_not_awaited()
    async def test_never_delete_extra_text_foreign_bot_or_linked_channel(self):
        cases=[("/config important",[],None,False),("/config",["important"],None,False),
               ("/config@OtherBot",[],None,False),("/config",[],NS(id=-100555),False),
               ("/config",[],None,True)]
        for text,args,sender,forward in cases:
            with self.subTest(text=text,args=args,sender=sender,forward=forward):
                self.msg.text=text;self.ctx.args=args;self.msg.sender_chat=sender;self.msg.is_automatic_forward=forward
                await self.run_cmd()
        self.bot.delete_message.assert_not_awaited()
    async def test_close_removes_only_panel_and_confirms_actual_result(self):
        q=NS(data=f"cfg:close:{self.chat.id}",from_user=self.user,answer=AsyncMock(),
             message=NS(chat=self.chat,message_id=43,delete=AsyncMock(return_value=True)))
        with patch("adkiller.panel.module_allowed",new=AsyncMock(return_value=True)):
            await handle_callback(NS(callback_query=q),self.ctx)
            q.message.delete.assert_awaited_once();q.answer.assert_awaited_once_with("面板已关闭")
            self.bot.delete_message.assert_not_awaited()
            q.message.delete.side_effect=BadRequest("no permission")
            q.answer.reset_mock()
            await handle_callback(NS(callback_query=q),self.ctx)
            self.assertIn("无法删除",q.answer.call_args.args[0]);self.assertTrue(q.answer.call_args.kwargs["show_alert"])
