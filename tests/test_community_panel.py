"""Integration coverage for admin draft controls through the Telegram handlers."""

from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from adkiller.addons import CommunityService
from adkiller.community_panel import CommunityPanel, handle_community_panel, parse_draw_time
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import handle_callback, handle_group_admin_input
from adkiller.storage import Storage


class TestCommunityPanel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "panel.sqlite")
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.engine = GuardEngine(AppConfig(telegram_bot_token="t", owner_ids={999}), self.db, self.llm)
        self.engine.get_group_settings(-1001, "测试群")
        self.service = CommunityService(self.engine)
        self.panel = CommunityPanel(self.engine, self.service)
        self.bot = NS(
            send_message=AsyncMock(return_value=NS(message_id=500)),
            edit_message_text=AsyncMock(),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={
            "engine": self.engine, "community": self.service, "community_panel": self.panel,
        }))
        self.ids = count(100)
        self.chat = NS(id=-1001, type="supergroup")
        self.msg = NS(
            message_id=11, message_thread_id=14, chat=self.chat,
            reply_text=AsyncMock(side_effect=lambda *a, **k: NS(message_id=next(self.ids))),
        )

    async def open(self, feature):
        self.db.addons.set_enabled(-1001, feature, True)
        query = NS(data=f"cfg:{feature}_panel:-1001", message=self.msg, from_user=NS(id=999),
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=query), self.ctx)
        return next(d for d in self.panel.drafts.values() if d.feature == feature)

    async def click(self, draft, action, uid=999):
        panel = NS(chat=self.chat, message_id=draft.panel_id, reply_text=self.msg.reply_text)
        q = NS(data=f"cp:{draft.token}:{action}", message=panel, from_user=NS(id=uid),
               answer=AsyncMock(), edit_message_text=AsyncMock())
        await handle_community_panel(NS(callback_query=q), self.ctx)
        return q

    async def reply(self, draft, value, *, uid=999, photo=None):
        user = NS(id=uid)
        msg = NS(message_id=next(self.ids), chat=self.chat, text=value, photo=photo,
                 reply_to_message=NS(message_id=draft.pending[0]), reply_text=AsyncMock(), sender_chat=None)
        await handle_group_admin_input(NS(message=msg, effective_user=user), self.ctx)
        return msg

    async def fill(self, draft, key, value, **kwargs):
        await self.click(draft, key)
        return await self.reply(draft, value, **kwargs)

    async def test_raffle_validates_quantity_and_requires_owner_preview(self):
        draft = await self.open("raffle")
        await self.click(draft, "new")
        denied = await self.click(draft, "title", uid=123)
        self.assertIn("另一位管理员", denied.answer.await_args.args[0])
        await self.click(draft, "title")
        other = await self.reply(draft, "别人填的", uid=123)
        other.reply_text.assert_not_awaited()
        self.assertNotIn("title", draft.data)
        first = await self.reply(draft, "圣诞抽奖")
        first.reply_text.assert_awaited_once()
        self.assertIn("活动名称已填入草稿", first.reply_text.await_args.args[0])
        self.assertIn("已填 1/5 项", first.reply_text.await_args.args[0])
        for n, (key, val, label) in enumerate((
            ("prize", "图书", "奖品名称"),
            ("quantity", "2", "奖品总份数"),
            ("winners", "3", "中奖人数"),
        ), 2):
            partial = await self.fill(draft, key, val)
            partial.reply_text.assert_awaited_once()
            self.assertIn(f"{label}已填入草稿", partial.reply_text.await_args.args[0])
            self.assertIn(f"已填 {n}/5 项", partial.reply_text.await_args.args[0])
        await self.click(draft, "when")
        bad_time = await self.reply(draft, "不是时间")
        self.assertIn("输入格式不对", bad_time.reply_text.await_args.args[0])
        self.assertNotIn("when", draft.data)
        conflicting = await self.reply(draft, "30")
        conflicting.reply_text.assert_awaited_once()
        self.assertIn("开奖时间已填入草稿", conflicting.reply_text.await_args.args[0])
        self.assertIn("发布后 30 分钟", conflicting.reply_text.await_args.args[0])
        self.assertIn("中奖人数不能超过", conflicting.reply_text.await_args.args[0])
        bad = await self.click(draft, "preview")
        self.assertIn("不能超过", bad.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()
        ready = await self.fill(draft, "quantity", "6")
        ready.reply_text.assert_awaited_once()
        confirmation = ready.reply_text.await_args.args[0]
        self.assertIn("奖品总份数已填入草稿", confirmation)
        self.assertIn("尚未发布", confirmation)
        self.assertIn("「预览」→「确认发布」", confirmation)
        self.assertIn(confirmation, self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertIsNone(self.db.addons.active_raffle(-1001))
        await self.click(draft, "publish")  # cannot skip preview even with all fields filled
        self.bot.send_message.assert_not_awaited()
        await self.click(draft, "preview")
        preview = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("圣诞抽奖", preview)
        self.assertIn("固定 1 份", preview)
        self.assertIn("发布后 30 分钟", preview)
        self.bot.send_message.assert_not_awaited()
        q = await self.click(draft, "publish")
        self.assertIn("已发布", q.edit_message_text.await_args.args[0])
        await self.click(draft, "publish")
        self.bot.send_message.assert_awaited_once()
        args = self.bot.send_message.await_args
        self.assertIn("图书（共 6 份）", args.args[1])
        self.assertIn("中奖名额：3，每人 1 份", args.args[1])
        self.assertEqual(args.kwargs["message_thread_id"], 14)
        row = self.db.addons.active_raffle(-1001)
        self.assertEqual((row["title"], row["prize_quantity"], row["winner_count"]), ("圣诞抽奖", 6, 3))
        self.assertLessEqual(abs(row["closes_at"] - int(time.time()) - 1800), 5)

    async def test_shop_panel_photo_publish_and_confirmed_removal(self):
        draft = await self.open("shop")
        await self.click(draft, "new")
        name = await self.fill(draft, "name", "日历")
        self.assertIn("商品名称已填入草稿", name.reply_text.await_args.args[0])
        price = await self.fill(draft, "price", "¥19")
        self.assertIn("价格已填入草稿", price.reply_text.await_args.args[0])
        await self.click(draft, "url")
        bad = await self.reply(draft, "http://example.com")
        bad.reply_text.assert_awaited_once()
        self.assertNotIn("url", draft.data)
        link = await self.reply(draft, "https://example.com/shop")
        self.assertIn("商品尚未上架", link.reply_text.await_args.args[0])
        self.assertNotIn("https://", link.reply_text.await_args.args[0])
        photo = await self.fill(draft, "photo", None, photo=[NS(file_id="shop-photo")])
        self.assertIn("商品图片已填入草稿", photo.reply_text.await_args.args[0])
        await self.click(draft, "preview")
        self.assertEqual(self.db.addons.products(-1001), [])
        await self.click(draft, "publish")
        product = self.db.addons.products(-1001)[0]
        self.assertEqual(product["photo"], "shop-photo")
        await self.click(draft, f"r{product['id']}")
        self.assertIsNotNone(self.db.addons.product(-1001, product["id"]))
        await self.click(draft, "drop")
        self.assertIsNone(self.db.addons.product(-1001, product["id"]))

    async def test_raffle_panel_cancel_confirmation_and_show_result(self):
        draft = await self.open("raffle")
        rid = self.db.addons.create_raffle(-1001, None, "图书", int(time.time()) + 600, 1)
        self.db.addons.attach_card(rid, 501)
        await self.click(draft, f"a{rid}")
        self.assertEqual(self.db.addons.raffle(rid)["status"], "open")
        await self.click(draft, "abortyes")
        self.assertEqual(self.db.addons.raffle(rid)["status"], "cancelled")
        await self.click(draft, f"v{rid}")
        self.assertIn("已取消", self.bot.edit_message_text.await_args.kwargs["text"])

    def test_deadline_requires_explicit_timezone_and_rejects_expired_dates(self):
        now = int(datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(parse_draw_time("30", now).at(now), now + 1800)
        t = parse_draw_time("2026-12-21 22:30 +08:00", now)
        self.assertEqual((t.at(now), t.offset), (now + 1800, 480))
        for invalid in (
            "2026-12-21 22:30", "2026-12-21 21:30 +08:00", "2026-01-01 22:30 +08:00",
            "2026-12-21 22:30 +23:00", "2026-02-31 22:30 +08:00", "10081", "0",
        ):
            self.assertIsNone(parse_draw_time(invalid, now))

    def test_migrates_old_raffles_without_overwriting_result(self):
        rid = self.db.addons.create_raffle(-1001, None, "旧奖品", 1800, 2)
        self.db.addons.attach_card(rid, 99)
        self.db.addons.set_enabled(-1001, "raffle", True)
        self.db.addons.enter(rid, -1001, 99, 1, "旧成员", 1700)
        self.db.addons.finish_due(1800)
        for col in ("title", "prize_quantity", "timezone_minutes"):
            self.db.conn.execute(f"ALTER TABLE community_raffles DROP COLUMN {col}")
        self.db.conn.commit()
        with Storage(self.path) as persisted:
            row = persisted.addons.raffle(rid)
            self.assertEqual(row["title"], "")
            self.assertEqual(row["winner_count"], 2)
            self.assertEqual(row["status"], "drawn")
            self.assertIn("旧成员", row["winners"])
