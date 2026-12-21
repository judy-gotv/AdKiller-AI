"""Raffle delivery persistence and admin callbacks; no Telegram traffic."""

import asyncio
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

from telegram.error import Forbidden, NetworkError, RetryAfter

from adkiller.addons import CommunityService
from adkiller.job_panel import JOB_CALLBACK_PATTERN, RaffleJobs, handle_job_callback
from adkiller.storage import Storage


CHAT = -1001
OTHER = -1002
WINNER = 100
ADMIN = 300


class TestRaffleJobs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.sqlite"
        self.now = int(time.time())
        self.active_pilots = {"jobs", "commerce"}
        patcher = patch("adkiller.job_panel._pilot", side_effect=lambda engine, cid, feature: feature in self.active_pilots)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._open()
        self.addCleanup(lambda: self.store.close())
        self.bot = NS(send_message=AsyncMock(), get_chat_member=AsyncMock(return_value=NS(status="creator")))
        self.shop = NS(job=Mock(), jobs=Mock(return_value=[]), retry=Mock(return_value=True))
        self.store.addons.shop = self.shop
        self.ctx = NS(bot=self.bot, application=NS(bot_data={
            "engine": self.engine, "community": NS(jobs=self.jobs),
        }))

    def _open(self):
        self.store = Storage(str(self.path))
        self.engine = NS(
            storage=self.store,
            is_group_allowed=lambda cid: cid in (CHAT, OTHER),
            check_admin_perm=AsyncMock(return_value=True),
        )
        self.store.conn.executescript("""
            INSERT OR IGNORE INTO group_settings (chat_id) VALUES (-1001);
            INSERT OR IGNORE INTO group_settings (chat_id) VALUES (-1002);
        """)
        self.jobs = RaffleJobs(self.engine)

    def _draw(self, dm=True, chat=CHAT, *, ended=True):
        self.store.addons.set_enabled(chat, "raffle", True)
        self.jobs.set_dm(chat, dm)
        rid = self.store.addons.create_raffle(chat, None, "贴纸", self.now, 1, title="测试活动")
        self.assertEqual(self.jobs.track_card(chat, rid), dm)
        self.store.addons.attach_card(rid, 99)
        self.assertEqual(self.store.addons.enter(rid, chat, 99, WINNER, "测试用户", self.now - 1), "joined")
        if ended:
            self.store.addons.finish_due(self.now)
        return rid

    async def _press(self, data, *, uid=ADMIN, origin=ADMIN, kind="private"):
        self.assertRegex(data, JOB_CALLBACK_PATTERN)
        q = NS(data=data, message=NS(chat=NS(id=origin, type=kind)), from_user=NS(id=uid),
               answer=AsyncMock(), edit_message_text=AsyncMock())
        await handle_job_callback(NS(callback_query=q), self.ctx)
        return q

    async def test_default_off_and_snapshot_independent_of_later_changes(self):
        self.assertFalse(self.jobs.dm_enabled(CHAT))
        first = self._draw(dm=False)
        self.jobs.set_dm(CHAT, True)
        self.assertFalse(self.jobs.track_card(CHAT, first))
        await self.jobs.tick(self.bot, self.now)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.jobs.jobs(CHAT), [])
        second = self._draw()
        self.jobs.set_dm(CHAT, False)
        self.assertTrue(self.jobs.track_card(CHAT, second))
        await self.jobs.tick(self.bot, self.now)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], WINNER)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "sent")

    async def test_confirmed_failure_retry_keeps_winners_and_is_idempotent(self):
        raffle_id = self._draw()
        self.bot.send_message.side_effect = Forbidden("blocked")
        await self.jobs.tick(self.bot, self.now)
        job = self.jobs.jobs(CHAT)[0]
        self.assertEqual(job["state"], "failed")
        original_winners = json.loads(self.store.addons.raffle(raffle_id)["winners"])
        self.store.close()
        self._open()
        await self.jobs.tick(self.bot, self.now + 1)
        self.bot.send_message.assert_awaited_once()
        self.assertFalse(self.jobs.retry(OTHER, job["id"], job["revision"], now=self.now))
        self.assertTrue(self.jobs.retry(CHAT, job["id"], job["revision"], now=self.now))
        self.assertFalse(self.jobs.retry(CHAT, job["id"], job["revision"], now=self.now))
        self.bot.send_message.side_effect = None
        await self.jobs.tick(self.bot, self.now + 1)
        await self.jobs.tick(self.bot, self.now + 2)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "sent")
        self.assertEqual(json.loads(self.store.addons.raffle(raffle_id)["winners"]), original_winners)

    async def test_network_failure_requires_explicit_uncertain_retry(self):
        self._draw()
        self.bot.send_message.side_effect = NetworkError("timeout")
        await self.jobs.tick(self.bot, self.now)
        job = self.jobs.jobs(CHAT)[0]
        self.assertEqual(job["state"], "unknown")
        await self.jobs.tick(self.bot, self.now + 1)
        self.bot.send_message.assert_awaited_once()
        self.assertFalse(self.jobs.retry(CHAT, job["id"], job["revision"], now=self.now))
        panel = await self._press(f"jobs:ra:{CHAT}:{job['id']}")
        keyboard = panel.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertIn("可能再收到同一份", panel.edit_message_text.await_args.args[0])
        confirm = keyboard.inline_keyboard[0][0].callback_data
        self.assertIn("jobs:ru:", confirm)
        await self._press(confirm)
        await self._press(confirm)
        self.bot.send_message.side_effect = None
        await self.jobs.tick(self.bot, self.now + 2)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "sent")
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_pilot_blocks_panel_and_dispatch_until_enabled(self):
        first = self._draw()
        self.active_pilots.clear()
        await self.jobs.tick(self.bot, self.now)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "queued")
        q = await self._press(f"jobs:home:{CHAT}")
        self.assertIn("尚未", q.answer.await_args.args[0])
        second = self.store.addons.create_raffle(CHAT, None, "新活动", self.now + 5, 1)
        self.assertFalse(self.jobs.track_card(CHAT, second))
        self.active_pilots.add("jobs")
        await self.jobs.tick(self.bot, self.now + 61)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.jobs.jobs(CHAT)[0]["raffle_id"], first)
        self.assertFalse(self.jobs.track_card(CHAT, second))

    async def test_worker_restart_uncertain_lease_and_no_duplicate_seed(self):
        self._draw()
        self.jobs._seed(self.now)
        job_id = self.jobs.jobs(CHAT)[0]["id"]
        self.assertTrue(self.jobs._claim(job_id, self.now))
        self.store.close()
        self._open()
        await self.jobs.tick(self.bot, self.now + 121)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "unknown")
        self.assertEqual(len(self.jobs.jobs(CHAT)), 1)
        self.bot.send_message.assert_not_awaited()

    async def test_cancelled_send_is_uncertain_and_no_expired_notice(self):
        self._draw()
        self.bot.send_message.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.jobs.tick(self.bot, self.now)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "unknown")
        self._draw()
        await self.jobs.tick(self.bot, self.now + 8 * 86400)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "expired")
        self.bot.send_message.assert_awaited_once()

    async def test_rate_limit_backoff_and_unavailable_group(self):
        self._draw()
        self.bot.send_message.side_effect = RetryAfter(30)
        await self.jobs.tick(self.bot, self.now)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "queued")
        await self.jobs.tick(self.bot, self.now + 5)
        self.bot.send_message.assert_awaited_once()
        self.engine.is_group_allowed = lambda cid: False
        await self.jobs.tick(self.bot, self.now + 31)
        self.assertEqual(self.jobs.jobs(CHAT)[0]["state"], "cancelled")
        self.bot.send_message.assert_awaited_once()

    async def test_group_only_links_to_private_panel_and_fresh_permissions_apply(self):
        rid = self._draw()
        self.jobs.public_result(rid, "failed")
        q = await self._press(f"jobs:home:{CHAT}", origin=CHAT, kind="supergroup")
        q.edit_message_text.assert_not_called()
        self.assertEqual(self.bot.send_message.await_args.args[0], ADMIN)
        status = self.bot.send_message.await_args.args[1]
        self.assertIn("已开奖", status)
        self.assertIn("群卡片更新失败", status)
        self.bot.get_chat_member.assert_awaited_with(CHAT, ADMIN)
        self.engine.check_admin_perm.assert_not_awaited()
        self.bot.send_message.reset_mock()
        await self._press(f"jobs:home:{CHAT}", origin=OTHER, kind="supergroup")
        self.bot.send_message.assert_not_awaited()
        self.bot.get_chat_member.return_value = NS(status="administrator", can_restrict_members=False)
        q = await self._press(f"jobs:dmoff:{CHAT}")
        q.edit_message_text.assert_not_awaited()
        self.assertTrue(self.jobs.dm_enabled(CHAT))

    async def test_community_worker_publishes_and_delivers_independently(self):
        from adkiller.shop_store import ShopStore

        self.store.addons.shop = ShopStore(self.store.conn)
        service = CommunityService(self.engine)
        self.store.addons.set_enabled(CHAT, "raffle", True)
        service.jobs.set_dm(CHAT, True)
        closes = self.now + 60
        rid = self.store.addons.create_raffle(CHAT, None, "奖品", closes, 1)
        self.bot.send_message.return_value = NS(message_id=99)
        self.bot.edit_message_text = AsyncMock()
        self.assertTrue(await service.publish_card(self.bot, rid))
        self.assertIn("私聊通知", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.store.addons.enter(rid, CHAT, 99, WINNER, "测试用户", self.now), "joined")

        # Stop pilot after publishing, keep legacy public result; no DM while paused.
        self.active_pilots.remove("jobs")
        await service.tick(self.bot, closes)
        self.bot.edit_message_text.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(service.jobs.draws(CHAT)[0]["public_state"], "sent")
        self.assertEqual(service.jobs.jobs(CHAT)[0]["state"], "queued")
        self.active_pilots.add("jobs")
        await service.tick(self.bot, closes + 61)
        self.assertEqual(self.bot.send_message.await_args.args[0], WINNER)
        self.assertEqual(service.jobs.jobs(CHAT)[0]["state"], "sent")
        self.bot.edit_message_text.assert_awaited_once()

    async def test_shop_retry_on_real_order_reuses_assigned_code(self):
        from adkiller.shop_store import ShopStore

        shop = self.store.addons.shop = ShopStore(self.store.conn)
        service = CommunityService(self.engine)
        self.ctx.application.bot_data["community"] = service
        self.store.addons.set_enabled(CHAT, "shop", True)
        pid = self.store.addons.add_product(CHAT, "标牌", "免费", "")
        sku = shop.create_sku(CHAT, pid, "蓝色", "code", 0)
        shop.import_codes(CHAT, sku, ("TEST-CODE-ONE", "TEST-CODE-TWO"), self.now)
        oid = shop.claim(CHAT, WINNER, sku, None, self.now, "fixture-order")
        before = shop.stock(shop.sku(CHAT, sku), self.now)
        self.bot.send_message.side_effect = NetworkError("result unknown")
        await service.tick(self.bot, self.now)
        original = self.bot.send_message.await_args.args[1]
        self.assertIn("TEST-CODE-ONE", original)
        job = shop.jobs(CHAT)[0]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(shop.order(CHAT, oid)["state"], "retry")
        q = await self._press(f"jobs:sh:{CHAT}:{job['id']}")
        confirm = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        details = q.edit_message_text.await_args.args[0]
        self.assertIn("结果不明", details)
        self.assertNotIn("TEST-CODE-ONE", details)
        self.active_pilots.remove("commerce")
        q = await self._press(confirm)
        self.assertIn("不能重试", q.answer.await_args.args[0])
        self.active_pilots.add("commerce")
        await self._press(confirm)
        await self._press(confirm)
        self.assertEqual(shop.job(CHAT, job["id"])["status"], "queued")

        self.bot.send_message.side_effect = None
        await service.tick(self.bot, self.now + 1)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.bot.send_message.await_args.args[1], original)
        self.assertEqual(shop.job(CHAT, job["id"])["status"], "sent")
        self.assertEqual(shop.order(CHAT, oid)["state"], "sent")
        self.assertEqual(shop.stock(shop.sku(CHAT, sku), self.now), before)
        self.assertEqual(len(shop.orders(CHAT)), 1)

    async def test_shop_retry_only_calls_scoped_job_and_never_reads_code(self):
        self.shop.job.return_value = {"id": 25, "kind": "code", "status": "failed", "attempts": 7}
        q = await self._press(f"jobs:sh:{CHAT}:25")
        confirm = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.shop.job.assert_called_once_with(CHAT, 25)
        self.shop.retry.assert_not_called()
        q = await self._press(confirm)
        self.shop.retry.assert_called_once_with(CHAT, 25, ANY, actor=ADMIN, expected_attempts=7)
        self.assertIn("已加入重试队列", q.edit_message_text.await_args.args[0])
        for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard:
            for button in row:
                self.assertIsNotNone(re.match(JOB_CALLBACK_PATTERN, button.callback_data))
