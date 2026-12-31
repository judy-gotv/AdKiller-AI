"""0.2.6 appeal dispatch: production callbacks, real SQLite and fake Telegram only."""
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram.error import Forbidden, TimedOut

from adkiller.appeals import (AppealRoute, Delivery, handle_appeal_callback,
                              remind_pending, can_retry_notice, delivery_label)
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.moderation_workbench import Workbench
from adkiller.panel import build_panel_view, handle_callback, handle_private_owner_input
from adkiller.storage import Storage


class AppealRoutingTest(unittest.IsolatedAsyncioTestCase):
    CID = -1001

    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db.sqlite"
        self.db = Storage(str(self.path))
        self.addCleanup(lambda: self.db.close())
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.cfg = AppConfig(telegram_bot_token="t", owner_ids={999}, allowed_group_ids=set())
        self.engine = GuardEngine(self.cfg, self.db, self.llm)
        self.gs = self.engine.get_group_settings(self.CID, "测试群")
        self.gs.log_chat_id = 54
        self.db.save_group(self.gs)
        self.engine.get_group_settings(-1002, "隔离群")
        self.store = self.db.moderation
        self.members = {uid: NS(status="administrator", can_restrict_members=True, can_delete_messages=True,
            user=NS(id=uid, is_bot=False, username=name))
            for uid, name in [(52,"MainAdmin"), (53,"BackupAdmin"), (54,"LogAdmin")]}
        self.bot = NS(
            get_chat_administrators=AsyncMock(side_effect=self.admins),
            get_chat_member=AsyncMock(side_effect=self.membership),
            send_message=AsyncMock(return_value=NS(message_id=77)),
            unban_chat_member=AsyncMock(return_value=True),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine":self.engine}))
        self.now = int(time.time())

    async def admins(self, cid):
        return list(self.members.values()) if cid == self.CID else []

    async def membership(self, cid, uid):
        if cid == self.CID and uid in self.members:
            return self.members[uid]
        return NS(status="member", user=NS(id=uid, is_bot=False))

    def callback(self, data, uid=52, private=True):
        return NS(data=data, from_user=NS(id=uid), answer=AsyncMock(), edit_message_text=AsyncMock(),
                  message=NS(chat=NS(id=uid if private else self.CID,
                                     type="private" if private else "supergroup"),
                             message_id=44, reply_text=AsyncMock()))

    async def panel(self, action, uid=52, private=True):
        q = self.callback(f"cfg:{action}:{self.CID}", uid, private)
        await handle_callback(NS(callback_query=q), self.ctx)
        return q

    async def input(self, value, uid=52):
        msg = NS(chat=NS(id=uid,type="private"), text=value, reply_text=AsyncMock())
        await handle_private_owner_input(NS(message=msg, effective_user=NS(id=uid)), self.ctx)
        return msg.reply_text.await_args.args[0]

    async def case(self, uid):
        token = self.store.record(self.CID, uid, "测试群", "成员", "原因", self.now)
        q = self.callback(f"appeal:apply:{token}", uid)
        await handle_appeal_callback(NS(callback_query=q), self.ctx)
        return token

    def restart(self):
        self.db.close()
        self.db = Storage(str(self.path))
        self.engine = GuardEngine(self.cfg, self.db, self.llm)
        self.store = self.db.moderation
        self.ctx.application.bot_data["engine"] = self.engine

    async def test_private_panel_input_permissions_persistence_and_log_independence(self):
        _, buttons = build_panel_view(self.engine,self.gs,page="audit")
        self.assertTrue(any(b.callback_data == f"cfg:appeal_menu:{self.CID}"
                            for row in buttons.inline_keyboard for b in row))
        await self.panel("appeal_menu", private=False)
        self.assertEqual(self.bot.send_message.await_args.args[0],52)
        self.assertIn("解封申诉设置",self.bot.send_message.await_args.args[1])
        await self.panel("appeal_primary")
        stale=NS(chat=NS(id=52,type="private"),text="53",reply_text=AsyncMock(),
                 reply_to_message=NS(message_id=76))
        await handle_private_owner_input(NS(message=stale,effective_user=NS(id=52)),self.ctx)
        self.assertEqual(self.store.route(self.CID),AppealRoute())
        self.assertIn("不是当前",stale.reply_text.await_args.args[0])
        self.assertIn("✅",await self.input("@mainadmin"))
        await self.panel("appeal_backup")
        self.assertIn("不能相同",await self.input("52"))
        self.assertIn("✅",await self.input("53"))
        await self.panel("appeal_delay")
        self.assertIn("应为",await self.input("1"))
        self.assertIn("✅",await self.input("15"))
        await self.panel("appeal_cooldown")
        self.assertIn("✅",await self.input("5"))
        await self.panel("appeal_switch")
        self.store.set_enabled(self.CID,"dm_log",False)
        self.restart()
        route = self.store.route(self.CID)
        self.assertEqual((route.primary_id,route.backup_id,route.reminder_minutes,route.cooldown_minutes),
                         (52,53,15,5))
        self.assertEqual(self.engine.get_group_settings(self.CID).log_chat_id,54)
        self.assertFalse(self.store.enabled(self.CID,"dm_log"))
        self.assertTrue(self.store.enabled(self.CID,"appeal"))
        self.assertEqual(self.store.route(-1002),AppealRoute())
        self.bot.send_message.reset_mock()
        token = await self.case(42)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0],52)
        self.assertEqual(self.store.case(token,self.now)["notified_to"],52)
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_admin_demotion_and_invalid_recipient_do_not_change_route(self):
        await self.panel("appeal_primary")
        self.assertIn("未找到",await self.input("999"))
        self.assertEqual(self.store.route(self.CID),AppealRoute())
        self.members[52].can_restrict_members = False
        self.assertIn("无效",await self.input("53"))
        self.assertEqual(self.store.route(self.CID),AppealRoute())
        self.bot.send_message.reset_mock()
        q = await self.panel("appeal_menu", uid=999, private=False)
        self.bot.send_message.assert_not_awaited()
        self.assertIn("管理员", q.answer.await_args.args[0])

    async def test_primary_failure_backup_and_no_arbitrary_redirect(self):
        self.store.set_enabled(self.CID,"appeal",True)
        self.store.set_route(self.CID,AppealRoute(52,53))
        async def send(uid,*args,**kwargs):
            if uid == 52:
                raise Forbidden("not reachable")
            return NS(message_id=77)
        self.bot.send_message.side_effect = send
        token = await self.case(42)
        self.assertEqual([c.args[0] for c in self.bot.send_message.await_args_list],[52,53])
        self.assertEqual(self.store.case(token,self.now)["notified_to"],53)
        self.bot.send_message.reset_mock()
        self.members[52].can_restrict_members = False
        self.members[53].can_restrict_members = False
        second = await self.case(43)
        self.bot.send_message.assert_not_awaited()
        r = self.store.case(second,self.now)
        self.assertEqual(r["notice_state"],"failed")
        self.assertTrue(can_retry_notice(r))
        text,_ = Workbench(self.engine).build_appeal(self.CID,second)
        self.assertIn("通知未成功",text)
        self.members[54].can_restrict_members = True
        q = await self.panel("appeal_pending_0",uid=54)
        buttons = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertTrue(any(button.callback_data == f"cfg:appeal_case_{second}:{self.CID}"
                            for row in buttons for button in row))
        q = await self.panel(f"appeal_case_{second}",uid=54)
        self.assertIn("通知未成功",q.edit_message_text.await_args.args[0])

    async def test_explicit_failed_route_manual_retry_is_rate_limited(self):
        self.store.set_enabled(self.CID,"appeal",True)
        self.store.set_route(self.CID,AppealRoute(52,53))
        self.bot.send_message.side_effect=Forbidden("no private chat")
        token=await self.case(42)
        self.assertEqual(self.bot.send_message.await_count,2)
        self.bot.send_message.reset_mock(side_effect=True)
        q=self.callback(f"appeal:apply:{token}",42)
        await handle_appeal_callback(NS(callback_query=q),self.ctx)
        self.assertIn("1 分钟",q.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()
        self.store.conn.execute("UPDATE ban_appeals SET notified_at=? WHERE token=?",
                                (self.now-61,token))
        self.store.conn.commit()
        await handle_appeal_callback(NS(callback_query=q),self.ctx)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.store.case(token,self.now)["notice_state"],"sent")

    async def test_uncertain_delivery_never_blindly_falls_back_or_replays(self):
        self.store.set_enabled(self.CID,"appeal",True)
        self.store.set_route(self.CID,AppealRoute(52,53))
        self.bot.send_message.side_effect = TimedOut()
        token = await self.case(42)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.store.case(token,self.now)["notice_state"],"uncertain")
        self.restart()
        self.bot.send_message.reset_mock(side_effect=True)
        q = self.callback(f"appeal:apply:{token}",42)
        await handle_appeal_callback(NS(callback_query=q),self.ctx)
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(can_retry_notice(self.store.case(token,self.now)))
        # Manual decision still works after an uncertain notification.
        deny = self.callback(f"appeal:deny:{token}",53)
        await handle_appeal_callback(NS(callback_query=deny),self.ctx)
        self.assertEqual(self.store.case(token,self.now)["state"],"denied")
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_reminder_uses_backup_and_persisted_group_cooldown(self):
        self.store.set_enabled(self.CID,"appeal",True)
        self.store.set_route(self.CID,AppealRoute(52,53,15,5,self.now-1))
        a,b = await self.case(42),await self.case(43)
        self.bot.send_message.reset_mock()
        due = min(self.store.case(a,self.now)["applied_at"],self.store.case(b,self.now)["applied_at"])+900
        await remind_pending(self.engine,self.bot,now=due-1)
        self.bot.send_message.assert_not_awaited()
        await remind_pending(self.engine,self.bot,now=due)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0],53)
        self.assertIn("未处理申诉提醒",self.bot.send_message.await_args.args[1])
        done = [t for t in (a,b) if self.store.case(t,due)["reminder_state"] == "sent"]
        self.assertEqual(len(done),1)
        self.restart()
        await remind_pending(self.engine,self.bot,now=due+299)
        self.assertEqual(self.bot.send_message.await_count,1)
        await remind_pending(self.engine,self.bot,now=due+300)
        self.assertEqual(self.bot.send_message.await_count,2)
        await remind_pending(self.engine,self.bot,now=due+600)
        self.assertEqual(self.bot.send_message.await_count,2)
        self.assertIn("提醒：已发送",delivery_label(self.store.case(a,due),admin=True))
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_reminder_optin_no_old_backlog_disabled_and_resolved(self):
        self.store.set_enabled(self.CID,"appeal",True)
        old = self.store.record(self.CID,42,"测试群","成员","原因",self.now-3600)
        self.store.queue(old,self.now-3600)
        self.store.set_route(self.CID,AppealRoute(52,53,15,5,self.now))
        active = await self.case(43)
        closed = await self.case(44)
        self.store.decide(closed,"denied")
        self.bot.send_message.reset_mock()
        self.store.set_enabled(self.CID,"appeal",False)
        await remind_pending(self.engine,self.bot,now=self.now+1800)
        self.bot.send_message.assert_not_awaited()
        self.store.set_enabled(self.CID,"appeal",True)
        await remind_pending(self.engine,self.bot,now=self.now+1800)
        # There is no replay of the pre-opt-in or closed cases.
        self.assertEqual(self.store.case(old,self.now)["reminder_state"],"excluded")
        self.assertEqual(self.store.case(closed,self.now)["reminder_state"],"unattempted")
        self.assertEqual(self.store.case(active,self.now)["reminder_state"],"excluded")
        self.bot.send_message.assert_not_awaited()

    async def test_crashed_claims_are_uncertain_and_not_replayed(self):
        self.store.set_enabled(self.CID,"appeal",True)
        self.store.set_route(self.CID,AppealRoute(52,53,15,5,self.now-3600))
        token = self.store.record(self.CID,42,"测试群","成员","原因",self.now-1800)
        self.store.queue(token,self.now-1800)
        self.assertTrue(self.store.acquire(token,"pending",self.now-1700,notify=True))
        self.assertTrue(self.store.claim_reminder(token,self.CID,self.now))
        self.restart()
        r = self.store.case(token,self.now)
        self.assertEqual((r["notice_state"],r["reminder_state"]),("uncertain","uncertain"))
        await remind_pending(self.engine,self.bot,now=self.now+1800)
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(can_retry_notice(r))


class LegacyAppealsMigrationTest(unittest.TestCase):
    def test_old_pending_survives_and_notified_state_migrates(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/"legacy.db"
            conn=sqlite3.connect(path)
            conn.executescript("""CREATE TABLE ban_appeals (
                token TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL, display_name TEXT NOT NULL, reason TEXT NOT NULL,
                created_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'new',
                notified INTEGER NOT NULL DEFAULT 0, busy_until INTEGER NOT NULL DEFAULT 0);""")
            at=int(time.time())
            conn.execute("INSERT INTO ban_appeals VALUES (?,?,?,?,?,?,?,?,?,?)",
                         ("a"*16,-1001,42,"群","成员","原因",at,"pending",1,0))
            conn.commit()
            conn.close()
            db=Storage(str(path))
            try:
                r=db.moderation.case("a"*16,at)
                self.assertEqual(r["state"],"pending")
                self.assertEqual(r["notice_state"],"sent")
                self.assertEqual(r["applied_at"],0)
                self.assertFalse(can_retry_notice(r))
                self.assertEqual(db.moderation.route(-1001),AppealRoute())
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
