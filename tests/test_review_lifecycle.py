"""Real Telegram update entry points; external APIs mocked, SQLite real."""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram import (Chat, User, Message, Update, ChatMemberUpdated,
                      ChatMemberMember, ChatMemberLeft, ChatMemberAdministrator)

from adkiller.config import AppConfig
from adkiller.storage import Storage
from adkiller.llm import UniversalAIClient
from adkiller.guard import GuardEngine
from adkiller.panel import build_panel_view


def answer(spam=False):
    return NS(choices=[NS(message=NS(content='{"state":1,"spam_score":99}' if spam else '{"state":0,"spam_score":10}'))])


class ReviewLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = f"{tmp.name}/data.db"
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.cfg = AppConfig(telegram_bot_token="test", owner_ids={999}, cas_api_key="")
        self.llm = UniversalAIClient("test", "https://example.invalid/v1", "mock")
        self.addAsyncCleanup(self.llm.close)
        self.eng = GuardEngine(self.cfg,self.db,self.llm)
        self.addAsyncCleanup(self.eng.cas.close)
        self.gs = self.eng.get_group_settings(-1001, "TestGroup")
        self.gs.cas_enabled = False
        self.gs.anti_flood = False
        self.gs.announce_in_group = False
        self.gs.first_message_only = True
        self.gs.check_edited = True
        self.db.save_group(self.gs)
        self.db.moderation.set_enabled(-1001,"dm_log",False)
        self.bot = NS(id=1,get_chat_administrators=AsyncMock(return_value=[]),
                      get_chat_member=AsyncMock(return_value=NS(status="member")),
                      get_chat=AsyncMock(return_value=NS(photo=object(),bio="",personal_chat=None)),
                      delete_message=AsyncMock(return_value=True), ban_chat_member=AsyncMock(return_value=True),
                      ban_chat_sender_chat=AsyncMock(return_value=True), restrict_chat_member=AsyncMock(return_value=True),
                      send_message=AsyncMock(return_value=NS(message_id=100)))
        self.ctx = NS(bot=self.bot)
        self.api = AsyncMock(return_value=answer())
        self.llm.client.chat.completions.create = self.api
        self.chat = Chat(-1001,"supergroup",title="TestGroup")
        self.user = User(500,"Test",False)
        self.actor = User(999,"Owner",False)
        self.base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=120)

    def event(self, uid, second, *, join=True, user=None, chat=None, promote=False):
        user = user or self.user
        old = ChatMemberLeft(user) if join else ChatMemberMember(user)
        new = ChatMemberMember(user) if join else ChatMemberLeft(user)
        if promote:
            old = ChatMemberMember(user)
            new = ChatMemberAdministrator(user, True, False, True, True, True, True, True, True, True, True, True, True)
        return Update(uid,chat_member=ChatMemberUpdated(chat or self.chat,self.actor,
                      self.base+timedelta(seconds=second),old,new))

    def update(self, uid, mid, posted, *, text="Test benign message", edited=None, user=None, chat=None):
        message = Message(mid,self.base+timedelta(seconds=posted),chat or self.chat,
                          from_user=user or self.user,text=text,
                          edit_date=None if edited is None else self.base+timedelta(seconds=edited))
        return Update(uid,message=message if edited is None else None,
                      edited_message=message if edited is not None else None)

    async def member(self, update):
        await self.eng.handle_chat_member(update,self.ctx)

    async def submit(self, update):
        await self.eng.handle_message(update,self.ctx)

    def row(self):
        return self.db.conn.execute("SELECT * FROM user_stats WHERE chat_id=-1001 AND user_id=500").fetchone()

    def assert_no_penalty(self):
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_verified_rejoin_resets_current_review_only_and_survives_restart(self):
        await self.member(self.event(10,10))
        await self.submit(self.update(11,1,12))
        self.assertEqual(self.row()["clean_count"],1)
        self.assertEqual(self.row()["session_clean_count"],1)
        self.assertEqual(self.row()["first_review_status"],"done")
        leave = self.event(20,20,join=False)
        rejoin = self.event(21,21)
        await self.member(leave)
        await self.member(rejoin)
        await self.member(rejoin)  # exact replay
        await self.member(leave)   # out-of-order old event
        self.assertEqual(self.row()["session_generation"],2)
        self.assertEqual(self.row()["clean_count"],1)
        self.assertEqual(self.row()["session_clean_count"],0)
        await self.submit(self.update(22,2,22))
        self.assertEqual(self.api.await_count,2)
        self.assertEqual((self.row()["clean_count"],self.row()["session_clean_count"]),(2,1))
        self.assertEqual(self.db.first_review_summary(-1001)["done"],2)
        self.assertEqual(self.db.review_lifecycle.summary(-1001)["session_resets"],1)
        self.assertIn("已重新计入新人 1 次",build_panel_view(self.eng,self.gs,page="detail")[0])
        with Storage(self.path) as another:
            self.assertEqual(another.get_session_clean_count(-1001,500),1)
            self.assertEqual(another.get_clean_count(-1001,500),2)
            self.assertEqual(another.first_review_summary(-1001)["done"],2)
            self.assertEqual(another.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(another.review_lifecycle.observe_membership(rejoin.chat_member,rejoin.update_id),(False,False))
        self.assert_no_penalty()

    async def test_inflight_previous_session_must_not_penalize_new_member(self):
        await self.member(self.event(10,10))
        entered, release = asyncio.Event(),asyncio.Event()
        async def classify(**kwargs):
            if "old advertisement" in kwargs["messages"][-1]["content"]:
                entered.set()
                await release.wait()
                return answer(True)
            return answer()
        self.api.side_effect=classify
        first=self.update(11,1,12,text="old advertisement")
        task=asyncio.create_task(self.submit(first))
        await asyncio.wait_for(entered.wait(),2)
        token=self.eng.capture_review_token(first.message)
        self.assertIsNotNone(token)
        await self.member(self.event(20,20,join=False))
        await self.member(self.event(21,21))
        self.assertFalse(self.eng.review_token_current(token))
        await self.submit(self.update(22,2,22,text="fresh member hello"))
        release.set()
        await asyncio.wait_for(task,2)
        self.bot.delete_message.assert_not_awaited()
        self.assert_no_penalty()
        self.assertEqual((self.row()["first_message_id"],self.row()["first_review_status"]),(2,"done"))
        self.assertEqual(self.db.first_review_summary(-1001),{"pending":0,"done":1,"failed":0,"interrupted":1})
        self.assertEqual(self.row()["session_clean_count"],1)

    async def test_latest_edit_replaces_inflight_first_review_without_old_ban(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def classify(**kwargs):
            if "old advertisement" in kwargs["messages"][-1]["content"]:
                entered.set()
                await release.wait()
                return answer(True)
            return answer()
        self.api.side_effect=classify
        old=self.update(100,4,20,text="old advertisement")
        updated=self.update(101,4,20,text="edited to harmless content",edited=21)
        task=asyncio.create_task(self.submit(old))
        await asyncio.wait_for(entered.wait(),2)
        old_token=self.eng.capture_review_token(old.message)
        await self.submit(updated)
        self.assertFalse(self.eng.review_token_current(old_token))
        self.assertIsNone(self.eng.capture_review_token(old.message))
        new_token=self.eng.capture_review_token(updated.edited_message)
        self.assertIsNotNone(new_token)
        release.set()
        await asyncio.wait_for(task,2)
        self.bot.delete_message.assert_not_awaited()
        self.assert_no_penalty()
        self.assertEqual(self.row()["first_review_revision"],new_token.revision)
        self.assertEqual(self.row()["first_review_status"],"done")
        self.assertEqual(self.row()["session_clean_count"],1)
        self.assertEqual(self.db.review_lifecycle.summary(-1001)["superseded_reviews"],1)

    async def test_edits_disabled_still_invalidate_old_review_without_reassigning_first(self):
        self.gs.check_edited=False
        self.db.save_group(self.gs)
        entered,release=asyncio.Event(),asyncio.Event()
        async def classify(**kwargs):
            entered.set()
            await release.wait()
            return answer(True)
        self.api.side_effect=classify
        task=asyncio.create_task(self.submit(self.update(100,5,20)))
        await asyncio.wait_for(entered.wait(),2)
        await self.submit(self.update(101,5,20,text="edited",edited=21))
        release.set()
        await asyncio.wait_for(task,2)
        await self.submit(self.update(102,6,22))
        self.assertEqual(self.api.await_count,1)
        self.assertEqual((self.row()["first_message_id"],self.row()["first_review_status"]),(5,"interrupted"))
        self.bot.delete_message.assert_not_awaited()
        self.assert_no_penalty()

    async def test_edit_arrival_at_delete_boundary_stops_followup_ban(self):
        self.gs.first_message_only=False
        self.db.save_group(self.gs)
        self.api.side_effect=[answer(True),answer()]
        entered,release=asyncio.Event(),asyncio.Event()
        async def delete(*args,**kwargs):
            entered.set()
            await release.wait()
            return True
        self.bot.delete_message.side_effect=delete
        task=asyncio.create_task(self.submit(self.update(100,6,20)))
        await asyncio.wait_for(entered.wait(),2)
        await self.submit(self.update(101,6,20,edited=21,text="New content to avoid danger."))
        release.set()
        await asyncio.wait_for(task,2)
        self.bot.delete_message.assert_awaited_once()
        self.assert_no_penalty()
        self.assertEqual(self.db.get_today_metrics(-1001)["bans"],0)

    async def test_latest_edit_highwater_precedes_out_of_order_original_and_duplicate(self):
        self.gs.first_message_only=False
        self.db.save_group(self.gs)
        latest=self.update(105,7,20,edited=22,text="Latest revision.")
        original=self.update(101,7,20)
        older=self.update(103,7,20,edited=22,text="Earlier edit, same second.")
        await self.submit(latest)
        await self.submit(original)
        await self.submit(older)
        await self.submit(latest)
        self.assertEqual(self.api.await_count,1)
        self.assertTrue(self.eng.review_token_current(self.eng.capture_review_token(latest.edited_message)))
        self.assertEqual(self.db.review_lifecycle.summary(-1001)["stale_updates"],3)
        self.assert_no_penalty()

    async def test_previous_session_edit_cannot_be_used_to_punish_rejoined_member(self):
        await self.member(self.event(10,10))
        await self.submit(self.update(11,1,12))
        await self.member(self.event(20,20,join=False))
        await self.member(self.event(21,21))
        self.api.return_value=answer(True)
        await self.submit(self.update(22,1,12,edited=22))
        self.assertEqual(self.api.await_count,1)
        self.assert_no_penalty()
        self.api.return_value=answer()
        await self.submit(self.update(23,2,23))
        self.assertEqual(self.api.await_count,2)
        self.assertEqual(self.row()["first_message_id"],2)

    async def test_layered_newcomer_quota_is_per_session_historical_slots_retained(self):
        self.gs.layered_review_limit=3
        self.db.save_group(self.gs)
        await self.member(self.event(10,10))
        for i in range(1,5):
            await self.submit(self.update(10+i,i,10+i,text="hello"))
        self.assertEqual(self.api.await_count,3)
        await self.member(self.event(20,20,join=False))
        await self.member(self.event(21,21))
        for i in range(5,9):
            await self.submit(self.update(20+i,i,20+i,text="hello"))
        self.assertEqual(self.api.await_count,6)
        slots=self.db.conn.execute("SELECT session_generation,COUNT(*) FROM layered_review_slots GROUP BY session_generation").fetchall()
        self.assertEqual([tuple(r) for r in slots],[(1,3),(2,3)])
        self.assertEqual((self.row()["clean_count"],self.row()["session_clean_count"]),(6,3))

    async def test_group_isolation_and_whitelist_remain(self):
        self.db.increment_clean_count(-1002,500)
        self.db.trust_user(-1001,500,"Safe")
        await self.member(self.event(10,10))
        await self.member(self.event(20,20,join=False))
        await self.member(self.event(21,21))
        await self.submit(self.update(22,1,22))
        self.api.assert_not_awaited()
        self.assertEqual(self.db.get_session_clean_count(-1002,500),1)
        self.assertTrue(self.db.is_trusted(-1001,500))
        self.assert_no_penalty()

    async def test_admin_promotion_invalidates_inflight_member_review(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def classify(**kwargs):
            entered.set()
            await release.wait()
            return answer(True)
        self.api.side_effect=classify
        task=asyncio.create_task(self.submit(self.update(100,8,20)))
        await asyncio.wait_for(entered.wait(),2)
        await self.member(self.event(101,21,promote=True,join=False))
        release.set()
        await asyncio.wait_for(task,2)
        self.assert_no_penalty()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(self.row()["first_review_status"],"interrupted")

    async def test_revision_eviction_fail_closed_without_stranding_pending_first(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def classify(**kwargs):
            entered.set()
            await release.wait()
            return answer(True)
        self.api.side_effect=classify
        task=asyncio.create_task(self.submit(self.update(100,9,20)))
        await asyncio.wait_for(entered.wait(),2)
        with self.db.conn:
            self.db.conn.execute("DELETE FROM review_message_revision WHERE chat_id=-1001 AND message_id=9")
        release.set()
        await asyncio.wait_for(task,2)
        self.assert_no_penalty()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(self.row()["first_review_status"],"interrupted")

    async def test_capacity_eviction_retains_bounded_redelivery_fence(self):
        self.gs.first_message_only=False
        self.db.save_group(self.gs)
        original=self.update(200,1,10)
        with patch("adkiller.review_lifecycle.MAX_REVISIONS",3):
            await self.submit(original)
            await self.submit(self.update(201,2,11))
            await self.submit(self.update(202,3,12))
            await self.submit(self.update(203,4,13))
            self.assertIsNone(self.eng.capture_review_token(original.message))
            await self.submit(original)
        self.assertEqual(self.api.await_count,4)
        self.assertLessEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_message_revision").fetchone()[0],3)
        self.assert_no_penalty()

    async def test_saturated_dispatcher_observes_edit_before_concurrency_admission(self):
        started, release = asyncio.Event(),asyncio.Event()
        occupied = asyncio.Event()
        release_occupants = asyncio.Event()
        occupied_count=0
        async def classify(**kwargs):
            if "old spam" in kwargs["messages"][-1]["content"]:
                started.set()
                await release.wait()
                return answer(True)
            return answer()
        async def occupy():
            nonlocal occupied_count
            occupied_count += 1
            if occupied_count == 31:
                occupied.set()
            await release_occupants.wait()
        self.api.side_effect=classify
        old=self.update(300,3,20,text="old spam")
        edit=self.update(301,3,20,text="new harmless",edited=21)
        tasks=[asyncio.create_task(self.eng.order.process_update(old,self.submit(old)))]
        try:
            await asyncio.wait_for(started.wait(),2)
            token=self.eng.capture_review_token(old.message)
            tasks.extend(asyncio.create_task(self.eng.order.process_update(Update(1000+i),occupy())) for i in range(31))
            await asyncio.wait_for(occupied.wait(),2)
            tasks.append(asyncio.create_task(self.eng.order.process_update(edit,self.submit(edit))))
            await asyncio.sleep(0.01)
            self.assertFalse(self.eng.review_token_current(token))
        finally:
            release.set()
            release_occupants.set()
            await asyncio.wait_for(asyncio.gather(*tasks),2)
        self.bot.delete_message.assert_not_awaited()
        self.assert_no_penalty()
        self.assertEqual(self.row()["first_review_status"],"done")

    async def test_ingress_marks_edit_even_while_original_group0_is_blocked(self):
        entered,release=asyncio.Event(),asyncio.Event()
        original=self.update(110,10,20,text="old content")
        current=self.update(111,10,20,edited=21,text="current content")
        async def delayed_group0():
            entered.set()
            await release.wait()
            await self.submit(original)
        first=asyncio.create_task(self.eng.order.process_update(original,delayed_group0()))
        await asyncio.wait_for(entered.wait(),2)
        second=asyncio.create_task(self.eng.order.process_update(current,self.submit(current)))
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(asyncio.gather(first,second),2)
        self.assertEqual(self.api.await_count,1)
        self.assertIn("current content",self.api.await_args.kwargs["messages"][-1]["content"])
        self.assertEqual(self.row()["first_message_id"],10)
        self.assertEqual(self.row()["first_review_status"],"done")
        self.assert_no_penalty()
