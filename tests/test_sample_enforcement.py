"""Real SQLite + mocked Bot API exercises for source-bound sample enforcement."""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, MessageOriginUser, User
from telegram.error import BadRequest, TimedOut

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import SpamVerdict, UniversalAIClient
from adkiller.sample_enforcement import SampleActions, _origin, Pending, cmd_checkspam, handle_sample_callback
from adkiller.storage import Storage


class SampleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Storage(self.tmp.name + "/test.db")
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("test", "https://example.invalid/v1", "mock")
        self.addAsyncCleanup(self.llm.close)
        self.llm.classify = AsyncMock(return_value=SpamVerdict(True, 98, "测试广告"))
        self.engine = GuardEngine(AppConfig(telegram_bot_token="test", owner_ids={99}), self.db, self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.s = SampleActions(self.engine)
        self.admin = User(99, "Admin", False)
        self.actor = User(51, "Sender", False)
        self.group = Chat(-10012345, "supergroup", title="A")
        self.private = Chat(99, "private")
        self.now = datetime.fromtimestamp(int(time.time())-10, timezone.utc)
        self.msg = Message(85, self.now, self.group, from_user=self.actor, text="测试广告消息")
        self.fwd = Message(100, datetime.now(timezone.utc), self.private, from_user=self.admin,
                           forward_origin=MessageOriginUser(self.now, self.actor), text=self.msg.text)
        self.s.set_enabled(self.group.id, True)
        gs = self.engine.get_group_settings(self.group.id, self.group.title)
        gs.announce_in_group = False
        self.db.save_group(gs)
        self.db.moderation.set_enabled(self.group.id, "dm_log", False)
        self.engine.get_profile = AsyncMock(return_value={"full_name":"Sender","bio":"","username":"","has_photo":True})
        async def member(cid, uid):
            return NS(status="administrator", can_delete_messages=True, can_restrict_members=True) if uid in (1,99) else NS(status="member")
        self.bot = NS(id=1, get_chat_member=AsyncMock(side_effect=member),
                      get_chat=AsyncMock(return_value=self.group), forward_message=AsyncMock(return_value=self.fwd),
                      delete_message=AsyncMock(return_value=True), ban_chat_member=AsyncMock(return_value=True),
                      restrict_chat_member=AsyncMock(return_value=True), ban_chat_sender_chat=AsyncMock(return_value=True),
                      send_message=AsyncMock(return_value=NS(message_id=7)), username="bot")
        self.s.observe(self.msg)

    def pending(self):
        p = Pending(99, 44, _origin(self.fwd), time.time()+300, 101)
        self.s.pending[99] = p
        return p

    async def test_forward_confirmed_source_real_delete_then_ban(self):
        result = await self.s.execute_forward(self.bot, self.pending(), self.group.id, 85)
        self.assertIn("已删消息并永久封禁", result)
        self.assertIn("#85", result)
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id, 51, revoke_messages=True)
        self.assertIn((self.group.id, 85), [c.args for c in self.bot.delete_message.await_args_list])
        self.assertEqual(self.bot.forward_message.await_count, 2)
        self.assertIn("已删消息并永久封禁", self.db.conn.execute("SELECT result FROM sample_action_receipts").fetchone()[0])
        self.assertEqual(self.db.get_today_metrics(self.group.id)["bans"], 1)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["deletes"], 1)

    async def test_no_source_no_forward_no_punishment(self):
        result = await self.s.execute_forward(self.bot, self.pending(), self.group.id, 86)
        self.assertIn("未删除、未处罚", result)
        self.bot.forward_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_source_mismatch(self):
        self.bot.forward_message.return_value = Message(101, self.now, self.private, from_user=self.admin,
            forward_origin=MessageOriginUser(self.now, self.actor), text="其他内容")
        result = await self.s.execute_forward(self.bot, self.pending(), self.group.id, 85)
        self.assertIn("未删除、未处罚", result)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_edit_during_analysis_invalidates_source(self):
        async def infer(**kwargs):
            self.s.observe(Message(85, self.now, self.group, from_user=self.actor, text="改为其他内容"))
            return SpamVerdict(True, 98, "测试")
        self.llm.classify.side_effect = infer
        result = await self.s.execute_forward(self.bot, self.pending(), self.group.id, 85)
        self.assertIn("审核期间原消息已变化", result)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_original_delete_failure_no_ban(self):
        async def delete(cid, mid):
            if cid == self.group.id:
                raise BadRequest("message to delete not found")
            return True
        self.bot.delete_message.side_effect = delete
        result = await self.s.execute_forward(self.bot, self.pending(), self.group.id, 85)
        self.assertIn("未追加封禁/禁言", result)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_dry_run_only_records(self):
        gs = self.engine.get_group_settings(self.group.id); gs.dry_run = True; self.db.save_group(gs)
        result = await self.s.review(self.bot, self.msg, 99)
        self.assertIn("试运行拟处置", result)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_action_receipts").fetchone()[0], 0)

    async def test_gray_zone_and_threshold(self):
        self.llm.classify.return_value = SpamVerdict(True, 70, "灰区")
        result = await self.s.review(self.bot, self.msg, 99)
        self.assertIn("禁言", result)
        self.bot.restrict_chat_member.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_contradictory_ai_and_low_scores_not_punished(self):
        for verdict in (SpamVerdict(False, 98, "正常"), SpamVerdict(True, 25, "低风险")):
            self.llm.classify.return_value = verdict
            self.assertIn("未达到", await self.s.review(self.bot, self.msg, 99))
        self.bot.delete_message.assert_not_awaited()

    async def test_current_permissions_and_whitelist(self):
        self.db.trust_user(self.group.id, 51, "trusted")
        self.assertIn("白名单", await self.s.review(self.bot, self.msg, 99))
        self.db.untrust_user(self.group.id, 51)
        self.bot.get_chat_member.side_effect = TimedOut()
        self.assertIn("权限", await self.s.review(self.bot, self.msg, 99))
        self.bot.delete_message.assert_not_awaited()
        self.llm.classify.assert_not_awaited()

    async def test_group_switch_off_during_review(self):
        async def infer(**kwargs):
            self.s.set_enabled(self.group.id, False)
            return SpamVerdict(True, 99, "广告")
        self.llm.classify.side_effect = infer
        self.assertIn("未处置", await self.s.review(self.bot, self.msg, 99))
        self.bot.delete_message.assert_not_awaited()

    async def test_duplicate_callback_and_receipt(self):
        pending = self.pending()
        first, second = await asyncio.gather(self.s.execute_forward(self.bot, pending, self.group.id, 85),
                                             self.s.execute_forward(self.bot, pending, self.group.id, 85))
        self.assertIn("已删消息并永久封禁", first)
        self.assertIn("已失效", second)
        self.assertIn("已有查杀记录", await self.s.review(self.bot, self.msg, 99))
        self.bot.ban_chat_member.assert_awaited_once()

    async def test_group_reply_command_receipt(self):
        command = NS(chat=self.group, message_id=900, sender_chat=None, reply_to_message=self.msg,
                     reply_text=AsyncMock())
        update = NS(message=command, effective_user=self.admin)
        ctx = NS(application=NS(bot_data={"sample_actions":self.s}), bot=self.bot)
        await cmd_checkspam(update, ctx)
        self.bot.ban_chat_member.assert_awaited_once()
        self.assertTrue(self.engine.consume_handled_command(self.group.id, 900))
        self.assertIn("私聊", command.reply_text.await_args.args[0])

    async def test_forwarded_source_not_indexed_under_wrong_sender(self):
        self.s.observe(Message(85, self.now, self.group, from_user=User(52,"Relay",False),
                               text=self.msg.text, forward_origin=MessageOriginUser(self.now,self.actor)))
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_sources").fetchone()[0], 0)
        self.assertIn("未删除、未处罚", await self.s.execute_forward(self.bot, self.pending(), self.group.id, 85))
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_candidate_confirmation_routes_only_bound_group(self):
        group_b = Chat(-10067890, "supergroup", title="B")
        self.engine.get_group_settings(group_b.id, "B")
        self.s.set_enabled(group_b.id, True)
        self.s.observe(Message(85,self.now,group_b,from_user=self.actor,text=self.msg.text))
        fake_message = NS(from_user=self.admin, forward_origin=self.fwd.forward_origin, text=self.msg.text,
                           reply_text=AsyncMock(return_value=NS(message_id=700)))
        await self.s.offer(self.bot, fake_message, 44, "原诊断")
        choices = list(self.s.choices.items())
        self.assertEqual({c[1][1] for c in choices}, {self.group.id, group_b.id})
        self.bot.ban_chat_member.assert_not_awaited()
        token = next(k for k,c in choices if c[1] == self.group.id)
        private_msg = NS(chat=self.private, message_id=700, reply_text=AsyncMock())
        query=NS(message=private_msg, from_user=self.admin, data="sample:pick:"+token,
                 answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        ctx=NS(application=NS(bot_data={"sample_actions":self.s}),bot=self.bot)
        await handle_sample_callback(NS(callback_query=query),ctx)
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id,51,revoke_messages=True)
        self.assertIn("已删消息并永久封禁", private_msg.reply_text.await_args.args[0])

    async def test_private_link_explicit_exact_source(self):
        self.pending()
        reply=NS(from_user=self.admin,reply_to_message=NS(message_id=101),
                 text="https://t.me/c/12345/85",reply_text=AsyncMock())
        self.assertTrue(await self.s.on_link(self.bot,reply))
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id,51,revoke_messages=True)

    async def test_comment_link_is_not_a_group_message_link(self):
        self.pending()
        reply=NS(from_user=self.admin,reply_to_message=NS(message_id=101),
                 text="https://t.me/example/85?comment=42",reply_text=AsyncMock())
        self.assertTrue(await self.s.on_link(self.bot,reply))
        self.bot.forward_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_too_old_and_promoted_member_protected(self):
        older = datetime.fromtimestamp(int(time.time())-49*3600,timezone.utc)
        old = Message(78,older,self.group,from_user=self.actor,text=self.msg.text)
        self.assertIn("48 小时",await self.s.review(self.bot,old,99))
        self.bot.get_chat_member.side_effect = None
        self.bot.get_chat_member.return_value = NS(status="administrator",can_delete_messages=True,can_restrict_members=True)
        self.assertIn("普通在群成员",await self.s.review(self.bot,self.msg,99))
        self.llm.classify.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()

    async def test_disabled_is_default_and_index_cleared(self):
        self.assertFalse(self.s.enabled(-100555))
        self.s.set_enabled(self.group.id,False)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_sources").fetchone()[0],0)
        self.assertIn("未开启",await self.s.review(self.bot,self.msg,99))
        self.bot.delete_message.assert_not_awaited()

    async def test_group_reply_edited_while_ai_running(self):
        async def infer(**kwargs):
            self.s.observe(Message(85,self.now,self.group,from_user=self.actor,text="编辑内容",
                                  edit_date=datetime.now(timezone.utc)))
            return SpamVerdict(True,98,"测试")
        self.llm.classify.side_effect=infer
        command = NS(chat=self.group,message_id=500,sender_chat=None,reply_to_message=self.msg,
                     reply_text=AsyncMock())
        ctx=NS(application=NS(bot_data={"sample_actions":self.s}),bot=self.bot)
        await cmd_checkspam(NS(message=command,effective_user=self.admin),ctx)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertIn("审核期间原消息已变化",self.bot.send_message.await_args.args[1])

    async def test_channel_reply_uses_original_group_channel_policy(self):
        channel=Chat(-10099999,"channel",title="External")
        message=Message(90,self.now,self.group,from_user=User(136817688,"Channel",True),
                        sender_chat=channel,text="广告")
        result=await self.s.review(self.bot,message,99)
        self.assertIn("请复核",result)  # external channel AI mode deletes, never silently bans channel
        self.bot.ban_chat_sender_chat.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(self.group.id,90)

    async def test_tiered_mode_first_strike_warns_without_punishment(self):
        self.engine.mod_v22.set(self.group.id,"escalation",1)
        with patch("adkiller.guard.pilot_moderation", return_value=True):
            result=await self.s.review(self.bot,self.msg,99)
        self.assertIn("已提醒",result)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_panel_switch_and_record_view(self):
        from adkiller.panel import build_panel_view, handle_callback
        await self.s.review(self.bot,self.msg,99)
        _, keyboard=build_panel_view(self.engine,self.engine.get_group_settings(self.group.id))
        self.assertTrue(any((b.callback_data or "").startswith("cfg:sample_menu:") for row in keyboard.inline_keyboard for b in row))
        query=NS(data=f"cfg:sample_menu:{self.group.id}",from_user=self.admin,
                 message=NS(chat=self.group,message_id=999),answer=AsyncMock(),edit_message_text=AsyncMock())
        ctx=NS(bot=self.bot,application=NS(bot_data={"engine":self.engine,"sample_actions":self.s}))
        await handle_callback(NS(callback_query=query),ctx)
        self.assertIn("已删消息并永久封禁", query.edit_message_text.await_args.args[0])
        query.data=f"cfg:sample_toggle:{self.group.id}"
        await handle_callback(NS(callback_query=query),ctx)
        self.assertFalse(self.s.enabled(self.group.id))

    async def test_actual_handler_graph(self):
        from adkiller.main import build_application
        from telegram.ext import CommandHandler, CallbackQueryHandler
        app=build_application(self.engine,"123456:TEMP_LOCAL_TEST_TOKEN")
        self.addAsyncCleanup(app.bot.request.shutdown)
        self.assertTrue(any(isinstance(h,CommandHandler) and "checkspam" in h.commands and h.callback is cmd_checkspam for h in app.handlers[0]))
        self.assertTrue(any(isinstance(h,CallbackQueryHandler) and h.callback is handle_sample_callback for h in app.handlers[0]))

    async def test_private_forward_diagnostic_entry_point(self):
        from adkiller.panel import handle_private_owner_input
        self.fwd.set_bot(self.bot)
        ctx=NS(bot=self.bot,application=NS(bot_data={"engine":self.engine,"sample_actions":self.s}))
        await handle_private_owner_input(NS(message=self.fwd,effective_user=self.admin),ctx)
        self.assertEqual(len(self.db.list_forwarded_samples()),1)
        self.assertIn("样本诊断",self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("可能的群消息",self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.s.pending[99].prompt_id,7)
        self.bot.ban_chat_member.assert_not_awaited()
        token=next(iter(self.s.choices))
        q=NS(message=NS(chat=self.private,message_id=7,reply_text=AsyncMock()),
             from_user=self.admin,data=f"sample:pick:{token}",answer=AsyncMock(),edit_message_reply_markup=AsyncMock())
        await handle_sample_callback(NS(callback_query=q),ctx)
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id,51,revoke_messages=True)

    async def test_current_threshold_after_ai_and_false_ban_outcome(self):
        async def infer(**kwargs):
            gs=self.engine.get_group_settings(self.group.id);gs.spam_score=100;gs.gray_zone_mute=False;self.db.save_group(gs)
            return SpamVerdict(True,85,"测试")
        self.llm.classify.side_effect=infer
        self.assertIn("未达到",await self.s.review(self.bot,self.msg,99))
        self.bot.delete_message.assert_not_awaited()
        self.llm.classify.side_effect=None
        self.llm.classify.return_value=SpamVerdict(True,100,"测试")
        self.bot.ban_chat_member.return_value=False
        self.assertIn("封禁失败",await self.s.review(self.bot,self.msg,99))
        self.assertEqual(self.db.get_today_metrics(self.group.id)["bans"],0)

    async def test_source_and_receipt_survive_reopen_without_redo(self):
        result=await self.s.review(self.bot,self.msg,99)
        self.assertIn("已删消息并永久封禁",result)
        s2=SampleActions(self.engine)  # re-initialize durable tables, not pending confirmations
        self.assertEqual(s2.pending,{})
        self.assertIn("已有查杀记录",await s2.review(self.bot,self.msg,99))
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.bot.ban_chat_member.assert_awaited_once()

    async def test_user_or_bot_rights_revoked_after_review(self):
        async def infer(**kwargs):
            self.bot.get_chat_member.side_effect=None
            self.bot.get_chat_member.return_value=NS(status="member")
            return SpamVerdict(True,98,"测试")
        self.llm.classify.side_effect=infer
        self.assertIn("权限",await self.s.review(self.bot,self.msg,99))
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_hidden_and_channel_origin_never_offer_group_action(self):
        from telegram import MessageOriginHiddenUser, MessageOriginChannel
        for origin in (MessageOriginHiddenUser(self.now,"Hidden"),
                       MessageOriginChannel(self.now,Chat(-10099999,"channel",title="Source"),85)):
            fake=NS(from_user=self.admin,forward_origin=origin,text=self.msg.text,reply_text=AsyncMock())
            await self.s.offer(self.bot,fake,44,"诊断")
            self.assertIn("无法验证",fake.reply_text.await_args.args[0])
            self.assertNotIn(99,self.s.pending)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
