"""Drive Telegram extension handlers with fake Bot API and a real SQLite store."""

from datetime import datetime, timedelta, timezone
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from itertools import count
import sqlite3
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import Forbidden, TimedOut

from adkiller.community_extensions import (
    COMMUNITY_EXTENSION_PATTERN, CommunityExtensions, cmd_community, community_extension_callback,
)
from adkiller.ops_store import OpsStore
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import handle_callback, handle_private_owner_input
from adkiller.storage import Storage


class CommunityExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.now = int(time.time())
        self.chat = NS(id=-1001, type="supergroup", title="测试群")
        self.other = NS(id=-1002, type="supergroup", title="其他群")
        self.user = NS(id=500, is_bot=False, full_name="Judy")
        self.admin = NS(id=600, is_bot=False, full_name="Admin")
        self.private = NS(id=600, type="private")
        self.group_settings = NS(dry_run=False, enabled=True, chat_title=self.chat.title)
        self.check_admin = AsyncMock(side_effect=self._check_admin)
        self.engine = NS(
            storage=NS(conn=self.db, has_group=lambda cid: cid in (-1001, -1002)),
            llm=NS(is_configured=True),
            is_group_allowed=lambda cid: cid in (-1001, -1002),
            check_admin_perm=self.check_admin,
            get_group_settings=lambda cid: self.group_settings,
            mark_command_handled=lambda *a: None,
            ops_v22=NS(store=OpsStore(self.db), receive=AsyncMock(return_value=False)),
        )
        self.engine.ops_v22.store.set_rollout("community", "public")
        self.ext = CommunityExtensions(self.engine)
        self.engine.community_extensions = self.ext
        self.ids = count(25)
        fresh_message = lambda *a, **k: NS(message_id=next(self.ids))
        self.bot = NS(
            get_chat_member=AsyncMock(side_effect=self._get_member),
            send_message=AsyncMock(side_effect=fresh_message),
            send_photo=AsyncMock(side_effect=fresh_message),
            delete_message=AsyncMock(), pin_chat_message=AsyncMock(), unpin_chat_message=AsyncMock(),
        )
        self.context = NS(application=NS(bot_data={"engine": self.engine}), bot=self.bot)

    async def _check_admin(self, bot, chat, actor, **kwargs):
        return actor == self.admin.id and chat == self.chat.id

    async def _get_member(self, cid, uid):
        status = "administrator" if uid == self.admin.id and cid == self.chat.id else ("left" if uid == 999 else "member")
        return NS(status=status, user=NS(id=uid, is_bot=False), can_restrict_members=True, can_pin_messages=True)

    def set(self, key, value=True):
        self.ext.store.set(self.chat.id, key, value)

    def message(self, chat, **options):
        return NS(
            chat=chat, message_id=next(self.ids), message_thread_id=options.pop("thread", None),
            reply_text=AsyncMock(side_effect=lambda *a, **k: NS(message_id=next(self.ids))),
            **options,
        )

    async def click(self, chat, user, data, *, message=None):
        self.assertRegex(data, COMMUNITY_EXTENSION_PATTERN)
        q = NS(
            message=message or self.message(chat), from_user=user, data=data,
            answer=AsyncMock(), edit_message_text=AsyncMock(),
        )
        await community_extension_callback(NS(callback_query=q), self.context)
        return q

    async def input(self, field, value, *, actor=None, photo=None, row=0):
        actor = actor or self.admin
        await self.click(self.private, self.admin, f"ce:in:{self.chat.id}:{field}:{row}")
        d = self.ext.pending[(self.private.id, self.admin.id)]
        msg = self.message(
            self.private, text=value, photo=photo, reply_to_message=NS(message_id=d.prompt), from_user=actor,
        )
        return await self.ext.receive(NS(message=msg, effective_user=actor), self.context), msg

    def date(self, offset_minutes=60):
        return (datetime.now(timezone(timedelta(hours=8))) + timedelta(minutes=offset_minutes)).strftime(
            "%Y-%m-%d %H:%M +08:00"
        )

    async def test_admin_panel_is_private_and_needs_fresh_admin(self):
        self.check_admin.side_effect = None
        self.check_admin.return_value = True
        denied = await self.click(self.chat, self.user, "ce:admin:-1001")
        self.assertIn("管理员", denied.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()
        ok = await self.click(self.chat, self.admin, "ce:admin:-1001", message=self.message(self.chat, thread=42))
        self.assertIn("私聊", ok.answer.await_args.args[0])
        self.assertEqual(self.bot.send_message.await_args.args[0], self.admin.id)
        allowed = await self.click(self.private, self.admin, "ce:t:-1001:resources")
        self.assertTrue(allowed.edit_message_text.await_count)
        cross = await self.click(self.private, self.admin, "ce:t:-1002:resources")
        self.assertIn("管理员", cross.answer.await_args.args[0])
        self.assertFalse(self.ext.store.settings(self.other.id)["resources"])

    async def test_forced_reply_binds_admin_and_original_prompt(self):
        handled, _ = await self.input("resource", "安装｜Docker\n按照文档部署", actor=self.user)
        self.assertFalse(handled)
        self.assertEqual(self.ext.store.resources(self.chat.id), [])

    async def test_keyword_resource_menu_and_cooldown(self):
        self.set("resources")
        handled, _ = await self.input("resource", "安装｜Docker 部署\n按照文档部署\n怎么更新｜90")
        self.assertTrue(handled)
        msg = self.message(self.chat)
        await cmd_community(NS(message=msg, effective_user=self.user), self.context)
        self.assertIn("资料库", msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text)
        page = await self.click(self.chat, self.user, "ce:resources:0")
        buttons = page.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        category = await self.click(self.chat, self.user, buttons[0][0].callback_data)
        items = category.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        detail = await self.click(self.chat, self.user, items[0][0].callback_data)
        self.assertIn("按照文档部署", detail.edit_message_text.await_args.args[0])
        match = self.message(self.chat, thread=12, text="请问怎么更新呀？", from_user=self.user)
        self.assertTrue(await self.ext.maybe_keyword(self.bot, match))
        self.assertFalse(await self.ext.maybe_keyword(self.bot, match))
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 12)
        other = self.message(self.other, text="怎么更新", from_user=self.user)
        self.assertFalse(await self.ext.maybe_keyword(self.bot, other))

    async def test_onboarding_limits_only_new_users_until_acknowledgement(self):
        self.set("onboarding")
        self.set("ack")
        self.set("links")
        link = self.message(self.chat, text="https://example.org", from_user=self.user, entities=[])
        self.assertFalse(await self.ext.check_onboarding(self.bot, link))
        await self.ext.on_join(self.bot, self.chat, self.user)
        ordinary = self.message(self.chat, text="你好", from_user=self.user)
        self.assertFalse(await self.ext.check_onboarding(self.bot, ordinary))
        self.group_settings.dry_run = True
        self.assertFalse(await self.ext.check_onboarding(self.bot, link))
        self.group_settings.dry_run = False
        self.assertTrue(await self.ext.check_onboarding(self.bot, link))
        self.bot.delete_message.assert_awaited_once_with(self.chat.id, link.message_id)
        await self.click(self.chat, NS(id=501, is_bot=False), "ce:ack")
        self.assertTrue(self.ext.onboarding_pending(self.chat.id, self.user.id))
        q = await self.click(self.chat, self.user, "ce:ack")
        self.assertIn("已确认", q.answer.await_args.args[0])
        self.assertFalse(await self.ext.check_onboarding(self.bot, link))
        self.ext.on_leave(self.chat.id, self.user.id)
        self.assertFalse(self.ext.onboarding_pending(self.chat.id, self.user.id))
        await self.ext.on_join(self.bot, self.chat, self.user)
        self.assertTrue(self.ext.onboarding_pending(self.chat.id, self.user.id))

    async def test_event_waitlist_accepts_offered_user_only_after_admission(self):
        self.set("events")
        matched, _ = await self.input("event", f"线上讨论\n{self.date()}\n1｜5｜20\n讨论群规")
        self.assertTrue(matched)
        e = self.ext.store.events(self.chat.id, self.now)[0]
        item = e["id"]
        await self.click(self.chat, self.user, f"ce:join:{item}")
        second = NS(id=501, is_bot=False)
        pending = await self.click(self.chat, second, f"ce:join:{item}")
        self.assertIn("候补", pending.answer.await_args.args[0])
        await self.click(self.chat, self.user, f"ce:cancel:{item}")
        self.assertEqual(self.ext.store.counts(item).get("going", 0), 0)
        self.assertEqual(self.ext.store.event_user(item, second.id)["state"], "offered")
        await self.ext.tick(self.bot, self.now + 1)
        sent = self.bot.send_message.await_args
        self.assertEqual(sent.args[0], second.id)
        button = sent.kwargs["reply_markup"].inline_keyboard[0][0]
        stranger = await self.click(NS(id=503, type="private"), NS(id=503), button.callback_data)
        self.assertIn("没有", stranger.answer.await_args.args[0])
        self.assertEqual(self.ext.store.counts(item).get("going", 0), 0)
        await self.click(NS(id=501, type="private"), second, button.callback_data)
        self.assertEqual(self.ext.store.counts(item)["going"], 1)
        self.assertEqual(self.ext.store.event_user(item, second.id)["state"], "going")

    async def test_offer_expiry_refills_first_eligible_member_with_no_double_count(self):
        self.set("events")
        item = self.ext.store.add_event(self.chat.id, "测试", "", self.now+900, "+08:00", 1, 300, 60, 600, self.now)
        s = self.ext.store
        for actor in (500, 501, 502):
            s.rsvp(self.chat.id, item, actor, "join", self.now)
        s.rsvp(self.chat.id, item, 500, "cancel", self.now)
        await self.ext.tick(self.bot, self.now+301)
        self.assertEqual(s.event_user(item, 501)["state"], "expired")
        self.assertEqual(s.event_user(item, 502)["state"], "offered")
        self.assertNotEqual(s.rsvp(self.chat.id, item, 501, "accept", self.now+302), "going")
        self.assertEqual(s.rsvp(self.chat.id, item, 502, "accept", self.now+302), "going")
        await self.ext.tick(self.bot, self.now+850)
        reminder_count = self.bot.send_message.await_count
        self.assertIn("活动提醒", self.bot.send_message.await_args.args[1])
        await self.ext.tick(self.bot, self.now+851)
        self.assertEqual(self.bot.send_message.await_count, reminder_count)

    async def test_announcement_keeps_topic_pins_and_unpins_even_after_pause(self):
        self.set("announcements")
        await self.click(self.chat, self.admin, "ce:admin:-1001", message=self.message(self.chat, thread=42))
        await self.input("announcement", f"{self.date()}\n5\n讨论安排\n欢迎参加！")
        a = self.ext.store.announcements(self.chat.id)[0]
        self.assertEqual(a["thread_id"], 42)
        await self.ext.tick(self.bot, a["send_at"])
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 42)
        self.bot.pin_chat_message.assert_awaited_once()
        self.set("announcements", False)
        self.engine.ops_v22.store.set_rollout("community", "off")
        await self.ext.tick(self.bot, a["unpin_at"])
        self.bot.unpin_chat_message.assert_awaited_once()

    async def test_announcement_expiry_or_uncertain_send_never_reposts(self):
        self.set("announcements")
        old = self.ext.store.add_announcement(
            self.chat.id, None, "旧公告", self.now-200, self.now-80, 0, "+08:00", self.admin.id,
        )
        new = self.ext.store.add_announcement(
            self.chat.id, None, "新公告", self.now, self.now+120, 0, "+08:00", self.admin.id,
        )
        self.bot.send_message.side_effect = TimedOut()
        await self.ext.tick(self.bot, self.now)
        self.bot.send_message.assert_awaited_once()
        await self.ext.tick(self.bot, self.now+10)
        self.bot.send_message.assert_awaited_once()
        states = {r["id"]: r["state"] for r in self.ext.store.announcements(self.chat.id)}
        self.assertEqual(states, {old: "expired", new: "unknown"})

    async def test_contribution_badge_is_admin_awarded_and_reported_to_member_privately(self):
        self.set("badges")
        await self.input("badge", "500\n耐心答疑\n帮助新人")
        self.assertEqual(len(self.ext.store.badges(self.chat.id, 500)), 1)
        q = await self.click(self.chat, self.user, "ce:mine")
        self.assertIn("耐心答疑", q.answer.await_args.args[0])
        self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        self.bot.send_message.assert_not_awaited()
        q = await self.click(self.chat, NS(id=501), "ce:mine")
        self.assertNotIn("耐心答疑", q.answer.await_args.args[0])

    async def test_transparency_card_has_contact_and_actual_ai_setting_without_scores(self):
        self.set("transparency")
        await self.input("contact", "https://t.me/help_group")
        q = await self.click(self.chat, self.user, "ce:rules")
        self.assertIn("AI 服务", q.edit_message_text.await_args.args[0])
        self.assertNotIn("阈值", q.edit_message_text.await_args.args[0])
        self.assertIn("/appeal", q.edit_message_text.await_args.args[0])
        buttons = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].url, "https://t.me/help_group")

    async def test_real_welcome_card_preview_never_posts_in_group_and_renders_final_content(self):
        await self.input("title", "欢迎朋友")
        await self.input("body", "{name}，这里是{group}。")
        await self.click(self.private, self.admin, "ce:pal:-1001")
        await self.click(self.private, self.admin, "ce:preview:-1001")
        payload = self.bot.send_photo.await_args.kwargs
        self.assertEqual(payload["chat_id"], self.admin.id)
        self.assertIn("Admin，这里是测试群", payload["caption"])
        self.assertTrue(payload["photo"].input_file_content.startswith(b"\x89PNG"))
        self.assertEqual(payload["reply_markup"].inline_keyboard[0][0].callback_data, "ce:previewonly")
        self.set("welcome")
        await self.ext.on_join(self.bot, self.chat, self.user)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"], self.chat.id)
        self.assertIn("Judy，这里是测试群", self.bot.send_photo.await_args.kwargs["caption"])
        self.assertNotIn("预览", self.bot.send_photo.await_args.kwargs["caption"])

    async def test_pilot_pause_blocks_member_actions_and_no_dm_access_origin(self):
        self.set("resources")
        self.engine.ops_v22.store.set_group_flag(self.chat.id, "community", "paused", True)
        q = await self.click(self.chat, self.user, "ce:resources:0")
        self.assertIn("未开放", q.answer.await_args.args[0])
        self.engine.ops_v22.store.set_group_flag(self.chat.id, "community", "paused", False)
        q = await self.click(NS(id=500, type="private"), self.user, "ce:resources:0")
        self.assertIn("对应群", q.answer.await_args.args[0])

    async def test_admin_must_start_dm_before_group_panel_sends_data(self):
        self.bot.send_message.side_effect = Forbidden("no DM")
        q = await self.click(self.chat, self.admin, "ce:admin:-1001")
        self.assertIn("/start", q.answer.await_args.args[0])
        q.edit_message_text.assert_not_awaited()

    async def test_private_input_hook_does_not_swallow_unrelated_replies(self):
        await self.click(self.private, self.admin, "ce:in:-1001:resource:0")
        draft = self.ext.pending[(self.admin.id, self.admin.id)]
        self.engine.is_owner = lambda _uid: True
        self.engine.pop_owner_input_state = lambda _uid: None
        msg = self.message(
            self.private, text="这是别的操作", reply_to_message=NS(message_id=draft.prompt+100), from_user=self.admin,
        )
        with patch("adkiller.panel._process_admin_config_input", new=AsyncMock(return_value=True)) as remaining:
            await handle_private_owner_input(NS(message=msg, effective_user=self.admin), self.context)
        remaining.assert_awaited_once()
        self.assertIs(self.ext.pending[(self.admin.id, self.admin.id)], draft)
        msg.reply_text.assert_not_awaited()

    async def test_concurrent_join_actions_do_not_oversell_or_bypass_a_pending_offer(self):
        self.set("events")
        item = self.ext.store.add_event(self.chat.id, "测试", "", self.now+900, "+08:00", 1, 300, 60, 600, self.now)
        await asyncio.gather(
            *(self.click(self.chat, NS(id=i), f"ce:join:{item}") for i in range(500, 512)),
        )
        s = self.ext.store
        self.assertEqual(s.counts(item), {"going": 1, "waiting": 11})
        going = self.db.execute("SELECT user_id FROM ce_event_users WHERE event_id=? AND state='going'", (item,)).fetchone()[0]
        await asyncio.gather(
            self.click(self.chat, NS(id=going), f"ce:cancel:{item}"),
            self.click(self.chat, NS(id=900), f"ce:join:{item}"),
        )
        self.assertEqual(s.counts(item), {"cancelled": 1, "offered": 1, "waiting": 11})
        self.assertEqual(s.event_user(item, 900)["state"], "waiting")

    async def test_rsvp_notice_rechecks_state_after_async_member_lookup(self):
        self.set("events")
        item = self.ext.store.add_event(self.chat.id, "测试", "", self.now+900, "+08:00", 1, 300, 60, 600, self.now)
        s = self.ext.store
        s.rsvp(self.chat.id, item, 500, "join", self.now)
        s.rsvp(self.chat.id, item, 501, "join", self.now)
        s.rsvp(self.chat.id, item, 500, "cancel", self.now)
        async def member_cancelled(cid, uid):
            s.rsvp(cid, item, uid, "cancel", self.now+1)
            return await self._get_member(cid, uid)
        self.bot.get_chat_member.side_effect = member_cancelled
        await self.ext.tick(self.bot, self.now+1)
        self.bot.send_message.assert_not_awaited()

    async def test_real_guard_defers_onboarding_until_captcha_callback(self):
        with TemporaryDirectory() as temp:
            storage = Storage(str(Path(temp)/"guard.sqlite"))
            self.addCleanup(storage.close)
            llm = UniversalAIClient("", "", "")
            self.addAsyncCleanup(llm.close)
            engine = GuardEngine(AppConfig(telegram_bot_token="t", owner_ids={self.admin.id}), storage, llm)
            self.addAsyncCleanup(engine.cas.close)
            gs = engine.get_group_settings(self.chat.id, "测试群")
            gs.cas_enabled = False
            gs.join_captcha = True
            storage.save_group(gs)
            engine.community_extensions = CommunityExtensions(engine)
            engine.ops_v22 = NS(store=OpsStore(storage.conn))
            engine.ops_v22.store.set_rollout("community", "public")
            ext = engine.community_extensions
            ext.store.set(self.chat.id, "onboarding", True)
            ext.store.set(self.chat.id, "ack", True)
            ext.store.set(self.chat.id, "links", True)
            engine.captcha.start_challenge = AsyncMock(return_value=True)
            engine.captcha.handle_answer = AsyncMock(return_value=(True, "通过"))
            cm = NS(
                chat=self.chat, old_chat_member=NS(status="left", user=self.user),
                new_chat_member=NS(status="member", user=self.user),
            )
            context = NS(bot=self.bot, application=NS(bot_data={"engine": engine}))
            await engine.handle_chat_member(NS(chat_member=cm), context)
            engine.captcha.start_challenge.assert_awaited_once()
            self.assertFalse(ext.onboarding_pending(self.chat.id, self.user.id))
            self.bot.send_message.assert_not_awaited()
            q = NS(
                data=f"cap:{self.chat.id}:{self.user.id}:orange", from_user=self.user,
                message=self.message(self.chat), answer=AsyncMock(),
            )
            await handle_callback(NS(callback_query=q), context)
            self.assertTrue(ext.onboarding_pending(self.chat.id, self.user.id))
            self.assertIn("确认群规", self.bot.send_message.await_args.kwargs["text"])
