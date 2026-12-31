"""Ban appeal and audit-routing tests with no real Telegram actions."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock

from telegram.error import TelegramError

from adkiller.appeals import handle_appeal_callback, record_ban, show_appeals
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import build_panel_view, handle_callback, handle_private_owner_input
from adkiller.storage import Storage


class TestAppeals(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Storage(str(Path(temp.name) / "moderation.db"))
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.engine = GuardEngine(AppConfig(telegram_bot_token="t", owner_ids={999}), self.db, self.llm)
        self.gs = self.engine.get_group_settings(-1001, "测试群")
        self.store = self.db.moderation
        self.admin = NS(status="administrator", can_restrict_members=True,
                        user=NS(id=52, username="ReviewAdmin", is_bot=False))
        self.bot = NS(
            username="FixtureBot",
            get_chat_administrators=AsyncMock(return_value=[self.admin]),
            get_chat_member=AsyncMock(return_value=self.admin),
            send_message=AsyncMock(return_value=NS(message_id=55)),
            unban_chat_member=AsyncMock(return_value=True),
            edit_message_text=AsyncMock(),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine": self.engine}))
        self.now = lambda: int(time.time())

    def cb(self, data, uid=52, dm=True):
        return NS(
            data=data, from_user=NS(id=uid), answer=AsyncMock(), edit_message_text=AsyncMock(),
            message=NS(chat=NS(id=uid if dm else -1001, type="private" if dm else "supergroup"),
                       message_id=44, reply_text=AsyncMock()),
        )

    async def press(self, q):
        await handle_appeal_callback(NS(callback_query=q), self.ctx)

    async def test_apply_is_owner_only_deduplicated_and_approved_without_whitelist(self):
        self.store.set_enabled(-1001, "appeal", True)
        self.store.set_enabled(-1001, "dm_log", False)
        token = await record_ban(self.engine, self.bot, self.gs, 42, "成员", "测试封禁")
        self.bot.send_message.assert_awaited_once()
        wrong = self.cb(f"appeal:apply:{token}", 43)
        await self.press(wrong)
        self.assertIn("只能提交自己", wrong.answer.await_args.args[0])
        apply = self.cb(f"appeal:apply:{token}", 42)
        await self.press(apply)
        await self.press(apply)
        self.assertEqual(self.bot.send_message.await_count, 2)
        dm = self.bot.send_message.await_args
        self.assertEqual(dm.args[0], 52)
        buttons = dm.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.text for b in buttons], ["确认解封", "维持封禁"])
        self.bot.unban_chat_member.assert_not_awaited()

        self.bot.get_chat_member.return_value = NS(status="member", user=NS(id=52, is_bot=False))
        approve = self.cb(buttons[0].callback_data)
        await self.press(approve)
        self.bot.unban_chat_member.assert_not_awaited()
        self.bot.get_chat_member.return_value = self.admin
        await self.press(approve)
        await self.press(approve)
        self.bot.unban_chat_member.assert_awaited_once_with(-1001, 42, only_if_banned=True)
        self.assertEqual(self.store.case(token, self.now())["state"], "allowed")
        self.assertFalse(self.db.is_trusted(-1001, 42))

    async def test_failed_dispatch_can_retry_denial_does_not_unban_and_reban_supersedes(self):
        self.store.set_enabled(-1001, "appeal", True)
        first = await record_ban(self.engine, self.bot, self.gs, 42, "成员", "初次")
        token = await record_ban(self.engine, self.bot, self.gs, 42, "成员", "再次")
        self.assertEqual(self.store.case(first, self.now())["state"], "closed")
        self.bot.send_message.side_effect = TelegramError("admin has not started")
        q = self.cb(f"appeal:apply:{token}", 42)
        await self.press(q)
        self.assertEqual(self.store.case(token, self.now())["notified"], 0)
        self.bot.send_message.side_effect = None
        await self.press(q)
        self.assertEqual(self.store.case(token, self.now())["notified"], 1)
        deny = self.cb(f"appeal:deny:{token}")
        await self.press(deny)
        self.assertEqual(self.store.case(token, self.now())["state"], "denied")
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_show_appeals_does_not_disclose_another_users_case(self):
        self.store.set_enabled(-1001, "appeal", True)
        token = await record_ban(self.engine, self.bot, self.gs, 42, "成员", "私有")
        msg = self.cb("", uid=123).message
        await show_appeals(NS(effective_message=msg, effective_user=NS(id=123)), self.ctx, token)
        self.assertNotIn("测试群", msg.reply_text.await_args.args[0])

    async def test_log_menu_assigns_live_admin_by_username_and_id_and_toggles(self):
        text, _ = build_panel_view(self.engine, self.gs)
        self.assertIn("全自动封禁并踢出", text)
        _, buttons = build_panel_view(self.engine,self.gs,page="audit")
        self.assertTrue(any(b.text == "📬 私聊日志设置 ▸" for row in buttons.inline_keyboard for b in row))
        assign = self.cb("cfg:log_assign:-1001", uid=999, dm=False)
        await handle_callback(NS(callback_query=assign), self.ctx)
        self.assertIn("私聊", assign.answer.await_args.args[0])

        async def text_input(value):
            msg = NS(chat=NS(id=999, type="private"), text=value, reply_text=AsyncMock())
            await handle_private_owner_input(NS(message=msg, effective_user=NS(id=999)), self.ctx)

        await text_input("@reviewadmin")
        self.assertEqual(self.engine.get_group_settings(-1001).log_chat_id, 52)
        self.assertEqual(await self.engine.resolve_log_chat(self.bot, self.engine.get_group_settings(-1001)), 52)
        await handle_callback(NS(callback_query=assign), self.ctx)
        await text_input("52")
        self.assertEqual(self.engine.get_group_settings(-1001).log_chat_id, 52)
        toggle = self.cb("cfg:log_toggle:-1001", uid=999, dm=False)
        await handle_callback(NS(callback_query=toggle), self.ctx)
        self.assertIsNone(await self.engine.resolve_log_chat(self.bot, self.engine.get_group_settings(-1001)))
        self.assertEqual(self.engine.get_group_settings(-1001).log_chat_id, 52)
        await handle_callback(NS(callback_query=toggle), self.ctx)
        self.bot.get_chat_member.return_value = NS(status="member", user=self.admin.user)
        self.assertIsNone(await self.engine.resolve_log_chat(self.bot, self.engine.get_group_settings(-1001)))
        self.assertIsNone(self.engine.get_group_settings(-1001).log_chat_id)

    async def test_appeal_offer_survives_disabled_public_announcements(self):
        self.store.set_enabled(-1001, "appeal", True)
        self.gs.announce_in_group = False
        await self.engine.announce_ban_in_group(
            self.bot, -1001, self.gs, display_name="成员", actor_id=42, reason="测试封禁",
        )
        self.assertEqual(len(self.store.for_user(42, self.now())), 1)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 42)
