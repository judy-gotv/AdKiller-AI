"""Flood-limit recovery is bounded, source-bound, and never a blanket Telegram retry."""
import asyncio
import itertools
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from unittest.mock import patch

from telegram import Chat, Message, Update, User
from telegram.error import BadRequest, RetryAfter, TimedOut

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import SpamVerdict, UniversalAIClient
from adkiller.moderation_rate import (
    ModerationRateLimiter, RateActionSkipped, RateActionUncertain,
    MAX_PENDING_GROUP, is_definite_rejection,
)
from adkiller.panel import build_panel_view, handle_callback
from adkiller.sample_enforcement import SampleActions, cmd_checkspam
from adkiller.storage import Storage


class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.rate = ModerationRateLimiter(self.db)

    async def test_retry_once_and_second_limit_no_replay(self):
        op = AsyncMock(side_effect=[RetryAfter(0), True])
        proof = AsyncMock(return_value=True)
        self.assertTrue(await self.rate.call(-1001, op, revalidate=proof))
        self.assertEqual(op.await_count, 2)
        self.assertEqual(proof.await_count, 1)
        self.assertEqual(self.rate.stats(-1001)["limited"], 1)
        self.assertEqual(self.rate.stats(-1001)["retried"], 1)
        self.assertEqual(self.rate.stats(-1001)["recovered"], 1)
        op = AsyncMock(side_effect=RetryAfter(0))
        with self.assertRaises(RateActionSkipped):
            await self.rate.call(-1001, op, revalidate=proof)
        self.assertEqual(op.await_count, 2)
        self.assertEqual(self.rate.stats(-1001)["retry_failed"], 1)
        self.assertFalse(self.rate.pending)

    async def test_timeout_is_not_a_rejection_never_retried(self):
        op = AsyncMock(side_effect=TimedOut())
        proof = AsyncMock(return_value=True)
        with self.assertRaises(TimedOut):
            await self.rate.call(-1001, op, revalidate=proof)
        op.assert_awaited_once()
        proof.assert_not_awaited()
        self.assertEqual(self.rate.stats(-1001)["unknown"], 1)
        self.assertEqual(self.rate.stats(-1001)["retried"], 0)
        self.assertEqual(self.rate.remaining(), 0)

    async def test_timeout_on_retry_not_replayed_or_mislabeled(self):
        op = AsyncMock(side_effect=[RetryAfter(0), TimedOut()])
        with self.assertRaises(RateActionUncertain) as result:
            await self.rate.call(-1001, op, revalidate=AsyncMock(return_value=True))
        self.assertFalse(is_definite_rejection(result.exception))
        self.assertEqual(op.await_count, 2)
        self.assertEqual(self.rate.stats(-1001)["unknown"], 1)
        self.assertEqual(self.rate.stats(-1001)["recovered"], 0)

    async def test_long_cooldown_does_not_send_or_queue_other_groups(self):
        op = AsyncMock(side_effect=RetryAfter(60))
        with self.assertRaises(RateActionSkipped):
            await self.rate.call(-1001, op, revalidate=AsyncMock(return_value=True))
        op.assert_awaited_once()
        self.assertGreaterEqual(self.rate.remaining(), 59)
        another = AsyncMock(return_value=True)
        with self.assertRaises(RateActionSkipped):
            await self.rate.call(-1002, another, revalidate=AsyncMock(return_value=True))
        another.assert_not_awaited()
        self.assertFalse(self.rate.pending)
        self.assertEqual(self.rate.stats(-1002)["suppressed"], 1)

    async def test_shared_cooldown_first_send_not_counted_as_retry(self):
        # A separate operation received RetryAfter; the next one waits rather
        # than issuing a request during the already-known cooldown.
        with self.assertRaises(RateActionSkipped):
            await self.rate.call(-1001, AsyncMock(side_effect=RetryAfter(0)))
        op = AsyncMock(return_value=True)
        self.assertTrue(await self.rate.call(-1002, op, revalidate=AsyncMock(return_value=True)))
        op.assert_awaited_once()
        stats = self.rate.stats(-1002)
        self.assertEqual((stats["retried"], stats["deferred_sent"], stats["deferred_succeeded"]), (0, 1, 1))

    async def test_bounded_queue_and_cancel_never_replayed_on_restart(self):
        self.rate.cooldown_until = time.monotonic() + 1
        op = AsyncMock(return_value=True)
        proof = AsyncMock(return_value=True)
        await self.rate.drain.acquire()
        tasks = [asyncio.create_task(self.rate.call(-1001, op, revalidate=proof))
                 for _ in range(MAX_PENDING_GROUP)]
        try:
            await asyncio.sleep(0)
            self.assertEqual(self.rate.waiting(-1001), MAX_PENDING_GROUP)
            with self.assertRaises(RateActionSkipped):
                await self.rate.call(-1001, op, revalidate=proof)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.rate.drain.release()
        op.assert_not_awaited()
        self.assertFalse(self.rate.pending)
        self.rate.toggle(-1001)
        restarted = ModerationRateLimiter(self.db)
        self.assertFalse(restarted.pending)
        self.assertEqual(restarted.remaining(), 0)
        self.assertEqual(restarted.stats(-1001)["queued"], MAX_PENDING_GROUP)
        self.assertEqual(restarted.preference(-1001), (False, 1))

    async def test_duplicate_operation_while_waiting_never_sent_twice(self):
        op = AsyncMock(side_effect=[RetryAfter(0), True])
        release = asyncio.Event()
        entered = asyncio.Event()
        async def proof():
            entered.set()
            await release.wait()
            return True
        first = asyncio.create_task(self.rate.call(-1001, op, revalidate=proof, operation_key=("delete", 99)))
        try:
            await entered.wait()
            with self.assertRaises(RateActionSkipped):
                await self.rate.call(-1001, op, revalidate=proof, operation_key=("delete", 99))
        finally:
            release.set()
        self.assertTrue(await first)
        self.assertEqual(op.await_count,2)
        self.assertFalse(self.rate.active)
        self.assertFalse(self.rate.pending)

    async def test_permission_check_deadline_never_dispatches(self):
        async def slow_proof():
            await asyncio.sleep(1)
            return True
        op = AsyncMock(side_effect=[RetryAfter(0), True])
        with patch("adkiller.moderation_rate.MAX_WAIT", 0.12):
            with self.assertRaises(RateActionSkipped):
                await self.rate.call(-1001, op, revalidate=slow_proof)
        op.assert_awaited_once()
        self.assertFalse(self.rate.pending)
        self.assertEqual(self.rate.stats(-1001)["retried"], 0)


class HandlerRateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Storage(str(Path(tmp.name) / "rate.db"))
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("test-key", "https://example.invalid/v1", "mock")
        self.addAsyncCleanup(self.llm.close)
        self.llm.classify = AsyncMock(return_value=SpamVerdict(True, 99, "测试"))
        self.engine = GuardEngine(AppConfig(telegram_bot_token="test", owner_ids={99}, cas_api_key=""), self.db, self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.group = Chat(-10012345, "supergroup", title="Rate tests")
        self.uid = 51
        self.member = User(self.uid, "Test sender", False)
        self.admin = User(99, "Test admin", False)
        self.now = datetime.fromtimestamp(time.time() - 1, timezone.utc)
        self.gs = self.engine.get_group_settings(self.group.id, self.group.title)
        self.gs.cas_enabled = False
        self.gs.announce_in_group = False
        self.gs.anti_flood = False
        self.db.save_group(self.gs)
        self.db.moderation.set_enabled(self.group.id, "dm_log", False)
        self.samples = SampleActions(self.engine)
        self.samples.set_enabled(self.group.id, True)
        self.engine.get_profile = AsyncMock(return_value={"full_name":"Sender", "has_photo":True})
        self.bot_admin, self.source_admin, self.requester_admin = True, False, True

        async def member(cid, uid):
            admin = (self.bot_admin if uid == 1 else self.requester_admin if uid == 99 else self.source_admin)
            return (NS(status="administrator", can_delete_messages=True, can_restrict_members=True)
                    if admin else NS(status="member"))

        self.bot = NS(
            id=1, username="bot", get_chat_member=AsyncMock(side_effect=member),
            get_chat=AsyncMock(return_value=self.group), get_chat_administrators=AsyncMock(return_value=[]),
            delete_message=AsyncMock(return_value=True), ban_chat_member=AsyncMock(return_value=True),
            restrict_chat_member=AsyncMock(return_value=True),
            send_message=AsyncMock(return_value=NS(message_id=700)),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine":self.engine, "sample_actions":self.samples}))

        # Standalone #26 branch shares API contracts with separately developed
        # #22/#24/#25. In the integrated build these methods are real; no patch
        # is installed. The branch-local shim is used only for focused testing.
        self._shim = not hasattr(self.engine, "capture_review_token")
        self._source_current = True
        self._updates = itertools.count(1)
        if self._shim:
            self.engine.capture_review_token = lambda msg: (msg.chat.id, msg.message_id)
            self.engine.review_token_current = lambda token: self._source_current
        if not hasattr(self.engine, "audit_cache_revision"):
            self.engine.audit_cache_revision = lambda cid: (0, 0)

    def message(self, mid=85, *, edit=False):
        return Message(mid, self.now, self.group, from_user=self.member,
                       text="测试正常消息" if edit else "测试广告消息",
                       edit_date=datetime.now(timezone.utc) if edit else None)

    async def moderate(self, msg=None):
        msg = msg or self.message()
        await self.engine.handle_message(Update(next(self._updates), message=msg), self.ctx)

    async def checkspam(self, mid=85, *, observe=True):
        target = self.message(mid)
        if observe:
            # Group pipeline observes source message prior to admin command.
            self.samples.observe(target)
            self.llm.classify.return_value = SpamVerdict(False, 0, "clean")
            await self.moderate(target)
            self.llm.classify.return_value = SpamVerdict(True, 99, "spam")
        command = NS(chat=self.group, message_id=900, sender_chat=None, reply_to_message=target, reply_text=AsyncMock())
        await cmd_checkspam(NS(message=command, effective_user=self.admin), self.ctx)
        return self.db.conn.execute("SELECT * FROM sample_review_history ORDER BY id DESC LIMIT 1").fetchone()

    async def test_normal_guard_retry_recovers_exact_source_once(self):
        self.bot.delete_message.side_effect = [RetryAfter(0), True]
        await self.moderate()
        self.assertEqual(self.bot.delete_message.await_count,2)
        self.assertEqual(self.bot.delete_message.await_args_list[0], self.bot.delete_message.await_args_list[1])
        self.bot.ban_chat_member.assert_awaited_once()
        stats = self.engine.moderation_rate.stats(self.group.id)
        self.assertEqual((stats["retried"], stats["recovered"]), (1, 1))

    async def test_edit_while_waiting_blocks_old_source_and_ban(self):
        async def edit_then_reject(cid, mid):
            self._source_current = False
            if not self._shim:
                self.llm.classify.return_value = SpamVerdict(False, 0, "edited")
                edit = self.message(mid, edit=True)
                await asyncio.create_task(self.engine.handle_message(Update(next(self._updates), edited_message=edit), self.ctx))
            raise RetryAfter(0)
        self.bot.delete_message.side_effect = edit_then_reject
        await self.moderate()
        self.bot.delete_message.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_target_promoted_while_waiting_blocks_retry_and_ban(self):
        async def promote_then_reject(cid, mid):
            self.source_admin = True
            raise RetryAfter(0)
        self.bot.delete_message.side_effect = promote_then_reject
        await self.moderate()
        self.bot.delete_message.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.engine.moderation_rate.stats(self.group.id)["retried"],0)

    async def test_pause_while_waiting_blocks_retry_and_ban(self):
        async def pause_then_reject(cid, mid):
            current = self.engine.get_group_settings(cid)
            current.enabled = False
            self.db.save_group(current)
            raise RetryAfter(0)
        self.bot.delete_message.side_effect = pause_then_reject
        await self.moderate()
        self.bot.delete_message.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_rejected_ban_after_successful_sample_deletion_never_replayed(self):
        self.bot.ban_chat_member.side_effect = RetryAfter(0)
        row = await self.checkspam()
        self.bot.ban_chat_member.assert_awaited_once()
        self.assertEqual(row["deleted"], "confirmed")
        self.assertEqual(row["banned"], "failed")
        self.assertIn("封禁未执行",row["result"])
        self.assertEqual(self.db.get_today_metrics(self.group.id)["bans"],0)
        self.assertEqual(self.engine.moderation_rate.stats(self.group.id)["recovered"],0)

    async def test_sample_retry_revalidates_requester_and_receipts(self):
        async def revoke_then_reject(cid, mid):
            self.requester_admin = False
            raise RetryAfter(0)
        self.bot.delete_message.side_effect = revoke_then_reject
        row = await self.checkspam()
        self.bot.delete_message.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(row["deleted"],"failed")
        self.assertEqual(row["banned"],"not_attempted")
        self.assertIn("限流", row["result"])

    async def test_sample_retry_timeout_is_uncertain_never_adds_ban(self):
        self.bot.delete_message.side_effect = [RetryAfter(0), TimedOut()]
        row = await self.checkspam()
        self.assertEqual(self.bot.delete_message.await_count,2)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(row["deleted"],"uncertain")
        self.assertEqual(row["banned"],"not_attempted")
        self.assertIn("删除结果未确认",row["result"])

    async def test_sample_retry_failed_definite_rejection_no_ban(self):
        self.bot.delete_message.side_effect = [RetryAfter(0), BadRequest("message not found")]
        row = await self.checkspam()
        self.assertEqual(self.bot.delete_message.await_count,2)
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(row["deleted"],"failed")
        self.assertIn("未安全删除",row["result"])

    async def test_panel_toggle_real_admin_and_read_only_stats(self):
        text, keyboard = build_panel_view(self.engine, self.gs,page="ops")
        self.assertTrue(any("Telegram 限流处理" in b.text for row in keyboard.inline_keyboard for b in row))
        q = NS(data=f"cfg:rate_toggle:{self.group.id}", from_user=self.admin,
               message=NS(chat=self.group, message_id=100), answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=q), self.ctx)
        self.assertFalse(self.engine.moderation_rate.preference(self.group.id)[0])
        self.assertIn("重试：关闭", q.edit_message_text.await_args.args[0])
        self.requester_admin = False
        await handle_callback(NS(callback_query=q), self.ctx)
        self.assertFalse(self.engine.moderation_rate.preference(self.group.id)[0])

    async def test_trial_does_not_defer_or_call_mutations(self):
        self.gs.dry_run = True
        self.db.save_group(self.gs)
        await self.moderate()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertFalse(any(self.engine.moderation_rate.stats(self.group.id).values()))
