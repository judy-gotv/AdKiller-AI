"""Regression tests for finite CAPTCHA ownership and non-punitive startup recovery."""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import TimedOut, Forbidden
from adkiller.captcha import PendingCaptcha, SimpleCaptchaManager, _CAPTCHA_FIELDS
from adkiller.storage import Storage
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import build_panel_view, handle_callback

CID = -100123
UID = 44
MID = 50


def member(status="member", uid=UID, **kw):
    return NS(status=status, user=NS(id=uid, full_name="测试", is_bot=False), **kw)


def owned(entry, **kw):
    attrs = {f: False for f in _CAPTCHA_FIELDS}
    attrs.update(is_member=True, until_date=entry.mute_until)
    attrs.update(kw)
    return member("restricted", entry.user_id, **attrs)


def bot_for(get):
    return NS(id=1000, get_chat_member=AsyncMock(side_effect=get) if callable(get) else AsyncMock(return_value=get),
              restrict_chat_member=AsyncMock(return_value=True), ban_chat_member=AsyncMock(return_value=True),
              unban_chat_member=AsyncMock(return_value=True), send_message=AsyncMock(return_value=NS(message_id=MID)),
              delete_message=AsyncMock(return_value=True))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"cap.db"
        self.db = Storage(str(self.path))
        self.addCleanup(self.db.close)
        self.cap = SimpleCaptchaManager(self.db)
        self.cap.notify_issue = AsyncMock()
        self.addAsyncCleanup(self.cancel_tasks)

    async def cancel_tasks(self):
        tasks = [e.task for e in self.cap.pending.values() if e.task and not e.task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def save(self, *, expires=None, phase="pending", uid=UID, mid=MID, live=False):
        expiry = time.time()+60 if expires is None else expires
        entry = PendingCaptcha(CID, uid, "orange", mid, expiry, issued_at=expiry-90,
                               mute_until=int(expiry+60), phase=phase)
        self.db.save_captcha(CID, uid, "orange", mid, expiry,
                             issued_at=entry.issued_at, mute_until=entry.mute_until, phase=phase)
        if live:
            self.cap.pending[(CID, uid)] = entry
        return entry

    async def recover(self, bot, uid=UID):
        await self.cap.restore_pending(bot)
        entry = self.cap.pending[(CID, uid)]
        task = entry.task
        await task
        return entry

    def assert_no_mutation(self, bot):
        bot.restrict_chat_member.assert_not_called()
        bot.ban_chat_member.assert_not_called()
        bot.unban_chat_member.assert_not_called()

    async def test_old_db_upgrade_no_proof(self):
        path = Path(self.tmp.name)/"old.db"
        with sqlite3.connect(path) as con:
            con.execute("CREATE TABLE pending_captchas(chat_id INTEGER,user_id INTEGER,answer_key TEXT,message_id INTEGER,expires_at REAL,PRIMARY KEY(chat_id,user_id))")
            con.execute("INSERT INTO pending_captchas VALUES(?,?,?,?,?)", (CID, UID,"orange", MID,time.time()+40))
        old = Storage(str(path))
        self.addCleanup(old.close)
        self.cap = SimpleCaptchaManager(old)
        bot = bot_for(member())
        await self.recover(bot)
        self.assert_no_mutation(bot)
        bot.get_chat_member.assert_not_called()
        self.assertIsNone(old.get_captcha(CID,UID))
        self.assertEqual(old.captcha_summary(CID)["stale"],1)

    async def test_shutdown_cancels_timers_preserving_durable_pending_challenge(self):
        entry = self.save()
        bot = bot_for(owned(entry))
        resumed = await self.recover(bot)
        timer = resumed.task
        self.assertFalse(timer.done())
        await self.cap.stop()
        self.assertTrue(timer.done())
        self.assertFalse(self.cap.pending)
        self.assertEqual(self.db.get_captcha(CID, UID)["phase"], "pending")
        self.assert_no_mutation(bot)
        # New process can safely reconcile the preserved card, not kick.
        self.cap = SimpleCaptchaManager(self.db)
        recovered = await self.recover(bot)
        self.assertTrue(recovered.recovered)
        await self.cap.stop()

    async def test_already_expired_on_restart_never_kicks_even_during_mute_grace(self):
        entry = self.save(expires=time.time()-1)
        bot = bot_for(owned(entry))
        await self.recover(bot)
        self.assert_no_mutation(bot)
        bot.get_chat_member.assert_not_called()
        self.assertEqual(self.db.captcha_summary(CID)["stale"],1)

    async def test_uncertain_mutation_intent_is_not_replayed(self):
        for phase in ("answering", "answer_uncertain", "timing_out", "releasing"):
            entry = self.save(phase=phase)
            bot = bot_for(owned(entry))
            await self.recover(bot)
            self.assert_no_mutation(bot)
        self.assertEqual(self.db.captcha_summary(CID)["uncertain"],4)
        # Owner alert limited to one per group even during a restored backlog.
        self.cap.notify_issue.assert_awaited_once()

    async def test_future_recovery_reconciles_actual_state_and_callback_card(self):
        entry = self.save()
        bot = bot_for(owned(entry))
        new_entry = await self.recover(bot)
        self.assertEqual(self.db.captcha_summary(CID)["recovered"],1)
        self.assertFalse(new_entry.task.done())
        ok, _ = await self.cap.handle_answer(bot,CID,UID,UID,"orange",message_id=MID-1)
        self.assertFalse(ok)
        self.assert_no_mutation(bot)
        ok, text = await self.cap.handle_answer(bot,CID,UID,UID,"orange",message_id=MID)
        self.assertTrue(ok, text)
        bot.restrict_chat_member.assert_awaited_once()
        bot.ban_chat_member.assert_not_called()
        self.assertIsNone(self.db.get_captcha(CID, UID))
        with Storage(str(self.path)) as reopened:
            self.assertEqual(reopened.captcha_summary(CID)["verified"],1)

    async def test_recovered_live_mute_can_still_be_answered_but_never_kicked(self):
        original = self.save()
        bot = bot_for(owned(original))
        resumed = await self.recover(bot)
        self.assertTrue(resumed.recovered)
        # Simulate a missed offline rejoin preserving the exact old mute. Status alone
        # cannot establish join identity, so recovered timeout must be non-punitive.
        task = resumed.task
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        with patch("adkiller.captcha.time.time",return_value=resumed.expires_at+1):
            await self.cap._expire_after(bot,resumed,0)
        self.assert_no_mutation(bot)
        self.assertEqual(self.db.captcha_summary(CID)["stale"],1)

    async def test_other_membership_or_restrictions_retire_without_mutations(self):
        for state in ("member", "administrator", "creator", "left", "kicked", "different_deadline", "changed_permissions", "restricted_nonmember"):
            entry = self.save()
            actual = {"different_deadline": owned(entry, until_date=entry.mute_until+300),
                      "changed_permissions": owned(entry, can_send_messages=True),
                      "restricted_nonmember": owned(entry, is_member=False)}.get(state, member(state))
            bot = bot_for(actual)
            await self.recover(bot)
            self.assert_no_mutation(bot)
            self.assertIsNone(self.db.get_captcha(CID,UID))
        self.assertEqual(self.db.captcha_summary(CID)["stale"],8)

    async def test_query_failure_retries_bounded_then_notifies(self):
        self.save()
        bot = bot_for(member())
        bot.get_chat_member.side_effect = TimedOut("synthetic")
        with patch("adkiller.captcha.asyncio.sleep", new=AsyncMock()):
            await self.recover(bot)
        self.assertEqual(bot.get_chat_member.await_count,3)
        self.assert_no_mutation(bot)
        self.assertEqual(self.db.captcha_summary(CID)["uncertain"],1)
        self.cap.notify_issue.assert_awaited_once()

    async def test_transient_recovery_can_reconcile_after_retry(self):
        entry=self.save()
        bot=bot_for(owned(entry))
        bot.get_chat_member.side_effect=[TimedOut("synthetic"),owned(entry)]
        real_sleep=asyncio.sleep
        async def short_sleep(delay):
            if delay>5:
                await real_sleep(delay)
        with patch("adkiller.captcha.asyncio.sleep",side_effect=short_sleep):
            resumed=await self.recover(bot)
        self.assertEqual(bot.get_chat_member.await_count,2)
        self.assertEqual(self.db.captcha_summary(CID)["recovered"],1)
        self.assert_no_mutation(bot)
        self.assertFalse(resumed.task.done())

    async def test_stale_answer_does_not_lift_other_admin_restriction(self):
        entry=self.save(live=True)
        bot=bot_for(owned(entry,until_date=entry.mute_until+3600))
        ok,_=await self.cap.handle_answer(bot,CID,UID,UID,"orange",message_id=MID)
        self.assertFalse(ok)
        self.assert_no_mutation(bot)
        self.assertIsNone(self.db.get_captcha(CID,UID))

    async def test_rejoin_during_live_timeout_lookup_invalidates_old_challenge(self):
        entry = self.save(expires=time.time()-1, live=True)
        async def query(*args):
            self.cap.observe_membership(CID,member("left"),member(),event_date=time.time())
            return owned(entry)  # stale network response must not reach the ban call
        bot = bot_for(query)
        await self.cap._expire_after(bot,entry,0)
        self.assert_no_mutation(bot)
        self.assertEqual(self.db.captcha_summary(CID)["stale"],1)

    async def test_fresh_timeout_rechecks_after_recovery_and_preserves_external_ban(self):
        entry = self.save(expires=time.time()-1,live=True)
        async def query(*args):
            # Simulate admin installs permanent ban immediately after finite CAPTCHA kick.
            return member("kicked",until_date=0) if entry.kick_until else owned(entry)
        bot = bot_for(query)
        with patch("adkiller.captcha.asyncio.sleep",new=AsyncMock()):
            await self.cap._expire_after(bot,entry,0)
        bot.ban_chat_member.assert_awaited_once()
        self.assertGreaterEqual(bot.ban_chat_member.call_args.kwargs["until_date"],int(time.time())+45)
        bot.unban_chat_member.assert_not_called()
        self.cap.notify_issue.assert_awaited_once()
        self.assertEqual(self.db.captcha_summary(CID)["uncertain"],1)

    async def test_fresh_timeout_can_soft_kick_and_unban_exact_ban(self):
        entry = self.save(expires=time.time()-1,live=True)
        async def query(*args):
            return member("kicked", until_date=entry.kick_until) if entry.kick_until else owned(entry)
        bot = bot_for(query)
        with patch("adkiller.captcha.asyncio.sleep",new=AsyncMock()):
            await self.cap._expire_after(bot,entry,0)
        bot.ban_chat_member.assert_awaited_once()
        bot.unban_chat_member.assert_awaited_once_with(CID, UID, only_if_banned=True)
        self.assertEqual(self.db.captcha_summary(CID)["timeout"],1)

    async def test_paused_protected_disabled_and_expired_mute_never_kick(self):
        for mode in ("paused", "protected", "disabled", "expired"):
            expiry = time.time()-100 if mode=="expired" else time.time()-1
            entry=self.save(expires=expiry,live=True)
            self.cap.may_sanction = lambda cid: mode!="paused"
            self.cap.protected_member = lambda cid,uid: mode=="protected"
            if mode=="disabled":
                self.cap.cancel_group(CID)
            bot=bot_for(owned(entry))
            await self.cap._expire_after(bot,entry,0)
            self.assert_no_mutation(bot)
        self.assertEqual(self.db.captcha_summary(CID)["stale"],4)

    async def test_answer_failure_then_timeout_no_kick(self):
        entry=self.save(live=True)
        bot=bot_for(owned(entry))
        bot.restrict_chat_member.side_effect=TimedOut("synthetic")
        ok,_=await self.cap.handle_answer(bot,CID,UID,UID,"orange",message_id=MID)
        self.assertFalse(ok)
        self.assertEqual(self.db.get_captcha(CID,UID)["phase"],"answer_uncertain")
        old=entry.task
        old.cancel(); await asyncio.gather(old,return_exceptions=True)
        with patch("adkiller.captcha.time.time",return_value=entry.expires_at+1):
            await self.cap._expire_after(bot,entry,0)
        bot.ban_chat_member.assert_not_called()
        self.assertEqual(self.db.captcha_summary(CID)["uncertain"],1)

    async def test_start_never_overwrites_preexisting_personal_restriction(self):
        entry=PendingCaptcha(CID,UID,"orange",MID,time.time()+60,mute_until=int(time.time()+120),issued_at=time.time()-1)
        bot=bot_for(owned(entry))
        ok=await self.cap.start_challenge(bot,CID,member().user)
        self.assertFalse(ok)
        self.assert_no_mutation(bot)
        bot.send_message.assert_not_called()

    async def test_guard_and_panel_entrypoints(self):
        llm=UniversalAIClient("", "", "")
        engine=GuardEngine(AppConfig(telegram_bot_token="t",owner_ids={999}),self.db,llm)
        self.addAsyncCleanup(llm.close)
        self.addAsyncCleanup(engine.cas.close)
        self.cap=engine.captcha
        group=engine.get_group_settings(CID,"测试群")
        group.cas_enabled=False
        group.join_captcha=True
        self.db.save_group(group)
        # Real guard entrypoint uses exact finite restriction, then panel callback binds message ID.
        user=member().user
        async def query(*args):
            entry=self.cap.pending[(CID,UID)]
            return owned(entry) if entry.message_id else member()
        bot=bot_for(query)
        chat=NS(id=CID,title="测试群",type="supergroup")
        ctx=NS(bot=bot,application=NS(bot_data={"engine":engine}))
        await engine.handle_chat_member(NS(chat_member=NS(chat=chat,old_chat_member=member("left"),new_chat_member=member(),date=None)),ctx)
        self.assertEqual(self.db.captcha_summary(CID)["pending"],1)
        query_msg=NS(chat=chat,message_id=MID-1)
        q=NS(data=f"cap:{CID}:{UID}:orange",from_user=user,message=query_msg,answer=AsyncMock())
        await handle_callback(NS(callback_query=q),ctx)
        self.assertIn("不是当前验证",q.answer.call_args.args[0])
        self.assertEqual(bot.restrict_chat_member.await_count,1)
        q.message.message_id=MID
        await handle_callback(NS(callback_query=q),ctx)
        self.assertIn("验证通过",q.answer.call_args.args[0])
        bot.ban_chat_member.assert_not_called()
        self.assertEqual(bot.restrict_chat_member.await_count,2)
        text,_=build_panel_view(engine,group,page="detail")
        self.assertIn("重启恢复 0",text)
        self.assertIn("验证通过 1",text)


if __name__ == "__main__":
    unittest.main()
