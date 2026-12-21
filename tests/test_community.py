"""Community integration tests use fake Telegram messages; no real raffle or payment."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from telegram.error import NetworkError

from adkiller.addons import CommunityService, cmd_raffle, cmd_shop, cmd_shopadmin, handle_community_callback
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import handle_callback
from adkiller.storage import Storage


class TestCommunity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "test.db")
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.load_db()
        self.addCleanup(lambda: self.db.close())
        self.bot = NS(
            send_message=AsyncMock(return_value=NS(message_id=99)),
            edit_message_text=AsyncMock(),
            get_chat_member=AsyncMock(return_value=NS(status="member")),
        )
        self.ctx.bot = self.bot

    def load_db(self):
        self.db = Storage(self.path)
        cfg = AppConfig(telegram_bot_token="t", owner_ids={999})
        self.eng = GuardEngine(cfg, self.db, self.llm)
        self.store = self.db.addons
        self.service = CommunityService(self.eng)
        self.ctx = NS(application=NS(bot_data={"engine": self.eng, "community": self.service}), args=[])
        for chat_id in (-1001, -1002):
            self.eng.get_group_settings(chat_id, str(chat_id))

    def message(self, chat_id=-1001, uid=999):
        return NS(
            chat=NS(id=chat_id, type="supergroup"), message_id=10, message_thread_id=23,
            from_user=NS(id=uid, is_bot=False), reply_to_message=None,
            reply_text=AsyncMock(), reply_photo=AsyncMock(),
        )

    async def command(self, handler, msg, args):
        self.ctx.args = args.split()
        await handler(NS(effective_message=msg, edited_message=None), self.ctx)

    async def test_config_toggles_both_features_for_only_one_group(self):
        self.assertFalse(self.store.enabled(-1001, "raffle"))
        self.assertFalse(self.store.enabled(-1001, "shop"))
        for feature in ("raffle", "shop"):
            q = NS(data=f"cfg:community_{feature}:-1001", from_user=NS(id=999),
                   message=self.message(), answer=AsyncMock(), edit_message_text=AsyncMock())
            await handle_callback(NS(callback_query=q), self.ctx)
            self.assertTrue(self.store.enabled(-1001, feature))
            self.assertFalse(self.store.enabled(-1002, feature))
            q.edit_message_text.assert_awaited_once()

    async def test_shop_admin_validation_photos_and_group_isolation(self):
        self.store.set_enabled(-1001, "shop", True)
        self.store.set_enabled(-1002, "shop", True)
        msg = self.message(uid=42)
        await self.command(cmd_shopadmin, msg, "add 日历 | ¥19 | https://example.com/product")
        self.assertEqual(self.store.products(-1001), [])
        self.assertFalse(self.eng.consume_handled_command(-1001, msg.message_id))

        admin = self.message()
        admin.reply_to_message = NS(photo=[NS(file_id="saved-photo")])
        await self.command(cmd_shopadmin, admin, "add 日历 | ¥19 | http://example.com/product")
        await self.command(cmd_shopadmin, admin, "add 日历 | ¥19 | https://name@example.com/product")
        self.assertEqual(self.store.products(-1001), [])
        await self.command(cmd_shopadmin, admin, "add 日历 | ¥19 | https://example.com/product")
        item = self.store.products(-1001)[0]
        self.assertEqual(item["photo"], "saved-photo")
        self.assertEqual(self.store.products(-1002), [])

        await self.command(cmd_shop, msg, "")
        self.assertIn("日历", msg.reply_text.await_args.args[0])
        self.assertEqual(msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url,
                         "https://example.com/product")
        await self.command(cmd_shop, msg, str(item["id"]))
        msg.reply_photo.assert_awaited_once()
        self.assertEqual(msg.reply_photo.await_args.args[0], "saved-photo")

        other = self.message(-1002)
        await self.command(cmd_shop, other, str(item["id"]))
        self.assertIn("不存在", other.reply_text.await_args.args[0])
        await self.command(cmd_shopadmin, other, f"remove {item['id']}")
        self.assertIsNotNone(self.store.product(-1001, item["id"]))
        await self.command(cmd_shopadmin, admin, f"remove {item['id']}")
        self.assertIsNone(self.store.product(-1001, item["id"]))

    async def test_raffle_requires_admin_and_current_group_member(self):
        self.store.set_enabled(-1001, "raffle", True)
        await self.command(cmd_raffle, self.message(uid=42), "create 图书 | 30 | 1")
        self.bot.send_message.assert_not_awaited()
        await self.command(cmd_raffle, self.message(), "create 图书 | 30 | 1")
        row = self.store.active_raffle(-1001)
        self.assertEqual(row["message_id"], 99)
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 23)
        await self.command(cmd_raffle, self.message(), "create 第二场 | 30 | 1")
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.store.active_raffle(-1001)["id"], row["id"])

        query = NS(
            data=f"raffle:join:{row['id']}", message=NS(chat=NS(id=-1001, type="supergroup"), message_id=99),
            from_user=NS(id=42, full_name="Ada", is_bot=False), answer=AsyncMock(),
        )
        self.bot.get_chat_member.return_value = NS(status="left")
        await handle_community_callback(NS(callback_query=query), self.ctx)
        self.assertIn("仅本群成员", query.answer.await_args.args[0])
        self.bot.get_chat_member.return_value = NS(status="member")
        await handle_community_callback(NS(callback_query=query), self.ctx)
        self.assertIn("成功", query.answer.await_args.args[0])
        await handle_community_callback(NS(callback_query=query), self.ctx)
        self.assertIn("已经", query.answer.await_args.args[0])
        query.message.chat.id = -1002
        await handle_community_callback(NS(callback_query=query), self.ctx)
        self.assertIn("关闭", query.answer.await_args.args[0])

    async def test_restart_and_transient_publication_does_not_redraw(self):
        self.store.set_enabled(-1001, "raffle", True)
        deadline = int(time.time()) + 60
        rid = self.store.create_raffle(-1001, None, "<图书>", deadline, 1)
        self.store.attach_card(rid, 99)
        self.assertEqual(self.store.enter(rid, -1001, 99, 42, "<Ada>", deadline - 1), "joined")
        self.assertEqual(self.store.enter(rid, -1001, 99, 43, "Ben", deadline - 1), "joined")
        self.assertEqual(self.store.enter(rid, -1001, 99, 44, "Late", deadline), "closed")
        self.bot.edit_message_text.side_effect = NetworkError("test")
        await self.service.tick(self.bot, deadline)
        first = self.store.raffle(rid)
        self.assertEqual(first["status"], "drawn")
        self.assertEqual(first["entrant_count"], 2)
        self.assertEqual(len(json.loads(first["winners"])), 1)
        self.assertFalse(first["announced"])
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM community_raffle_entries").fetchone()[0], 0)

        self.db.close()
        self.load_db()
        self.ctx.bot = self.bot
        self.bot.edit_message_text.side_effect = None
        await self.service.tick(self.bot, deadline + 1)
        await self.service.tick(self.bot, deadline + 2)
        row = self.store.raffle(rid)
        self.assertTrue(row["announced"])
        self.assertEqual(row["winners"], first["winners"])
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertIn("&lt;图书&gt;", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 99)

    async def test_disabling_raffles_cancels_and_prevents_draw(self):
        self.store.set_enabled(-1001, "raffle", True)
        now = int(time.time())
        rid = self.store.create_raffle(-1001, None, "奖品", now + 60, 2)
        self.store.attach_card(rid, 99)
        self.store.enter(rid, -1001, 99, 42, "Ada", now)
        self.store.set_enabled(-1001, "raffle", False)
        self.assertEqual(self.store.enter(rid, -1001, 99, 43, "Ben", now), "closed")
        await self.service.tick(self.bot, now + 61)
        row = self.store.raffle(rid)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["winners"], "[]")
        self.assertIn("已取消", self.bot.edit_message_text.await_args.kwargs["text"])
