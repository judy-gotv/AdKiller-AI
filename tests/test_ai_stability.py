"""0.2.6 AI reliable routing, guard safety and persistent budget tests (no network)."""
import asyncio
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from adkiller.ai_usage import AIUsageStore, AIBudgetExceeded, estimate_tokens
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient, AIContradiction, parse_verdict_json
from adkiller.panel import handle_callback, handle_private_owner_input, build_backup_view
from adkiller.storage import Storage
from test_adkiller import _fake_msg


def response(state=0, score=10, *, usage=True):
    return NS(choices=[NS(message=NS(content='{"state":%s,"spam_score":%s}' % (state,score)))],
              usage=NS(prompt_tokens=20,completion_tokens=3) if usage else None)


def error(code):
    exc=RuntimeError("mock failure")
    exc.status_code=code
    return exc


class TestAIStability(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=str(Path(temp.name)/"data.db")
        self.db=Storage(self.path)
        self.addCleanup(self.db.close)
        self.cfg=AppConfig(telegram_bot_token="test",owner_ids={999},cas_api_key="")
        self.llm=UniversalAIClient("test-primary","https://primary.example/v1","primary")
        self.addAsyncCleanup(self.llm.close)
        self.eng=GuardEngine(self.cfg,self.db,self.llm)
        self.infer=AsyncMock(return_value=response())
        self.llm.client.chat.completions.create=self.infer
        self.gs=self.eng.get_group_settings(-1001)
        self.gs.cas_enabled=False
        self.gs.announce_in_group=False
        self.db.save_group(self.gs)
        self.bot=NS(id=1, get_chat_administrators=AsyncMock(return_value=[]),
                    get_chat=AsyncMock(return_value=NS(photo=object(),bio="",personal_chat=None)),
                    get_chat_member=AsyncMock(return_value=NS(status="member")),
                    ban_chat_member=AsyncMock(), restrict_chat_member=AsyncMock(),
                    delete_message=AsyncMock(), send_message=AsyncMock(return_value=NS(message_id=101)))
        self.ctx=NS(application=NS(bot_data={"engine":self.eng}),bot=self.bot)

    async def route_backup(self,*,enabled=True):
        for field,value in (("base_url","https://standby.example/v1"),("model","backup"),
                            ("api_key","secret-standby-key")):
            await self.eng.update_backup_config(field=field,value=value)
        if enabled:
            nonce=self.eng.begin_backup_consent(999)
            await self.eng.confirm_backup_consent(999,nonce)
        mock=AsyncMock(return_value=response())
        self.llm.backup.client.chat.completions.create=mock
        return mock

    async def test_score_only_compatible_both_labels_and_conflict(self):
        self.assertEqual(parse_verdict_json('{"spam_score":98}')[:2],(True,98))
        self.assertEqual(parse_verdict_json('{"spam_score":60}')[:2],(False,60))
        self.assertEqual(parse_verdict_json('{"state":1}')[:2],(True,100))
        self.assertEqual(parse_verdict_json('{"is_spam":false}')[:2],(False,0))
        for raw in ('{"state":0,"spam_score":98}','{"state":1,"spam_score":12}',
                    '{"state":0,"is_spam":true,"spam_score":80}'):
            with self.assertRaises(AIContradiction):
                parse_verdict_json(raw)

    async def test_retry_same_input_then_valid(self):
        self.infer.side_effect=[response(0,98),response(1,95)]
        verdict=await self.llm.classify(summary_text="test",chat_id=-1001)
        self.assertTrue(verdict.is_spam)
        self.assertEqual(self.infer.await_count,2)
        self.assertEqual(self.infer.call_args_list[0].kwargs["messages"],self.infer.call_args_list[1].kwargs["messages"])
        self.assertEqual(self.eng.ai_usage.today(-1001),(2,46,46,0))

    async def test_guard_unresolved_conflict_never_punishes_and_persists_review(self):
        self.infer.return_value=response(0,98)
        self.gs.local_rules_enabled=True
        self.db.save_group(self.gs)
        msg=_fake_msg(msg_id=10,text="普通群友技术讨论，没有广告内容")
        await self.eng.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.assertEqual(self.infer.await_count,2)
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        row=self.db.conn.execute("SELECT first_review_status FROM user_stats").fetchone()
        self.assertEqual(row[0],"failed")
        self.assertEqual(self.eng.ai_usage.recent_reviews(-1001)[0]["mid"],10)
        self.assertTrue(any("裁决矛盾" in call.args[1] for call in self.bot.send_message.await_args_list))

    async def test_consistent_negative_gray_floor_never_punishes_or_caches(self):
        self.gs.spam_score=70  # gray floor is 60, prompt's negative band includes 60..64
        self.gs.gray_zone_mute=True
        self.db.save_group(self.gs)
        self.infer.return_value=response(0,60)
        msg=_fake_msg(msg_id=15,text="普通群聊语句")
        await self.eng.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.infer.assert_awaited_once()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        row=self.db.conn.execute("SELECT first_review_status FROM user_stats").fetchone()
        self.assertEqual(row[0],"done")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM action_logs WHERE dry_run=0").fetchone()[0],0)

    async def test_negative_profile_and_repeat_boost_stay_nonpunitive(self):
        self.gs.first_message_only=False
        self.gs.gray_zone_mute=True
        self.db.save_group(self.gs)
        self.infer.return_value=response(0,60)
        with patch("adkiller.guard.analyze_profile_risk",return_value=(["引流"],35,True)):
            for mid in (16,17):
                msg=_fake_msg(msg_id=mid,text="普通群聊测试语句")
                await self.eng.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.assertEqual(self.infer.await_count,2)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        self.assertEqual(len(self.eng.ai_usage.recent_reviews(-1001)),2)

    async def test_budget_blocks_retry_and_keeps_estimate_for_unknown(self):
        self.eng.ai_usage.set_limits(-1001,1,0)
        self.infer.return_value=response(0,98,usage=False)
        with self.assertRaises(AIContradiction):
            await self.llm.classify(summary_text="test",chat_id=-1001)
        self.infer.assert_awaited_once()
        req,charge,actual,unknown=self.eng.ai_usage.today(-1001)
        self.assertEqual((req,actual,unknown),(1,0,1))
        self.assertGreater(charge,0)
        with self.assertRaises(AIBudgetExceeded):
            await self.llm.classify(summary_text="other",chat_id=-1001)
        self.infer.assert_awaited_once()
        # Restart store retains today counters, limits, and reservation.
        with Storage(self.path) as other:
            self.assertEqual(AIUsageStore(other.conn).today(-1001),(req,charge,actual,unknown))

    async def test_guard_budget_exhausted_no_keyword_penalty_and_no_api(self):
        self.eng.ai_usage.set_limits(-1001,0,1)
        self.gs.local_rules_enabled=True
        self.db.save_group(self.gs)
        msg=_fake_msg(msg_id=11,text="测试需要送审的普通群消息")
        await self.eng.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.infer.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertIn("预算不足",self.eng.ai_usage.recent_reviews(-1001)[0]["reason"])

    async def test_request_cap_concurrent_group_isolation(self):
        self.eng.ai_usage.set_limits(-1001,1,0)
        results=await asyncio.gather(*[self.llm.classify(summary_text="test",chat_id=-1001) for _ in range(4)],return_exceptions=True)
        self.assertEqual(sum(isinstance(x,AIBudgetExceeded) for x in results),3)
        self.assertEqual(self.infer.await_count,1)
        await self.llm.classify(summary_text="other group",chat_id=-1002)
        self.assertEqual(self.infer.await_count,2)
        self.assertEqual(self.eng.ai_usage.today(-1002),(1,23,23,0))

    async def test_optin_failover_and_single_recovery(self):
        backup=await self.route_backup()
        self.infer.side_effect=error(401)
        await self.llm.classify(summary_text="test",chat_id=-1001)
        self.assertEqual(self.llm.last_route,"backup")
        self.infer.assert_awaited_once()
        backup.assert_awaited_once()
        await self.llm.classify(summary_text="test2",chat_id=-1001)
        self.infer.assert_awaited_once()
        self.assertEqual(backup.await_count,2)
        self.llm._primary_until=time.monotonic()-1
        self.infer.side_effect=None
        await self.llm.classify(summary_text="recovered",chat_id=-1001)
        self.assertEqual(self.llm.last_route,"primary")
        self.assertEqual(self.infer.await_count,2)
        self.assertEqual(backup.await_count,2)
        self.assertEqual(self.eng.ai_usage.today(-1001)[0],4)

    async def test_no_backup_if_disabled_and_no_backup_on_conflict(self):
        backup=await self.route_backup(enabled=False)
        self.infer.side_effect=error(401)
        with self.assertRaises(RuntimeError):
            await self.llm.classify(summary_text="test",chat_id=-1001)
        backup.assert_not_awaited()
        backup=await self.route_backup()
        self.infer.side_effect=None
        self.infer.return_value=response(0,98)
        with self.assertRaises(AIContradiction):
            await self.llm.classify(summary_text="test",chat_id=-1001)
        self.assertEqual(self.infer.await_count,3)
        backup.assert_not_awaited()

    async def test_backup_cannot_bypass_group_limit(self):
        backup=await self.route_backup()
        self.eng.ai_usage.set_limits(-1001,1,0)
        self.infer.side_effect=error(429)
        with self.assertRaises(AIBudgetExceeded):
            await self.llm.classify(summary_text="test",chat_id=-1001)
        self.infer.assert_awaited_once()
        backup.assert_not_awaited()

    async def test_group_probe_is_budgeted(self):
        self.eng.ai_usage.set_limits(-1001,1,0)
        self.llm.vision_supported=True
        result=await self.llm.probe_capabilities(chat_id=-1001)
        self.assertTrue(result.text_ok)
        self.assertFalse(result.vision_supported)
        self.assertTrue(self.llm.vision_supported) # group limit must not disable global ability
        self.infer.assert_awaited_once()

    async def test_backup_panel_input_and_stale_confirmation_and_restart(self):
        async def click(data,uid=999,chat=999,typ="private"):
            q=NS(data=data,from_user=NS(id=uid),message=NS(chat=NS(id=chat,type=typ)),
                 answer=AsyncMock(),edit_message_text=AsyncMock())
            await handle_callback(NS(callback_query=q),self.ctx)
            return q
        async def send(text):
            msg=NS(chat=NS(id=999,type="private"),text=text,delete=AsyncMock(),reply_text=AsyncMock())
            await handle_private_owner_input(NS(message=msg,effective_user=NS(id=999)),self.ctx)
            return msg
        denied=await click("aiconf:backup_url",uid=123,chat=123)
        denied.edit_message_text.assert_not_awaited()
        for callback,value in (("url","https://standby.example/v1"),("model","testmodel"),("key","secret-private-key")):
            await click("aiconf:backup_"+callback)
            msg=await send(value)
            self.assertIn("已保存",msg.reply_text.await_args.args[0])
            self.assertNotIn("secret-private-key",msg.reply_text.await_args.args[0])
            if callback=="key": msg.delete.assert_awaited_once()
        self.assertFalse(self.llm.backup_enabled)
        confirm=await click("aiconf:backup_confirm")
        callback=confirm.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await click(callback)
        self.assertTrue(self.llm.backup_enabled)
        llm2=UniversalAIClient("test-primary","https://primary.example/v1","primary")
        self.addAsyncCleanup(llm2.close)
        with Storage(self.path) as db2:
            eng2=GuardEngine(self.cfg,db2,llm2)
            self.assertTrue(llm2.backup_enabled)
            self.assertNotIn("secret-private-key",build_backup_view(eng2)[0])
        confirm=await click("aiconf:backup_confirm")
        stale=confirm.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await click("aiconf:backup_url")
        await send("https://replacement.example/v1")
        await click(stale)
        self.assertFalse(self.llm.backup_enabled)
        self.assertEqual(self.eng.backup_config()["api_key"],"")

    async def test_group_budget_panel_owner_receipt(self):
        self.eng.check_admin_perm=AsyncMock(return_value=True)
        async def click(data,uid=999):
            q=NS(data=data,from_user=NS(id=uid),message=NS(chat=NS(id=-1001,type="supergroup")),
                 answer=AsyncMock(),edit_message_text=AsyncMock())
            await handle_callback(NS(callback_query=q),self.ctx)
            return q
        await click("cfg:budget_req:-1001",uid=123)
        self.bot.send_message.assert_not_awaited()
        await click("cfg:budget_req:-1001")
        msg=NS(chat=NS(id=999,type="private"),text="17",reply_text=AsyncMock())
        await handle_private_owner_input(NS(message=msg,effective_user=NS(id=999)),self.ctx)
        self.assertEqual(self.eng.ai_usage.limits(-1001),(17,0))
        self.assertIn("已保存每日请求上限",msg.reply_text.await_args.args[0])
        await click("cfg:budget_tok:-1001")
        msg.text="-1"
        await handle_private_owner_input(NS(message=msg,effective_user=NS(id=999)),self.ctx)
        self.assertEqual(self.eng.ai_usage.limits(-1001),(17,0))
        self.assertIn("请输入",msg.reply_text.await_args.args[0])
