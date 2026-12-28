"""Real entrypoint regressions for the cache-budget and tier-execution fixes."""
from __future__ import annotations

import asyncio
import sqlite3
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, Forbidden, TimedOut

from adkiller.ai_usage import AIBudgetExceeded
from adkiller.llm import AIContradiction, AIReviewPolicyChanged, SpamVerdict
from adkiller.moderation_v22 import ModerationV22, handle_panel
from adkiller.panel import build_budget_view, cmd_start_private
from adkiller.xray import extract_xray
from test_adkiller import _fake_msg
import test_moderation_v22 as _fixture_module

# Reuse the same real SQLite + mocked Telegram fixture without importing its tests
# into discovery a second time.
class PenaltyExecution028Tests(unittest.IsolatedAsyncioTestCase):
    setUp = _fixture_module.ModerationV22Tests.setUp
    msg = _fixture_module.ModerationV22Tests.msg
    actions = _fixture_module.ModerationV22Tests.actions

    def enable_llm(self, *, ladder=False, direct=False, score=99):
        self.llm.is_configured = True
        self.llm.classify.return_value = SpamVerdict(True, score, "测试环境模拟广告")
        if ladder:
            self.store.set(-1001, "escalation", 1)
        if direct:
            self.store.set(-1001, "high_risk_direct", 1)

    def receipt(self, mid):
        row = self.storage.conn.execute(
            "SELECT action,outcome,warning_state,deletion_state,punishment_state "
            "FROM mv22_strikes WHERE chat=-1001 AND mid=?", (mid,),
        ).fetchone()
        return tuple(row) if row else None

    def source_fp(self, text):
        return self.engine.spam_cache.fingerprint_message(
            -1001, extract_xray(_fake_msg(chat_id=-1001, msg_id=3, user_id=77, text=text)), None
        )

    async def test_optional_cache_real_budget_exhaustion_does_not_stop_valid_actor_verdict(self):
        self.enable_llm(ladder=True,direct=True)
        self.engine.ai_usage.set_limits(-1001, 2, 0)
        text = "这是一条人工构造的同内容独立复核预算边界测试"
        provider_calls = []

        async def classify(*, summary_text, **kwargs):
            # Exercise the actual durable allowance, reserve BEFORE the fake provider.
            reservation = self.engine.ai_usage.reserve(-1001, [{"role":"user","content":summary_text}])
            provider_calls.append(summary_text)
            self.engine.ai_usage.finish(reservation, (10,2,0), succeeded=True)
            return SpamVerdict(True,99,"模型实际成功的明确广告")

        self.llm.classify.side_effect = classify
        await self.msg(1, text, uid=42)
        await self.msg(2, text, uid=43)
        self.assertEqual(len(provider_calls),2)
        self.assertEqual(self.llm.classify.await_count,3)  # optional reservation denied locally
        self.assertEqual(self.engine.ai_usage.today(-1001)[0],2)
        self.assertEqual([a.args[1] for a in self.bot.ban_chat_member.await_args_list],[42,43])
        self.assertEqual(self.storage.get_today_metrics(-1001)["cache_review_budget_skips"],1)
        self.assertIsNone(self.engine.spam_cache.lookup(self.source_fp(text)))
        self.assertTrue(any("可选纯内容缓存复核额度不足" in row["reason"] for row in self.actions()))
        self.assertIn("跳过 1 次", build_budget_view(self.engine,self.group)[0])
        # New actor cannot fall back to a cache or bypass primary budget.
        await self.msg(3, text, uid=44)
        self.assertEqual(len(provider_calls),2)
        self.assertEqual(self.bot.ban_chat_member.await_count,2)
        self.assertTrue(any(row["trigger_type"]=="ai_budget" for row in self.actions()))

    async def test_optional_cache_conflict_or_negative_still_fails_closed(self):
        self.enable_llm()
        for index,bad in enumerate((SpamVerdict(False,5,"纯内容正常"),SpamVerdict(False,99,"标签矛盾"),
                                   AIContradiction("复核失败"),AIReviewPolicyChanged("政策改变"))):
            text = f"这是一条人工构造的独立复核不一致安全样本 {index}"
            self.llm.classify.side_effect = [SpamVerdict(True,99,"广告"),SpamVerdict(True,99,"广告"),bad]
            actor = 100+index*2
            await self.msg(10+index*2,text,uid=actor)
            await self.msg(11+index*2,text,uid=actor+1)
            self.assertIsNone(self.engine.spam_cache.lookup(self.source_fp(text)))
        self.assertEqual([a.args[1] for a in self.bot.ban_chat_member.await_args_list],[100,102,104,106])
        self.assertEqual(self.storage.get_today_metrics(-1001)["cache_review_budget_skips"],0)

    async def test_optional_quota_does_not_rescue_policy_change_or_storage_failure(self):
        self.enable_llm()
        text = "人工构造的独立复核时改变审核配置的测试"
        await self.msg(101,text,uid=80)
        self.bot.ban_chat_member.reset_mock()
        async def recheck(**kwargs):
            if "纯消息内容独立复核" in kwargs["summary_text"]:
                gs=self.engine.get_group_settings(-1001)
                gs.group_topic="已经改变审核策略"
                self.storage.save_group(gs)
                raise AIBudgetExceeded("额度不足")
            return SpamVerdict(True,99,"广告")
        self.llm.classify.side_effect = recheck
        await self.msg(102,text,uid=81)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.storage.get_today_metrics(-1001)["cache_review_budget_skips"],0)

        text2 = "人工构造的独立复核时数据库预算核实失败测试"
        self.llm.classify.side_effect = None
        await self.msg(103,text2,uid=82)
        self.bot.ban_chat_member.reset_mock()
        async def storage_failure(**kwargs):
            if "纯消息内容独立复核" in kwargs["summary_text"]:
                raise AIBudgetExceeded("无法核实额度") from sqlite3.OperationalError("test issue")
            return SpamVerdict(True,99,"广告")
        self.llm.classify.side_effect = storage_failure
        await self.msg(104,text2,uid=83)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.storage.get_today_metrics(-1001)["cache_review_budget_skips"],0)

    async def test_boost_only_verdict_does_not_bypass_optional_budget(self):
        self.enable_llm(score=70)
        self.group.spam_score=80
        self.storage.save_group(self.group)
        text="这是一条人工构造的仅画像加权达阈值的样本"
        self.llm.classify.side_effect=[SpamVerdict(True,70,"可疑"),SpamVerdict(True,70,"可疑"),AIBudgetExceeded("额度不足")]
        with patch("adkiller.guard.analyze_profile_risk",return_value=(["引流"],20,True)):
            await self.msg(201,text,uid=80)
            await self.msg(202,text,uid=81)
        self.assertEqual([a.args[1] for a in self.bot.ban_chat_member.await_args_list],[80])
        self.assertEqual(self.storage.get_today_metrics(-1001)["cache_review_budget_skips"],0)

    async def test_failed_first_warning_does_not_escalate_and_same_message_does_not_replay(self):
        self.enable_llm(ladder=True)
        group_warning = []
        fail_once=True
        async def send(cid,text,**kwargs):
            nonlocal fail_once
            if "reply_to_message_id" in kwargs:
                group_warning.append(kwargs["reply_to_message_id"])
                if fail_once:
                    fail_once=False
                    raise Forbidden("test warning failure")
            return NS(message_id=909)
        self.bot.send_message.side_effect=send
        await self.msg(301,"人工构造广告文本第一条")
        self.assertEqual(self.receipt(301),("warn","failed","failed","not_sent","not_sent"))
        await self.msg(301,"人工构造广告文本第一条")
        self.assertEqual(group_warning,[301])
        await self.msg(302,"人工构造广告文本第二条")
        self.assertEqual(self.receipt(302),("warn","confirmed","confirmed","not_sent","not_sent"))
        self.bot.restrict_chat_member.assert_not_awaited()
        await self.msg(303,"人工构造广告文本第三条")
        self.assertEqual(self.receipt(303),("mute_review","confirmed","not_sent","confirmed","confirmed"))
        self.bot.ban_chat_member.assert_not_awaited()
        await self.msg(304,"人工构造广告文本第四条")
        self.assertEqual(self.receipt(304),("ban","confirmed","not_sent","confirmed","confirmed"))
        self.assertEqual(self.bot.ban_chat_member.await_count,1)

    async def test_uncertain_warning_and_partial_mute_never_advance(self):
        self.enable_llm(ladder=True)
        first=True
        async def send(cid,text,**kwargs):
            nonlocal first
            if "reply_to_message_id" in kwargs and first:
                first=False
                raise TimedOut("test ambiguity")
            return NS(message_id=909)
        self.bot.send_message.side_effect=send
        await self.msg(401,"人工构造广告文本第一条")
        self.assertEqual(self.receipt(401)[1:3],("uncertain","uncertain"))
        await self.msg(402,"人工构造广告文本第二条")
        self.assertEqual(self.receipt(402)[0:2],("warn","confirmed"))
        self.bot.restrict_chat_member.side_effect=BadRequest("test action rejected")
        await self.msg(403,"人工构造广告文本第三条")
        self.assertEqual(self.receipt(403),("mute_review","partial","not_sent","confirmed","failed"))
        self.bot.restrict_chat_member.side_effect=None
        await self.msg(404,"人工构造广告文本第四条")
        self.assertEqual(self.receipt(404)[0:2],("mute_review","confirmed"))
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_partial_direct_ban_unknown_does_not_replay(self):
        self.enable_llm(ladder=True,direct=True)
        self.bot.ban_chat_member.side_effect=TimedOut("test ambiguous ban")
        await self.msg(501,"人工构造高风险广告测试原消息")
        self.assertEqual(self.receipt(501),("ban","partial","not_sent","confirmed","uncertain"))
        await self.msg(501,"人工构造高风险广告测试原消息")
        self.bot.ban_chat_member.assert_awaited_once()
        # Turn bypass off; old ambiguous denial cannot count as a strike.
        self.store.set(-1001,"high_risk_direct",0)
        await self.msg(502,"人工构造下一条广告测试消息")
        self.assertEqual(self.receipt(502)[0:2],("warn","confirmed"))

    async def test_concurrent_different_message_not_blindly_advanced(self):
        self.enable_llm(ladder=True)
        entered=asyncio.Event()
        release=asyncio.Event()
        async def send(cid,text,**kwargs):
            if kwargs.get("reply_to_message_id")==601:
                entered.set()
                await release.wait()
            return NS(message_id=909)
        self.bot.send_message.side_effect=send
        first=asyncio.create_task(self.msg(601,"人工构造第一条广告文本"))
        try:
            await asyncio.wait_for(entered.wait(),timeout=2)
            await asyncio.wait_for(self.msg(602,"人工构造第二条广告文本"),timeout=2)
            self.assertEqual(self.receipt(601)[1],"pending")
            self.assertIsNone(self.receipt(602))
            self.assertTrue(any(row["trigger_type"]=="tier_busy" for row in self.actions()))
            self.bot.restrict_chat_member.assert_not_awaited()
        finally:
            release.set()
            await first
        self.assertEqual(self.receipt(601)[0:2],("warn","confirmed"))
        await self.msg(603,"人工构造第三条广告文本")
        self.assertEqual(self.receipt(603)[0:2],("mute_review","confirmed"))

    async def test_cancellation_leaves_unknown_no_advance(self):
        self.enable_llm(ladder=True)
        entered=asyncio.Event()
        async def send(cid,text,**kwargs):
            if kwargs.get("reply_to_message_id")==701:
                entered.set()
                await asyncio.Event().wait()
            return NS(message_id=909)
        self.bot.send_message.side_effect=send
        task=asyncio.create_task(self.msg(701,"人工构造审核取消广告样本"))
        await asyncio.wait_for(entered.wait(),timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.receipt(701)[1:3],("uncertain","uncertain"))
        await self.msg(702,"人工构造另一条广告测试文本")
        self.assertEqual(self.receipt(702)[0:2],("warn","confirmed"))

    async def test_group_admin_private_receipt_link_and_refresh_permissions(self):
        self.enable_llm(ladder=True)
        await self.msg(801,"人工构造面板回执测试广告")
        admin=NS(id=1,is_bot=False)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_delete_messages=True,can_restrict_members=True)
        q=NS(data="mv22:-1001:home",from_user=admin,message=NS(chat=NS(id=-1001,type="supergroup")),
             answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertIn("成功 1",q.edit_message_text.await_args.args[0])
        buttons=[b for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        link=next(b.url for b in buttons if b.text=="私聊：阶梯处置回执")
        self.assertIn("mv22t_1001",link)
        private=NS(chat=NS(id=1,type="private"),reply_text=AsyncMock())
        self.ctx.args=["mv22t_1001"]
        await cmd_start_private(NS(message=private,effective_message=private,effective_user=admin),self.ctx)
        self.assertIn("用户 42 · 消息 #801",private.reply_text.await_args.args[0])
        q.message.chat=NS(id=1,type="private")
        q.data="mv22:-1001:tier_receipts"
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertIn("已确认",q.edit_message_text.await_args.args[0])
        self.bot.get_chat_member.return_value=NS(status="member")
        q.edit_message_text.reset_mock()
        await handle_panel(NS(callback_query=q),self.ctx)
        q.edit_message_text.assert_not_awaited()
        self.assertTrue(q.answer.await_args.kwargs.get("show_alert"))


class TierUpgrade028Tests(unittest.TestCase):
    def test_upgrade_preserves_legacy_strikes_and_recovery_never_replays(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE mv22_strikes(chat INTEGER NOT NULL,uid INTEGER NOT NULL,mid INTEGER NOT NULL,"
                       "occurred REAL NOT NULL,action TEXT NOT NULL,PRIMARY KEY(chat,uid,mid))")
            db.execute("INSERT INTO mv22_strikes VALUES(?,?,?,?,?)",(-1,1,1,time.time(),"warn"))
        store=ModerationV22(db)
        store.set(-1,"escalation",1)
        cfg=store.settings(-1)
        now=time.time()
        self.assertEqual(store.tier_stats(-1)["legacy"],1)
        self.assertEqual(store.tier(-1,1,1,"ai_text","ban",cfg,dry=False,now=now),"skip")
        self.assertEqual(store.tier(-1,1,2,"ai_text","ban",cfg,dry=False,now=now),"warn")
        store.note_tier_effect(-1,1,2,"warning","uncertain")
        self.assertEqual(store.tier(-1,2,3,"ai_text","ban",cfg,dry=False,now=now),"warn")
        store.note_tier_effect(-1,2,3,"warning","confirmed")
        self.assertEqual(store.tier(-1,3,4,"ai_text","ban",cfg,dry=False,now=now),"warn")
        # No Telegram request for reservation #4.
        store=ModerationV22(db)  # restart
        stats=store.tier_stats(-1)
        self.assertEqual({key:stats[key] for key in ("legacy","uncertain","confirmed","failed","pending")},
                         {"legacy":1,"uncertain":1,"confirmed":1,"failed":1,"pending":0})
        self.assertEqual(store.tier(-1,1,5,"ai_text","ban",cfg,dry=False,now=now),"warn")
        self.assertEqual(store.tier(-1,2,6,"ai_text","ban",cfg,dry=False,now=now),"mute_review")
        self.assertEqual(store.tier(-1,3,7,"ai_text","ban",cfg,dry=False,now=now),"warn")
        # Trial does not reserve a new strike and uses only successful live outcomes.
        self.assertEqual(store.tier(-1,2,8,"ai_text","ban",cfg,dry=True,now=now),"mute_review")
        self.assertFalse(db.execute("SELECT 1 FROM mv22_strikes WHERE mid=8").fetchone())
