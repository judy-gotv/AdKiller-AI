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
        p = self.s._new_task(99,44,_origin(self.fwd),time.time()+300)
        self.s._attach_prompt(p,101)
        return p

    async def test_role_revocation_after_source_delete_does_not_ban(self):
        reviewer=101
        roles=self.db.module_roles
        roles.set_enabled(self.group.id,True)
        roles.set_role(self.group.id,reviewer,"review",True)
        async def member(cid,uid):
            if uid in (reviewer,1):
                return NS(status="administrator",user=User(uid,"Admin",uid==1),
                          can_delete_messages=True,can_restrict_members=True)
            return NS(status="member",user=User(uid,"Sender",False))
        self.bot.get_chat_member.side_effect=member
        async def delete(cid,mid):
            roles.revoke(cid,reviewer)
            return True
        self.bot.delete_message.side_effect=delete
        result=await self.s.review(self.bot,self.msg,reviewer)
        self.bot.delete_message.assert_awaited_once_with(self.group.id,self.msg.message_id)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertIn("已删除",result)
        self.assertIn("模块权限已变化",result)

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

    async def test_ai_configuration_revision_changed_during_sample_no_punishment(self):
        async def infer(**kwargs):
            self.engine.invalidate_audit_cache(self.group.id)
            return SpamVerdict(True, 99, "广告")
        self.llm.classify.side_effect = infer
        result = await self.s.review(self.bot,self.msg,99)
        self.assertIn("请重新查杀", result)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_action_receipts").fetchone()[0], 0)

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
        choices=self.db.conn.execute("SELECT token,chat_id FROM sample_task_choices").fetchall()
        self.assertEqual({c["chat_id"] for c in choices},{self.group.id,group_b.id})
        self.bot.ban_chat_member.assert_not_awaited()
        token=next(c["token"] for c in choices if c["chat_id"]==self.group.id)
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

    async def test_high_risk_sample_first_strike_executes_original_source(self):
        self.engine.mod_v22.set(self.group.id,"escalation",1)
        self.engine.mod_v22.set(self.group.id,"high_risk_direct",1)
        with patch("adkiller.guard.pilot_moderation", return_value=True):
            result=await self.s.review(self.bot,self.msg,99)
        self.assertIn("已删消息并永久封禁",result)
        self.bot.delete_message.assert_awaited_once_with(self.group.id,85)
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id,51,revoke_messages=True)
        row=self.db.conn.execute("SELECT * FROM sample_review_history").fetchone()
        self.assertEqual((row["deleted"],row["banned"]),("confirmed","confirmed"))

    async def test_high_risk_sample_delete_failure_no_followup_penalty(self):
        self.engine.mod_v22.set(self.group.id,"escalation",1)
        self.engine.mod_v22.set(self.group.id,"high_risk_direct",1)
        self.bot.delete_message.side_effect=BadRequest("message not found")
        with patch("adkiller.guard.pilot_moderation", return_value=True):
            result=await self.s.review(self.bot,self.msg,99)
        self.assertIn("未追加封禁",result)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_panel_switch_and_record_view(self):
        from adkiller.panel import build_panel_view, handle_callback
        await self.s.review(self.bot,self.msg,99)
        _, keyboard=build_panel_view(self.engine,self.engine.get_group_settings(self.group.id),page="audit")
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
        self.assertEqual(self.s._prompt_task(99,7).prompt_id,7)
        self.bot.ban_chat_member.assert_not_awaited()
        token=self.db.conn.execute("SELECT token FROM sample_task_choices").fetchone()[0]
        q=NS(message=NS(chat=self.private,message_id=7,reply_text=AsyncMock()),
             from_user=self.admin,data=f"sample:pick:{token}",answer=AsyncMock(),edit_message_reply_markup=AsyncMock())
        await handle_sample_callback(NS(callback_query=q),ctx)
        self.bot.ban_chat_member.assert_awaited_once_with(self.group.id,51,revoke_messages=True)

    async def test_current_threshold_after_ai_and_false_ban_outcome(self):
        async def infer(**kwargs):
            gs=self.engine.get_group_settings(self.group.id);gs.spam_score=100;gs.gray_zone_mute=False;self.db.save_group(gs)
            return SpamVerdict(True,85,"测试")
        self.llm.classify.side_effect=infer
        self.assertIn("请重新查杀",await self.s.review(self.bot,self.msg,99))
        self.bot.delete_message.assert_not_awaited()
        self.llm.classify.side_effect=None
        self.llm.classify.return_value=SpamVerdict(True,100,"测试")
        self.bot.ban_chat_member.return_value=False
        self.assertIn("封禁失败",await self.s.review(self.bot,self.msg,99))
        self.assertEqual(self.db.get_today_metrics(self.group.id)["bans"],0)

    async def test_source_and_receipt_survive_reopen_without_redo(self):
        result=await self.s.review(self.bot,self.msg,99)
        self.assertIn("已删消息并永久封禁",result)
        s2=SampleActions(self.engine)  # re-initialize durable tables
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_tasks").fetchone()[0],0)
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
            self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_tasks").fetchone()[0],0)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def _offer_sample(self, sample_id, prompt_id, source=None):
        source=source or self.fwd
        fake=NS(from_user=self.admin,forward_origin=source.forward_origin,text=source.text,
                reply_text=AsyncMock(return_value=NS(message_id=prompt_id)))
        await self.s.offer(self.bot,fake,sample_id,"诊断")
        return self.s._prompt_task(self.admin.id,prompt_id)

    async def _click(self, svc, token, prompt, actor=None):
        actor=actor or self.admin
        query=NS(message=NS(chat=Chat(actor.id,"private"),message_id=prompt,reply_text=AsyncMock()),
                 from_user=actor,data=token,answer=AsyncMock(),edit_message_reply_markup=AsyncMock(),
                 edit_message_text=AsyncMock())
        await handle_sample_callback(NS(callback_query=query),
            NS(bot=self.bot,application=NS(bot_data={"sample_actions":svc})))
        return query

    def _token_for(self, pending):
        return self.db.conn.execute("SELECT token FROM sample_task_choices WHERE task_id=?",
                                    (pending.task_id,)).fetchone()[0]

    async def test_two_forward_offers_survive_restart_independently(self):
        first=await self._offer_sample(44,701)
        # A different origin message, same owner; even an invalid new sample
        # should not evict either previous offer.
        origin_b=MessageOriginUser(self.now,User(52,"B",False))
        target_b=Message(86,self.now,self.group,from_user=origin_b.sender_user,text="其他广告")
        forward_b=Message(102,self.now,self.private,from_user=self.admin,
                           forward_origin=origin_b,text=target_b.text)
        self.s.observe(target_b)
        second=await self._offer_sample(45,702,forward_b)
        from telegram import MessageOriginHiddenUser
        hidden=Message(103,self.now,self.private,from_user=self.admin,
                         forward_origin=MessageOriginHiddenUser(self.now,"Hidden"),text="其他")
        self.assertIsNone(await self._offer_sample(46,703,hidden))
        tokens=[self._token_for(first),self._token_for(second)]
        self.assertIn("待确认 2 条",self.s.queue_view(99)[0])
        async def forward(uid,cid,mid,**kwargs):
            return self.fwd if mid==85 else forward_b
        self.bot.forward_message.side_effect=forward
        # Use a second actual SQLite connection and reconstructed engine/service to
        # represent a process restart. No callbacks are replayed automatically.
        db2=Storage(self.tmp.name+"/test.db");self.addCleanup(db2.close)
        engine2=GuardEngine(AppConfig(telegram_bot_token="test",owner_ids={99}),db2,self.llm)
        self.addAsyncCleanup(engine2.cas.close)
        engine2.get_profile=self.engine.get_profile
        resumed=SampleActions(engine2)
        self.bot.delete_message.assert_not_awaited()
        self.assertIn("待确认 2 条",resumed.queue_view(99)[0])
        # Confirm older task from its original card, then newer one.
        for token,prompt in zip(tokens,(701,702)):
            q=await self._click(resumed,"sample:pick:"+token,prompt)
            self.assertIn("已删消息并永久封禁",q.message.reply_text.await_args.args[0])
        self.assertEqual({call.args[1] for call in self.bot.ban_chat_member.await_args_list},{51,52})
        self.assertIn("待确认 0 条",resumed.queue_view(99)[0])
        # Wrong card or consumed token never acts again.
        await self._click(resumed,"sample:pick:"+tokens[0],702)
        self.assertEqual(self.bot.ban_chat_member.await_count,2)

    async def test_bound_link_uses_older_task_not_most_recent_owner_offer(self):
        first=await self._offer_sample(44,701)
        second=await self._offer_sample(45,702)
        reply=NS(from_user=self.admin,reply_to_message=NS(message_id=701),
                 text="https://t.me/c/12345/85",reply_text=AsyncMock())
        self.assertTrue(await self.s.on_link(self.bot,reply))
        self.assertEqual(self.s._task(99,first.task_id)["state"],"done")
        self.assertEqual(self.s._task(99,second.task_id)["state"],"waiting")
        self.bot.ban_chat_member.assert_awaited_once()

    async def test_queue_reopens_card_from_private_dashboard_with_original_expiry(self):
        first=await self._offer_sample(44,701)
        q=NS(message=NS(chat=self.private,message_id=6,reply_text=AsyncMock(return_value=NS(message_id=702))),
             from_user=self.admin,data=f"sample:task:{first.task_id}",answer=AsyncMock())
        await handle_sample_callback(NS(callback_query=q),NS(bot=self.bot,application=NS(bot_data={"sample_actions":self.s})))
        reopened=self.s._prompt_task(99,702)
        self.assertEqual(reopened.expires,first.expires)
        self.assertEqual(reopened.task_id,first.task_id)
        token=self._token_for(first)
        wrong=await self._click(self.s,"sample:pick:"+token,703)
        self.assertIn("失效",wrong.answer.await_args.args[0])
        self.bot.ban_chat_member.assert_not_awaited()
        await self._click(self.s,"sample:pick:"+token,702)
        self.bot.ban_chat_member.assert_awaited_once()

    async def test_wrong_owner_cannot_read_or_claim_and_expired_task_no_replay(self):
        first=await self._offer_sample(44,701)
        token=self._token_for(first)
        self.engine.cfg.owner_ids.add(98)
        other=User(98,"Other",False)
        q=await self._click(self.s,"sample:pick:"+token,701,other)
        self.assertIn("失效",q.answer.await_args.args[0])
        self.assertNotIn("#44",self.s.queue_view(98)[0])
        with self.db.conn:
            self.db.conn.execute("UPDATE sample_tasks SET expires=? WHERE id=?",(int(time.time())-1,first.task_id))
        resumed=SampleActions(self.engine)
        q=await self._click(resumed,"sample:pick:"+token,701)
        self.assertIn("失效",q.answer.await_args.args[0])
        self.assertIn("已过期",resumed.queue_view(99)[0])
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_interrupted_task_and_receipt_never_replayed(self):
        task=await self._offer_sample(44,701)
        token=self._token_for(task)
        now=int(time.time())
        with self.db.conn:
            self.db.conn.execute("UPDATE sample_tasks SET state='processing' WHERE id=?",(task.task_id,))
            self.db.conn.execute("INSERT INTO sample_action_receipts VALUES(?,?,?,?,?,?,?)",
                                 (self.group.id,85,99,44,98,"执行中/待核实",now))
            self.db.conn.execute("""INSERT INTO sample_review_history(chat_id,mid,requester,sample_id,score,created,deleted,banned)
                                    VALUES(?,?,?,?,?,?,?,?)""",(self.group.id,85,99,44,98,now,"confirmed","uncertain"))
        resumed=SampleActions(self.engine)
        self.assertIn("中断，需人工核实",resumed.queue_view(99)[0])
        view,_=resumed.history_view(self.group.id)
        self.assertIn("删除：已确认成功",view)
        self.assertIn("封禁：结果未确认",view)
        self.assertIn("进程中断",view)
        await self._click(resumed,"sample:pick:"+token,701)
        self.assertIn("已有查杀记录",await resumed.review(self.bot,self.msg,99))
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_cancel_one_task_does_not_cancel_another(self):
        first=await self._offer_sample(44,701)
        second=await self._offer_sample(45,702)
        q=await self._click(self.s,f"sample:cancel:{first.task_id}",7)
        self.assertIn("已取消",q.answer.await_args.args[0])
        self.assertEqual(self.s._task(99,first.task_id)["state"],"cancelled")
        self.assertEqual(self.s._task(99,second.task_id)["state"],"waiting")
        await self._click(self.s,"sample:pick:"+self._token_for(second),702)
        self.bot.ban_chat_member.assert_awaited_once()

    async def test_history_verified_actual_results_and_date_filter(self):
        # First action succeeds at delete but transport timeout leaves ban unclear.
        self.bot.ban_chat_member.side_effect=TimedOut()
        self.assertIn("封禁结果未确认",await self.s.review(self.bot,self.msg,99))
        text,_=self.s.history_view(self.group.id)
        self.assertIn(str(self.group.id),text)
        self.assertIn("100/100",text)
        self.assertIn("删除：已确认成功",text)
        self.assertIn("封禁：结果未确认",text)
        self.assertIn("封禁：Telegram 请求异常，结果待人工确认",text)
        self.assertIn("禁言：未执行",text)
        self.assertIn("理由：样本复查",text)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["bans"],0)
        with self.db.conn:
            self.db.conn.execute("UPDATE sample_review_history SET created=?",(int(time.time())-2*86400,))
        self.assertIn("暂无",self.s.history_view(self.group.id,1)[0])
        self.assertIn("封禁：结果未确认",self.s.history_view(self.group.id,7)[0])
        self.assertNotIn("封禁：结果未确认",self.s.history_view(-100555,7)[0])
        self.assertEqual(self.llm.classify.await_args.kwargs["chat_id"],self.group.id)

    async def test_history_dry_run_and_non_spam_no_false_success(self):
        gs=self.engine.get_group_settings(self.group.id);gs.dry_run=True;self.db.save_group(gs)
        self.assertIn("试运行拟处置",await self.s.review(self.bot,self.msg,99))
        view,_=self.s.history_view(self.group.id)
        self.assertIn("删除：未执行",view)
        self.assertIn("封禁：未执行",view)
        self.assertNotIn("已确认成功",view)
        self.llm.classify.return_value=SpamVerdict(False,52,"正常")
        await self.s.review(self.bot,self.msg,99)
        self.assertIn("未达到明确广告处置条件",self.s.history_view(self.group.id)[0])
        self.bot.delete_message.assert_not_awaited()

    async def test_history_open_from_group_private_and_recheck_admin_rights(self):
        from adkiller.panel import handle_callback
        await self.s.review(self.bot,self.msg,99)
        query=NS(data=f"cfg:sample_history:{self.group.id}",from_user=self.admin,
                 message=NS(chat=self.group,message_id=999),answer=AsyncMock(),edit_message_text=AsyncMock())
        ctx=NS(bot=self.bot,application=NS(bot_data={"engine":self.engine,"sample_actions":self.s}))
        await handle_callback(NS(callback_query=query),ctx)
        self.assertIn("删除：已确认成功",self.bot.send_message.await_args.args[1])
        self.assertEqual(self.bot.send_message.await_args.args[0],99)
        query.edit_message_text.assert_not_awaited()
        # Feature off does not prevent inspecting history; actual group admin still required.
        self.s.set_enabled(self.group.id,False)
        q=await self._click(self.s,f"sample:history:{self.group.id}:7:0",7)
        self.assertIn("最近 7 天",q.edit_message_text.await_args.args[0])
        self.bot.get_chat_member.side_effect=None
        self.bot.get_chat_member.return_value=NS(status="member")
        q=await self._click(self.s,f"sample:history:{self.group.id}:7:0",7)
        self.assertIn("真实管理员",q.answer.await_args.args[0])
        q.edit_message_text.assert_not_awaited()

    async def test_legacy_receipts_migrated_as_summary_not_inferred_success(self):
        with self.db.conn:
            self.db.conn.execute("DROP TABLE sample_review_history")
            self.db.conn.execute("DROP TABLE sample_history_migrations")
            self.db.conn.execute("INSERT INTO sample_action_receipts VALUES(?,?,?,?,?,?,?)",
                                 (self.group.id,85,99,44,98,"已删消息并永久封禁",int(time.time())))
        resumed=SampleActions(self.engine)
        view,_=resumed.history_view(self.group.id)
        self.assertIn("已删消息并永久封禁",view)
        self.assertIn("旧版未细分",view)
        self.assertNotIn("已确认成功",view)
        SampleActions(self.engine)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM sample_review_history").fetchone()[0],1)

    async def test_pending_confirmation_cannot_extend_original_48_hour_window(self):
        task=await self._offer_sample(44,701)
        token=self._token_for(task)
        # The original source was admissible, but aged out before the 15-minute
        # confirmation. This must not contact Telegram or sanction.
        with self.db.conn:
            self.db.conn.execute("UPDATE sample_tasks SET posted=? WHERE id=?",
                                 (int(time.time())-48*3600-1,task.task_id))
        q=await self._click(self.s,"sample:pick:"+token,701)
        self.assertIn("未删除、未处罚",q.message.reply_text.await_args.args[0])
        self.bot.forward_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_queue_limit_refuses_new_tasks_without_evicting_existing(self):
        from adkiller.sample_enforcement import TASK_LIMIT
        for i in range(TASK_LIMIT):
            self.assertIsNotNone(self.s._new_task(99,i+1,_origin(self.fwd)))
        fake=NS(from_user=self.admin,forward_origin=self.fwd.forward_origin,text=self.msg.text,
                reply_text=AsyncMock(return_value=NS(message_id=701)))
        await self.s.offer(self.bot,fake,501,"诊断")
        self.assertIn("队列已满，仅存档",fake.reply_text.await_args.args[0])
        self.assertIn(f"待确认 {TASK_LIMIT} 条", self.s.queue_view(99)[0])
        self.bot.delete_message.assert_not_awaited()

    async def test_group_reply_dm_failure_does_not_publish_ai_reason(self):
        self.llm.classify.return_value=SpamVerdict(False,30,"PRIVATE PROFILE DETAILS")
        self.bot.send_message.side_effect=BadRequest("chat not found")
        command = NS(chat=self.group,message_id=500,sender_chat=None,reply_to_message=self.msg,reply_text=AsyncMock())
        ctx=NS(application=NS(bot_data={"sample_actions":self.s}),bot=self.bot)
        await cmd_checkspam(NS(message=command,effective_user=self.admin),ctx)
        self.assertIn("无法发送私聊",command.reply_text.await_args.args[0])
        self.assertNotIn("PRIVATE PROFILE DETAILS",command.reply_text.await_args.args[0])
        self.assertIn("PRIVATE PROFILE DETAILS",self.s.history_view(self.group.id)[0])
        self.bot.delete_message.assert_not_awaited()
