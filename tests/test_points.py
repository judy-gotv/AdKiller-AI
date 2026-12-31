"""Live handler seam + durable local SQLite tests; no Telegram/API network calls."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import TimedOut

from adkiller.community_extensions import (
    COMMUNITY_EXTENSION_PATTERN, CommunityExtensions, cmd_community, community_extension_callback,
)
from adkiller.ops_store import OpsStore
from adkiller.points_store import PointsStore, parse_zone
from adkiller.storage import Storage


A, B, USER, ADMIN, OTHER_ADMIN = -1001, -1002, 500, 600, 601


class PointsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"adkiller.db"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.store = PointsStore(self.conn)
        self.now = int(datetime(2027,1,1,15,59,tzinfo=timezone.utc).timestamp())

    def test_opt_in_default_and_daily_boundaries_restart_and_group_scope(self):
        s = self.store
        self.assertEqual(s.checkin(A,USER,self.now)[0], "disabled")
        s.set(A,"enabled",True)
        s.set(B,"enabled",True)
        s.set(A,"daily",9)
        self.assertEqual(s.checkin(A,USER,self.now), ("awarded",9,9,"2027-01-01"))
        with sqlite3.connect(self.path) as reopened:
            reopened.row_factory = sqlite3.Row
            after = PointsStore(reopened)
            self.assertEqual(after.checkin(A,USER,self.now+30)[:3], ("duplicate",0,9))
            self.assertEqual(after.checkin(B,USER,self.now)[:3], ("awarded",5,5))
            self.assertEqual(after.checkin(A,USER,self.now+60), ("awarded",9,18,"2027-01-02"))
            after.set(A,"enabled",False)
            self.assertEqual(after.checkin(A,USER,self.now+86400)[0],"disabled")
            self.assertEqual(after.balance(A,USER),18)

    def test_random_range_inclusive_and_actual_ledger_no_reroll(self):
        s = self.store
        s.set(A, "enabled", True)
        s.set(A, "daily", 9)
        s.set_random(A, 1, 10)
        self.assertEqual(s.settings(A)["daily"], 9)
        with patch("adkiller.points_store.secrets.randbelow", side_effect=[0,9]) as draw:
            self.assertEqual(s.checkin(A, USER, self.now)[:3], ("awarded",1,1))
            self.assertEqual(s.checkin(A, USER, self.now)[:3], ("duplicate",0,1))
            self.assertEqual(s.checkin(A, USER+1, self.now)[:3], ("awarded",10,10))
            self.assertEqual(draw.call_count,2)
            draw.assert_called_with(10)
        for low, high in ((0,10),(10,1),(1,101),(True,10),(1,2.5)):
            with self.assertRaises(ValueError):
                s.set_random(A,low,high)
        self.assertEqual(s.settings(A)["random_max"],10)
        s.set_random(A,7,7)
        self.assertEqual(s.checkin(A,USER+2,self.now)[:3],("awarded",7,7))
        self.assertEqual(s.checkin(A,USER,self.now)[:3],("duplicate",0,1))
        with sqlite3.connect(self.path) as reopened:
            reopened.row_factory = sqlite3.Row
            other = PointsStore(reopened)
            self.assertEqual(other.settings(A)["reward_mode"],"random")
            self.assertEqual(other.history(A,USER)[0]["amount"],1)
            self.assertEqual(other.checkin(A,USER,self.now+60)[:3],("awarded",7,8))
            other.set(A,"daily",9)
            self.assertEqual(other.settings(A)["reward_mode"],"fixed")
            self.assertEqual(other.checkin(A,USER,self.now+86400+60)[:3],("awarded",9,17))
            self.assertEqual(other.settings(B)["reward_mode"],"fixed")

    def test_random_concurrent_checkin_only_draws_once(self):
        self.store.set(A,"enabled",True)
        self.store.set_random(A,1,10)
        def run(_):
            conn = sqlite3.connect(self.path,timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                return PointsStore(conn).checkin(A,USER,self.now)
            finally:
                conn.close()
        with patch("adkiller.points_store.secrets.randbelow", return_value=6) as draw:
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(run,range(12)))
            self.assertEqual(draw.call_count,1)
        self.assertEqual(sum(row[0]=="awarded" for row in results),1)
        self.assertEqual(self.store.balance(A,USER),7)
        self.assertEqual(len(self.store.history(A,USER)),1)

    def test_upgrade_old_points_settings_retains_existing_fixed_reward_and_ledger(self):
        self.store.set(A,"enabled",True)
        self.store.set(A,"daily",17)
        self.store.set(A,"zone",0)
        self.store.checkin(A,USER,self.now)
        # Exact old schema, including existing stored settings and ledger.
        self.conn.executescript("""
        ALTER TABLE ce_points_settings RENAME TO new_settings;
        CREATE TABLE ce_points_settings(
          chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
          daily INTEGER NOT NULL DEFAULT 5 CHECK(daily BETWEEN 1 AND 100),
          zone INTEGER NOT NULL DEFAULT 480 CHECK(zone BETWEEN -720 AND 840)
        );
        INSERT INTO ce_points_settings SELECT chat_id,enabled,daily,zone FROM new_settings;
        DROP TABLE new_settings;
        """)
        migrated = PointsStore(self.conn)
        self.assertEqual(migrated.settings(A), dict(enabled=True,daily=17,zone=0,
                         reward_mode="fixed",random_min=1,random_max=10))
        self.assertEqual(migrated.checkin(A,USER,self.now)[:3],("duplicate",0,17))
        self.assertEqual(migrated.checkin(A,USER+1,self.now)[:3],("awarded",17,17))
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    def test_time_zone_change_no_double_earning_in_same_new_local_day(self):
        s = self.store
        s.set(A,"enabled",True)
        s.checkin(A, USER, self.now)
        s.set(A,"zone",0)
        self.assertEqual(s.checkin(A,USER,self.now+1800)[0],"duplicate")
        s.set(A,"zone",840)
        # Previous check-in during this new zone's Jan 2 still counts.
        self.assertEqual(s.checkin(A,USER,self.now+1800)[0],"duplicate")
        for inval in ("+14:01","-12:01","08:00","+00:60","UTC+08:00"):
            with self.assertRaises(ValueError):
                parse_zone(inval)
        self.assertEqual(parse_zone("-05:30"),-330)

    def test_claim_dedup_transaction_approval_and_closed_task(self):
        s = self.store
        s.set(A,"enabled",True)
        s.set(B,"enabled",True)
        t = s.add_task(A,"写文档","请出示链接",12,ADMIN,self.now)
        self.assertEqual(s.request(A,t,USER,self.now),"submitted")
        self.assertEqual(s.request(A,t,USER,self.now),"pending")
        self.assertEqual(s.request(B,t,USER,self.now),"closed")
        self.assertEqual(s.balance(A,USER),0)
        c = s.pending(A)[0]["id"]
        self.assertEqual(s.decide(B,c,ADMIN,True,self.now),"unavailable")
        self.assertEqual(s.decide(A,c,USER,True,self.now),"self")
        self.assertTrue(s.close_task(A,t))
        self.assertEqual(s.request(A,t,801,self.now),"closed")
        s.set(A,"enabled",False)
        self.assertEqual(s.decide(A,c,ADMIN,True,self.now),"disabled")
        s.set(A,"enabled",True)
        self.assertEqual(s.decide(A,c,ADMIN,True,self.now),"approved")
        self.assertEqual(s.decide(A,c,ADMIN,True,self.now),"unavailable")
        self.assertEqual(s.balance(A,USER),12)
        self.assertEqual(s.history(A,USER)[0]["title"],"写文档")
        self.assertEqual(s.recent(A)[0]["approved_by"],ADMIN)
        self.assertEqual(s.balance(B,USER),0)

    def test_ranking_opt_in_only_random_alias_withdraw_and_leave(self):
        s = self.store
        s.set(A,"enabled",True)
        s.set(B,"enabled",True)
        s.checkin(A,USER,self.now)
        s.checkin(A,701,self.now)
        self.assertFalse(s.leaderboard(A))
        alias = s.opt_in(A,USER)
        self.assertRegex(alias,r"^[A-F0-9]{8}$")
        self.assertEqual(alias,s.opt_in(A,USER))
        self.assertEqual([r["alias"] for r in s.leaderboard(A)],[alias])
        self.assertFalse(s.leaderboard(B))
        s.opt_out(A,USER)
        self.assertFalse(s.leaderboard(A))
        self.assertEqual(s.balance(A,USER),5)
        s.opt_in(A,USER)
        t = s.add_task(A,"任务","证明",1,ADMIN,self.now)
        s.request(A,t,USER,self.now)
        s.leave(A,USER,self.now+5)
        self.assertFalse(s.leaderboard(A))
        self.assertEqual(s.pending_count(A),0)
        self.assertEqual(s.user_claims(A,USER)[0]["state"],"rejected")
        self.assertEqual(s.balance(A,USER),5)

    def test_concurrent_checkin_and_approval_across_sqlite_connections(self):
        self.store.set(A,"enabled",True)
        t = self.store.add_task(A,"任务","证明",11,ADMIN,self.now)
        self.store.request(A,t,USER,self.now)
        claim = self.store.pending(A)[0]["id"]

        def run(i):
            conn = sqlite3.connect(self.path,timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                s = PointsStore(conn)
                return s.checkin(A,USER,self.now)[0],s.decide(A,claim,ADMIN+i,True,self.now)
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(run,range(5)))
        self.assertEqual(sum(first=="awarded" for first,_ in results),1)
        self.assertEqual(sum(second=="approved" for _,second in results),1)
        self.assertEqual(self.store.balance(A,USER),16)
        self.assertEqual(len(self.store.history(A,USER)),2)

    def test_legacy_db_migration_preserves_existing_group(self):
        path = str(Path(self.tmp.name)/"legacy.db")
        legacy = Storage(path)
        self.addCleanup(legacy.conn.close)
        from adkiller.storage import GroupSettings
        legacy.save_group(GroupSettings(A,chat_title="原群"))
        PointsStore(legacy.conn).set(A,"enabled",True)
        self.assertEqual(legacy.get_group(A).chat_title,"原群")
        self.assertTrue(PointsStore(legacy.conn).settings(A)["enabled"])


class PointsHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.chat = NS(id=A,type="supergroup",title="测试群")
        self.other = NS(id=B,type="supergroup",title="其他群")
        self.admin = NS(id=ADMIN,is_bot=False,full_name="Admin")
        self.user = NS(id=USER,is_bot=False,full_name="Member")
        self.dm = NS(id=ADMIN,type="private")
        self.ids = count(100)
        self.engine = NS(
            storage=NS(conn=self.db,has_group=lambda cid: cid in (A,B)),
            ops_v22=NS(store=OpsStore(self.db)),
            is_group_allowed=lambda cid: cid in (A,B),
            mark_command_handled=lambda *a: None,
            get_group_settings=lambda cid: NS(chat_title="群"),
        )
        self.engine.ops_v22.store.set_rollout("community","public")
        self.ext = CommunityExtensions(self.engine)
        self.engine.community_extensions = self.ext
        self.store = self.ext.points.store
        self.permission = {ADMIN:"administrator",OTHER_ADMIN:"administrator",USER:"member",800:"left",900:"restricted"}
        self.bot = NS(
            get_chat_member=AsyncMock(side_effect=self.member),
            send_message=AsyncMock(side_effect=lambda *a,**k:NS(message_id=next(self.ids))),
        )
        self.ctx = NS(application=NS(bot_data={"engine":self.engine}),bot=self.bot)

    async def member(self,cid,uid):
        status = self.permission.get(uid,"member")
        if cid == B and status=="administrator":
            status = "member"
        return NS(status=status,user=NS(id=uid,is_bot=False),is_member=True,can_restrict_members=True)

    def message(self,chat,**options):
        return NS(chat=chat,message_id=next(self.ids),reply_text=AsyncMock(side_effect=lambda *a,**k:NS(message_id=next(self.ids))),**options)

    async def click(self,chat,user,data):
        self.assertRegex(data,COMMUNITY_EXTENSION_PATTERN)
        q = NS(message=self.message(chat),from_user=user,data=data,answer=AsyncMock(),edit_message_text=AsyncMock())
        await community_extension_callback(NS(callback_query=q),self.ctx)
        return q

    async def input(self,field,text,*,actor=None):
        await self.click(self.dm,self.admin,f"ce:in:{A}:{field}:0")
        draft = self.ext.pending[(ADMIN,ADMIN)]
        actor = actor or self.admin
        msg = self.message(self.dm,text=text,reply_to_message=NS(message_id=draft.prompt))
        matched = await self.ext.receive(NS(message=msg,effective_user=actor),self.ctx)
        return matched,msg

    async def test_admin_menu_toggle_and_member_entrypoint_private_checkin(self):
        text,buttons = self.ext.member_menu(A)
        self.assertIsNone(buttons)
        await self.click(self.chat,self.admin,f"ce:admin:{A}")
        btns = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        points = next(row[0] for row in btns if "签到" in row[0].text)
        q = await self.click(self.dm,self.admin,points.callback_data)
        self.assertIn("签到",q.edit_message_text.await_args.args[0])
        await self.click(self.dm,self.admin,f"ce:pa:{A}:on")
        m = self.message(self.chat)
        await cmd_community(NS(message=m,effective_user=self.user),self.ctx)
        menu = m.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertTrue(any("签到" in row[0].text for row in menu))
        q = await self.click(self.chat,self.user,"ce:pm:sign")
        self.assertIn("签到成功",q.answer.await_args.args[0])
        self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        q.edit_message_text.assert_not_awaited()
        q2 = await self.click(self.chat,self.user,"ce:pm:sign")
        self.assertIn("不重复",q2.answer.await_args.args[0])
        self.assertEqual(self.store.balance(A,USER),5)
        await self.click(self.dm,self.admin,f"ce:pa:{A}:off")
        q = await self.click(self.chat,self.user,"ce:pm:sign")
        self.assertIn("暂停",q.answer.await_args.args[0])
        self.assertEqual(self.store.balance(A,USER),5)

    async def test_input_confirmation_and_invalid_permissions(self):
        matched,msg = await self.input("points_daily","0")
        self.assertTrue(matched)
        self.assertIn("未能保存",msg.reply_text.await_args.args[0])
        self.assertEqual(self.store.settings(A)["daily"],5)
        matched,msg = await self.input("points_daily","7")
        self.assertTrue(matched)
        self.assertIn("已保存",msg.reply_text.await_args.args[0])
        self.assertEqual(self.store.settings(A)["daily"],7)
        matched,msg = await self.input("points_zone","+09:00")
        self.assertIn("UTC+09:00",msg.reply_text.await_args.args[0])
        # Cross-group forged private click cannot write; a group callback also cannot change settings.
        for ctx,user,cb in [(self.dm,self.admin,f"ce:pa:{B}:on"),(self.chat,self.admin,f"ce:pa:{A}:on"),
                            (NS(id=USER,type="private"),self.user,f"ce:pa:{A}:on")]:
            q = await self.click(ctx,user,cb)
            self.assertTrue(q.answer.await_args.kwargs.get("show_alert"))
        self.assertFalse(self.store.settings(A)["enabled"])
        self.assertFalse(self.store.settings(B)["enabled"])
        matched,_=await self.input("points_daily","99",actor=self.user)
        self.assertFalse(matched)
        self.assertEqual(self.store.settings(A)["daily"],7)

    async def test_random_admin_input_member_display_and_actual_award(self):
        await self.click(self.dm,self.admin,f"ce:pa:{A}:on")
        q = await self.click(self.dm,self.admin,f"ce:pa:{A}:home")
        self.assertIn("固定 +5",q.edit_message_text.await_args.args[0])
        buttons = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertTrue(any(b.callback_data==f"ce:in:{A}:points_random:0" for row in buttons for b in row))
        for invalid in ("0-10","10-1","1-101","1.5-10","1-10-20","foo"):
            matched,msg = await self.input("points_random",invalid)
            self.assertTrue(matched)
            self.assertIn("未能保存",msg.reply_text.await_args.args[0])
            self.assertEqual(self.store.settings(A)["reward_mode"],"fixed")
        matched,msg = await self.input("points_random","1 - 10")
        self.assertTrue(matched)
        self.assertIn("已保存：随机 1～10",msg.reply_text.await_args.args[0])
        self.assertIn("随机 +1～10",msg.reply_text.await_args.args[0])
        q=await self.click(self.chat,self.user,"ce:pm:home")
        self.assertIn("随机 +1～10",q.edit_message_text.await_args.args[0])
        with patch("adkiller.points_store.secrets.randbelow",return_value=7) as draw:
            q=await self.click(self.chat,self.user,"ce:pm:sign")
            self.assertIn("+8 分",q.answer.await_args.args[0])
            q=await self.click(self.chat,self.user,"ce:pm:sign")
            self.assertIn("不重复",q.answer.await_args.args[0])
            self.assertEqual(draw.call_count,1)
        self.assertEqual(self.store.balance(A,USER),8)
        q=await self.click(self.chat,self.user,"ce:pm:history")
        self.assertIn("+8 分",q.answer.await_args.args[0])
        self.assertFalse((await self.input("points_random","1-100",actor=self.user))[0])
        self.assertEqual(self.store.settings(A)["random_max"],10)
        matched,msg=await self.input("points_daily","4")
        self.assertTrue(matched)
        self.assertIn("固定 4",msg.reply_text.await_args.args[0])
        self.assertEqual(self.store.settings(A)["reward_mode"],"fixed")
        self.assertEqual(self.store.balance(A,USER),8)

    async def test_task_approval_rechecks_membership_and_admin_deduped(self):
        await self.click(self.dm,self.admin,f"ce:pa:{A}:on")
        ok,msg=await self.input("points_task","帮助整理资源\n20\n请联系群管理员提供整理凭据。")
        self.assertTrue(ok)
        self.assertIn("任务 #",msg.reply_text.await_args.args[0])
        t=self.store.tasks(A)[0]["id"]
        q=await self.click(self.chat,self.user,f"ce:pm:request:{t}")
        self.assertIn("等待",q.answer.await_args.args[0])
        cid=self.store.pending(A)[0]["id"]
        self.assertEqual(self.store.balance(A,USER),0)
        q=await self.click(self.dm,self.admin,f"ce:pa:{A}:approveask:{cid}")
        self.assertIn("确定",q.edit_message_text.await_args.args[0])
        self.permission[USER]="left"
        q=await self.click(self.dm,self.admin,f"ce:pa:{A}:approve:{cid}")
        self.assertIn("未发放",q.answer.await_args.args[0])
        self.permission[USER]="member"
        self.permission[ADMIN]="member"
        q=await self.click(self.dm,self.admin,f"ce:pa:{A}:approve:{cid}")
        self.assertIn("管理员",q.answer.await_args.args[0])
        self.permission[ADMIN]="administrator"
        await asyncio.gather(*(self.click(self.dm,self.admin,f"ce:pa:{A}:approve:{cid}") for _ in range(4)))
        self.assertEqual(self.store.balance(A,USER),20)
        self.assertEqual(len(self.store.history(A,USER)),1)
        self.assertEqual(self.store.pending_count(A),0)
        q=await self.click(self.chat,self.user,"ce:pm:claims")
        self.assertIn("已通过",q.answer.await_args.args[0])
        q.edit_message_text.assert_not_awaited()

    async def test_member_restricted_bot_cross_group_and_disabled_pilot(self):
        self.store.set(A,"enabled",True)
        for uid,is_bot in ((800,False),(900,False),(555,True)):
            q=await self.click(self.chat,NS(id=uid,is_bot=is_bot),"ce:pm:sign")
            self.assertIn("真实本群成员",q.answer.await_args.args[0])
            self.assertEqual(self.store.balance(A,uid),0)
        self.engine.ops_v22.store.set_rollout("community","off")
        q=await self.click(self.chat,self.user,"ce:pm:sign")
        self.assertIn("未开放",q.answer.await_args.args[0])
        self.assertEqual(self.store.balance(A,USER),0)
        self.engine.ops_v22.store.set_rollout("community","public")
        self.bot.get_chat_member.side_effect=TimedOut()
        q=await self.click(self.chat,self.user,"ce:pm:sign")
        self.assertIn("真实本群成员",q.answer.await_args.args[0])
        self.assertEqual(self.store.balance(A,USER),0)

    async def test_opt_in_privacy_retract_while_paused_and_ranking_only_alert(self):
        self.store.set(A,"enabled",True)
        await self.click(self.chat,self.user,"ce:pm:sign")
        q=await self.click(self.chat,self.user,"ce:pm:show")
        alias=self.store.alias(A,USER)
        self.assertIn(alias,q.answer.await_args.args[0])
        q=await self.click(self.chat,self.admin,"ce:pm:rank")
        self.assertIn(alias,q.answer.await_args.args[0])
        self.assertNotIn(str(USER),q.answer.await_args.args[0])
        q.edit_message_text.assert_not_awaited()
        self.store.set(A,"enabled",False)
        q=await self.click(self.chat,self.user,"ce:pm:hide")
        self.assertIn("已退出",q.answer.await_args.args[0])
        self.assertIsNone(self.store.alias(A,USER))
        self.assertEqual(self.store.balance(A,USER),5)
        # No proactive push for check-in, request, approval or leaderboard.
        self.bot.send_message.assert_not_awaited()


if __name__=="__main__":
    unittest.main()
