"""Synthetic Telegram service updates, real SQLite and production callback graph."""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import Chat, Message, Update, User
from telegram.error import Forbidden
from telegram.ext import ApplicationHandlerStop

from adkiller.config import AppConfig
from adkiller.group_migration import GroupMigrations, MigrationBlocked, observe_migration, handle_migration_callback
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.panel import build_start_dashboard
from adkiller.storage import Storage

OLD, NEW, OTHER, OWNER, BUYER = -1005, -1001005, -1009999, 91, 92


class GroupMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Storage(self.tmp.name + "/data.db")
        self.addCleanup(self.db.close)
        self.cfg = AppConfig(telegram_bot_token="1:test", owner_ids={OWNER}, allowed_group_ids={OLD,OTHER})
        self.llm = UniversalAIClient("", "", "")
        self.engine = GuardEngine(self.cfg, self.db, self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.addAsyncCleanup(self.llm.close)
        self.app = build_application(self.engine, "1:test")
        self.service = self.engine.group_migrations
        self.owner = User(OWNER, "Owner", False)
        self.old = Chat(OLD, "group", title="旧群")
        self.new = Chat(NEW, "supergroup", title="超级群")
        self.bot = NS(id=1, get_chat=AsyncMock(return_value=self.new),
            get_chat_member=AsyncMock(return_value=NS(status="administrator",can_delete_messages=True,can_restrict_members=True)),
            send_message=AsyncMock(return_value=NS(message_id=100)), leave_chat=AsyncMock(return_value=True),
            delete_message=AsyncMock(), ban_chat_member=AsyncMock(), restrict_chat_member=AsyncMock(),
            edit_message_text=AsyncMock(), pin_chat_message=AsyncMock(), unpin_chat_message=AsyncMock())
        self.ctx = NS(application=self.app, bot=self.bot)
        gs = self.engine.get_group_settings(OLD, "旧群")
        gs.spam_score=85
        gs.log_chat_id=OWNER
        gs.antiraid_until=time.time()+3600
        gs.first_message_only=False
        gs.layered_review_limit=5
        self.db.save_group(gs)
        self.engine.get_group_settings(OTHER,"其他群")

    def update(self, side="old", *, stamp=None, uid=1000, source=OLD, target=NEW):
        date=datetime.fromtimestamp(time.time() if stamp is None else stamp,timezone.utc)
        if side=="old":
            msg=Message(uid,date,Chat(source,"group",title="旧群"),from_user=self.owner,migrate_to_chat_id=target)
        else:
            msg=Message(uid,date,Chat(target,"supergroup",title="新群"),from_user=self.owner,migrate_from_chat_id=source)
        return Update(uid, message=msg)

    async def stage(self, side="old"):
        event=self.update(side)
        handler=self.app.handlers[-3][0]
        self.assertTrue(handler.check_update(event))
        with self.assertRaises(ApplicationHandlerStop):
            await handler.callback(event,self.ctx)
        row=self.service.binding(OLD)
        self.assertIsNotNone(row)
        return row

    async def click(self, data, *, uid=OWNER, cid=OWNER, chat_type="private"):
        user=User(uid,"Owner",False)
        q=NS(data=data,from_user=user,message=NS(chat=Chat(cid,chat_type)),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_migration_callback(NS(callback_query=q),self.ctx)
        return q

    def sql(self, sql, values=()):
        with self.db.conn:
            return self.db.conn.execute(sql,values)

    def rows(self, table, cid, col="chat_id"):
        return [dict(r) for r in self.db.conn.execute(f'SELECT * FROM "{table}" WHERE "{col}"=?',(cid,))]

    def preview(self, row):
        data=self.service.preview(row["token"],OWNER)
        self.assertEqual(data[2],[])
        self.assertTrue(data[3])
        return data[3]

    def seed(self):
        self.db.module_roles.set_enabled(OLD,True)
        self.db.module_roles.set_role(OLD,BUYER,"shop",True)
        self.sql("INSERT INTO trusted_users VALUES(?,?,?,?)",(OLD,BUYER,"可信",time.time()))
        self.sql("INSERT INTO user_stats(chat_id,user_id,clean_count,first_seen_at,first_message_reviewed,first_message_id,first_review_status) VALUES(?,?,?,?,?,?,?)",
                 (OLD,BUYER,16,time.time(),1,51,"done"))
        self.sql("INSERT INTO layered_review_slots(chat_id,user_id,message_id) VALUES(?,?,?)",(OLD,BUYER,51))
        self.sql("INSERT INTO daily_metrics(day,chat_id,bans) VALUES('2026-12-28',?,5)",(OLD,))
        self.sql("INSERT INTO ai_budget_limits VALUES(?,?,?)",(OLD,123,45600))
        self.sql("INSERT INTO ai_attempt_daily(day,chat_id,requests,charged_tokens) VALUES('2026-12-28',?,9,300)",(OLD,))
        self.sql("INSERT INTO community_flags VALUES(?,?,?)",(OLD,"shop",1))
        self.sql("INSERT INTO community_products(id,chat_id,name,price,url) VALUES(123,?,'卡','免费','')",(OLD,))
        self.sql("INSERT INTO shop_skus(id,product_id,label,kind,stock) VALUES(123,123,'默认','code',4)")
        self.sql("""INSERT INTO shop_orders(id,chat_id,user_id,product_id,sku_id,product,variant,kind,state,created_at,request_token)
            VALUES(123,?,?,123,123,'卡','默认','code','pending',1,'test-request')""",(OLD,BUYER))
        self.sql("INSERT INTO shop_codes(id,chat_id,sku_id,code,order_id) VALUES(123,?,123,'SECRET-KEEP',123)",(OLD,))
        self.sql("INSERT INTO shop_order_events(order_id,actor_id,action,at) VALUES(123,?,'领取',1)",(BUYER,))
        self.sql("INSERT INTO shop_jobs(id,chat_id,user_id,kind,subject_id,status,touched_at) VALUES(123,?,?,'code',123,'queued',1)",(OLD,BUYER))
        self.sql("INSERT INTO shop_stock_alerts(chat_id,sku_id,user_id,state) VALUES(?,123,?,'active')",(OLD,BUYER))
        self.sql("INSERT INTO ce_events(id,chat_id,title,details,starts_at,timezone,capacity,wait_seconds,remind_seconds,created_by) VALUES(123,?,'活动','内容',9999999999,'UTC',1,0,0,?)",(OLD,OWNER))
        self.sql("INSERT INTO ce_event_users(event_id,user_id,state) VALUES(123,?,'going')",(BUYER,))
        self.sql("INSERT INTO ce_points_settings(chat_id,enabled,daily,zone) VALUES(?,1,20,480)",(OLD,))
        self.sql("INSERT INTO ce_points_ledger(chat_id,user_id,kind,source,amount,created_at) VALUES(?,?,'checkin','2026-12-28',20,1)",(OLD,BUYER))
        self.sql("INSERT INTO ce_points_visibility(chat_id,user_id,alias) VALUES(?,?,'匿名1')",(OLD,BUYER))
        self.sql("INSERT INTO community_raffles(id,chat_id,message_id,thread_id,prize,closes_at,winner_count,status) VALUES(123,?,444,22,'奖品',9999999999,1,'open')",(OLD,))
        self.sql("INSERT INTO community_raffle_entries VALUES(123,?,'Member')",(BUYER,))
        self.sql("INSERT INTO community_raffles(id,chat_id,message_id,prize,closes_at,winner_count,status,winners) VALUES(124,?,445,'已开奖',1,1,'drawn',?)",(OLD,json.dumps([[BUYER,"Member"]])))
        self.sql("INSERT INTO v22_raffle_publication(raffle_id,chat_id,dm_requested) VALUES(124,?,1)",(OLD,))
        self.sql("INSERT INTO ce_announcements(chat_id,thread_id,content,send_at,deadline,unpin_at,timezone,created_by,state,message_id,pinned) VALUES(?,22,'旧公告',2,3,4,'UTC',?,'posted',55,1)",(OLD,OWNER))
        self.sql("INSERT INTO ce_announcements(chat_id,thread_id,content,send_at,deadline,unpin_at,timezone,created_by,state) VALUES(?,22,'旧计划',9999999999,9999999999,0,'UTC',?,'queued')",(OLD,OWNER))
        self.sql("INSERT INTO pending_deletes VALUES(?,?,?)",(OLD,444,time.time()+1000))
        self.sql("INSERT INTO pending_captchas(chat_id,user_id,answer_key,message_id,expires_at) VALUES(?,?,?,?,?)",(OLD,BUYER,"a",444,time.time()+1000))
        self.sql("INSERT INTO wb_penalty VALUES(?,?,?,0,'旧处罚','old-token',1)",(OLD,BUYER,"ban"))
        self.sql("INSERT INTO sample_action_receipts VALUES(?,?,?,?,?,?,?)",(OLD,444,OWNER,12,90,"旧凭据",1))
        self.sql("INSERT INTO appeal_routes(chat_id,primary_id,backup_id,reminder_minutes) VALUES(?,?,?,60)",(OLD,OWNER,BUYER))
        self.sql("INSERT INTO ops_group_rollouts VALUES('community',?,1,0)",(OLD,))

    async def test_real_handler_and_private_confirmation_moves_data(self):
        self.seed()
        row = await self.stage("new")
        self.assertTrue(self.service.held(OLD) and self.service.held(NEW))
        self.assertFalse(self.engine.is_group_allowed(OLD))
        self.assertFalse(self.engine.is_group_allowed(NEW))
        self.assertTrue(self.engine.is_group_allowed(OTHER))
        self.bot.send_message.assert_awaited_once()
        _,dash=build_start_dashboard(self.engine,OWNER)
        self.assertIn("mg:list",[b.callback_data for buttons in dash.inline_keyboard for b in buttons])
        q=await self.click("mg:view:"+row["token"])
        text=q.edit_message_text.await_args.args[0]
        self.assertNotIn("SECRET-KEEP",text)
        btn=q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertTrue(btn.callback_data.startswith("mg:ok:"))
        ok=await self.click(btn.callback_data)
        self.assertIn("迁移已提交成功",ok.answer.await_args.args[0])
        self.assertEqual(self.service.binding(OLD)["state"],"done")
        self.assertTrue(self.engine.is_group_allowed(NEW))
        self.assertFalse(self.engine.is_group_allowed(OLD))
        self.assertEqual(self.cfg.allowed_group_ids,{OLD,OTHER})  # immutable config aliases
        gs=self.engine.get_group_settings(NEW)
        self.assertEqual((gs.spam_score,gs.layered_review_limit,gs.chat_title),(85,5,"超级群"))
        self.assertEqual((gs.log_chat_id,gs.antiraid_until),(None,0))
        self.assertEqual(self.rows("trusted_users",NEW)[0]["user_id"],BUYER)
        self.assertTrue(self.db.module_roles.enabled(NEW))
        self.assertEqual(self.db.module_roles.modules(NEW,BUYER),{"shop"})
        self.assertFalse(self.db.module_roles.enabled(OLD))
        stats=self.rows("user_stats",NEW)[0]
        self.assertEqual(stats["clean_count"],16)
        self.assertIsNone(stats["first_message_id"])
        self.assertEqual(stats["first_message_reviewed"],0)
        self.assertEqual(self.rows("layered_review_slots",NEW),[])
        self.assertEqual(len(self.rows("layered_review_slots",OLD)),1)
        self.assertEqual(self.rows("shop_orders",NEW)[0]["state"],"retry")
        self.assertEqual(self.rows("shop_codes",NEW)[0]["code"],"SECRET-KEEP")
        self.assertEqual(self.rows("shop_jobs",NEW)[0]["status"],"failed")
        self.assertEqual(self.rows("shop_stock_alerts",NEW)[0]["state"],"cancelled")
        self.assertEqual(self.rows("ce_points_ledger",NEW)[0]["amount"],20)
        self.assertEqual(self.rows("ai_budget_limits",NEW)[0]["max_requests"],123)
        self.assertEqual(self.rows("ai_attempt_daily",NEW)[0]["requests"],9)
        self.assertEqual(self.rows("daily_metrics",NEW)[0]["bans"],5)
        self.assertEqual(self.rows("ops_group_rollouts",NEW)[0]["admitted"],1)
        self.assertEqual(self.rows("ce_events",NEW)[0]["id"],123)
        self.assertEqual(self.db.conn.execute("SELECT user_id FROM ce_event_users WHERE event_id=123").fetchone()[0],BUYER)
        self.assertEqual(self.rows("ce_announcements",NEW)[1]["state"],"cancelled")
        self.assertTrue(all(r["message_id"] is None and r["thread_id"] is None for r in self.rows("ce_announcements",NEW)))
        self.assertEqual(self.rows("community_raffles",NEW)[0]["status"],"cancelled")
        self.assertEqual(self.db.conn.execute("SELECT user_id FROM community_raffle_entries WHERE raffle_id=123").fetchone()[0],BUYER)
        self.assertEqual(json.loads(self.rows("community_raffles",NEW)[1]["winners"]),[[BUYER,"Member"]])
        self.assertTrue(all(r["message_id"] is None and r["thread_id"] is None and r["announced"] for r in self.rows("community_raffles",NEW)))
        self.assertEqual(self.rows("sample_action_receipts",NEW),[])
        self.assertEqual(len(self.rows("sample_action_receipts",OLD)),1)
        self.assertEqual(len(self.rows("wb_penalty",OLD)),1)
        self.assertEqual(self.rows("pending_deletes",OLD),[])
        self.assertEqual(self.rows("pending_captchas",OLD),[])
        self.assertEqual(self.rows("appeal_routes",NEW)[0]["primary_id"],None)
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.assertGreater(self.db.conn.execute("SELECT COUNT(*) FROM group_migration_archive").fetchone()[0],0)
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_world_group_settings_migrate_without_retargeting_global_players(self):
        ws=self.engine.games.worlds.store
        ws.configure(OLD,"lobby",True);ws.configure(OLD,"farm",True)
        ws.configure(OLD,"chess",False)
        ws.action("farm",BUYER,{"type":"join","role":"farm","revision":0},time.time())
        for kind in ("parking","charging"):
            ws.configure(OLD,kind,True)
            ws.action(kind,BUYER,{"type":"join","revision":0},time.time())
        parked_before={t:dict(self.db.conn.execute(f"SELECT * FROM {t} WHERE uid=?",(BUYER,)).fetchone()) for t in ("pk_player","ch_player")}
        self.engine.ops_v22.store.set_rollout("worlds","pilot")
        self.engine.ops_v22.store.set_group_flag(OLD,"worlds","admitted",True)
        before=dict(self.db.conn.execute("SELECT * FROM wf_player WHERE uid=?",(BUYER,)).fetchone())
        row=await self.stage();nonce=self.preview(row)
        await self.service.confirm(self.bot,nonce,OWNER)
        self.assertFalse(self.engine.games.allowed_group(OLD))
        self.assertEqual(self.rows("world_group_settings",OLD),[])
        self.assertEqual(ws.settings(NEW),(True,set(ws.worlds)-{"chess"}))
        self.assertTrue(self.engine.ops_v22.store.enabled(NEW,"worlds"))
        self.assertEqual(dict(self.db.conn.execute("SELECT * FROM wf_player WHERE uid=?",(BUYER,)).fetchone()),before)
        for t,expected in parked_before.items():
            self.assertEqual(dict(self.db.conn.execute(f"SELECT * FROM {t} WHERE uid=?",(BUYER,)).fetchone()),expected)

    async def test_attendance_codes_are_source_bound_and_history_survives_move(self):
        s = self.engine.community_extensions.store
        now = int(time.time())
        s.set(OLD, "events", True)
        event = s.add_event(OLD, "活动签到", "", now+900, "+08:00", 3, 300, 0, OWNER, now)
        s.setup_attendance(OLD, event, 30, 120, now)
        for user in (BUYER, OWNER):
            s.rsvp(OLD, event, user, "join", now)
        status, checked = s.issue_attendance(OLD, event, BUYER, now)
        self.assertEqual(status, "issued")
        self.assertEqual(s.redeem_attendance(OLD,event,BUYER,checked,OWNER,now),"ok")
        status, old_code = s.issue_attendance(OLD, event, OWNER, now)
        self.assertEqual(status, "issued")
        row = await self.stage()
        self.assertEqual(s.issue_attendance(OLD,event,OWNER,now+31),("closed",None))
        self.assertEqual(s.redeem_attendance(OLD,event,OWNER,old_code,OWNER,now),"closed")
        nonce = self.preview(row)
        await self.service.confirm(self.bot,nonce,OWNER)
        self.assertIsNone(s.attendance(OLD,event))
        self.assertIsNotNone(s.attendance(NEW,event))
        self.assertEqual(s.attendance_entry(event,BUYER)["state"],"checked")
        self.assertEqual(s.attendance_entry(event,OWNER)["state"],"revoked")
        self.assertEqual(s.attendance_entry(event,OWNER)["code_digest"],"")
        self.assertEqual(s.redeem_attendance(NEW,event,OWNER,old_code,OWNER,now),"invalid")
        status, new_code = s.issue_attendance(NEW,event,OWNER,now+1)
        self.assertEqual(status,"issued")
        self.assertEqual(s.redeem_attendance(NEW,event,OWNER,new_code,OWNER,now+1),"ok")
        self.assertEqual(s.attendance_counts(event), {"checked":2})
        self.assertEqual(s.issue_attendance(NEW,event,BUYER,now+1),("checked",None))
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    async def test_duplicate_events_restart_and_replay_idempotence(self):
        row=await self.stage()
        event=self.update("new",uid=2000)
        with self.assertRaises(ApplicationHandlerStop):
            await observe_migration(event,self.ctx)
        self.bot.send_message.assert_awaited_once()
        restored=GroupMigrations(self.engine)
        self.assertTrue(restored.held(OLD) and restored.held(NEW))
        self.assertEqual(restored.binding(OLD)["token"],row["token"])
        nonce=self.preview(row)
        await self.service.confirm(self.bot,nonce,OWNER)
        with self.assertRaises(MigrationBlocked):
            await self.service.confirm(self.bot,nonce,OWNER)
        self.assertEqual(len(self.rows("group_settings",NEW)),1)
        new_service=GroupMigrations(self.engine)
        self.assertTrue(new_service.allowed(NEW,{OLD}))
        self.assertFalse(new_service.allowed(OLD,{OLD}))
        self.assertFalse(new_service.allowed(NEW,{OTHER}))
        self.assertTrue(new_service.allowed(NEW,{NEW}))

    async def test_untrusted_messages_and_unknown_source_and_stale_event(self):
        plain=Update(50,message=Message(50,datetime.now(timezone.utc),self.new,from_user=self.owner,text=f"{OLD} {NEW}"))
        self.assertFalse(self.app.handlers[-3][0].check_update(plain))
        for event in (plain,self.update("new",source=-777),self.update(stamp=time.time()-90000)):
            self.assertEqual(self.service.record(event),(None,False))
        self.assertIsNone(self.service.binding(OLD))
        self.assertFalse(self.engine.is_group_allowed(NEW))

    async def test_existing_target_and_unknown_tables_are_blockers(self):
        self.engine.get_group_settings(NEW,"目标已有设置")
        row=await self.stage()
        preview=self.service.preview(row["token"],OWNER)
        self.assertTrue(any("目标已有 group_settings" in r for r in preview[2]))
        self.assertIsNone(preview[3])
        self.sql("DELETE FROM group_settings WHERE chat_id=?",(NEW,))
        self.sql("CREATE TABLE future_business(chat_id INTEGER,value TEXT)")
        self.sql("INSERT INTO future_business VALUES(?,'test')",(OLD,))
        preview=self.service.preview(row["token"],OWNER)
        self.assertTrue(any("未识别" in conflict for conflict in preview[2]), preview[2])
        self.assertIsNone(preview[3])
        self.assertEqual(self.rows("future_business",OLD)[0]["value"],"test")

    async def test_target_permission_changes_preview_and_owner_protection(self):
        row=await self.stage()
        q=await self.click("mg:view:"+row["token"],uid=BUYER,cid=BUYER)
        q.edit_message_text.assert_not_awaited()
        q=await self.click("mg:view:"+row["token"],chat_type="group")
        q.edit_message_text.assert_not_awaited()
        nonce=self.preview(row)
        self.bot.get_chat_member.return_value=NS(status="member")
        with self.assertRaises(MigrationBlocked):
            await self.service.confirm(self.bot,nonce,OWNER)
        self.assertFalse(self.db.has_group(NEW))
        self.bot.get_chat_member.return_value=NS(status="administrator",can_delete_messages=True,can_restrict_members=True)
        nonce=self.preview(row)
        self.sql("UPDATE group_settings SET spam_score=90 WHERE chat_id=?",(OLD,))
        with self.assertRaises(MigrationBlocked):
            await self.service.confirm(self.bot,nonce,OWNER)
        self.assertFalse(self.db.has_group(NEW))

    async def test_transaction_failure_rolls_back_all_rows(self):
        self.seed()
        row=await self.stage()
        nonce=self.preview(row)
        self.sql(f"""CREATE TRIGGER block_orders BEFORE UPDATE ON shop_orders
            WHEN NEW.chat_id={NEW} BEGIN SELECT RAISE(ABORT,'simulated database failure'); END""")
        with self.assertRaises(MigrationBlocked):
            await self.service.confirm(self.bot,nonce,OWNER)
        self.assertFalse(self.db.has_group(NEW))
        self.assertEqual(self.rows("shop_codes",OLD)[0]["code"],"SECRET-KEEP")
        self.assertEqual(self.rows("community_raffles",OLD)[0]["status"],"open")
        self.assertEqual(self.service.binding(OLD)["state"],"waiting")
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM group_migration_archive").fetchone()[0],0)

    async def test_pending_workers_hold_without_auto_leave_or_draw_or_code_send(self):
        self.seed()
        row=await self.stage()
        self.assertFalse(await self.engine._ensure_group_authorized_runtime(self.bot,self.new))
        self.bot.leave_chat.assert_not_awaited()
        self.assertFalse(self.engine.automatic_enforcement_allowed(OLD))
        await self.engine._auto_delete_worker(self.bot,OLD,444,0,persist=True)
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(len(self.rows("pending_deletes",OLD)),1)
        # Overdue raffle and queued shop code remain frozen while waiting.
        self.sql("UPDATE community_raffles SET closes_at=1 WHERE id=123")
        self.bot.send_message.reset_mock()
        await self.app.bot_data["community"].tick(self.bot,100)
        self.assertEqual(self.rows("community_raffles",OLD)[0]["status"],"open")
        self.assertEqual(self.rows("shop_jobs",OLD)[0]["status"],"queued")
        self.bot.send_message.assert_not_awaited()

    async def test_inflight_job_and_update_block_confirmation(self):
        self.seed()
        row=await self.stage()
        self.sql("UPDATE shop_jobs SET status='working' WHERE id=123")
        preview=self.service.preview(row["token"],OWNER)
        self.assertTrue(any("shop_jobs" in r for r in preview[2]))
        self.assertIsNone(preview[3])
        self.sql("UPDATE shop_jobs SET status='queued' WHERE id=123")
        hold=asyncio.Event()
        task=asyncio.create_task(self.engine.order.do_process_update(self.update(),hold.wait()))
        try:
            await asyncio.sleep(0)
            with self.assertRaises(MigrationBlocked):
                await self.service.confirm(self.bot,self.preview(row),OWNER)
        finally:
            hold.set()
            await task
        self.assertFalse(self.db.has_group(NEW))

    async def test_keep_target_needs_independent_allowlist_and_live_owner(self):
        self.engine.get_group_settings(NEW,"现有目标").spam_score
        self.sql("UPDATE group_settings SET spam_score=70 WHERE chat_id=?",(NEW,))
        self.sql("INSERT INTO trusted_users VALUES(?,?,?,?)",(OLD,BUYER,"源白名单",1))
        self.sql("INSERT INTO trusted_users VALUES(?,?,?,?)",(NEW,99,"目标白名单",1))
        row=await self.stage()
        self.assertFalse(self.service.can_keep_target(row))
        with self.assertRaises(MigrationBlocked):
            self.service.keep_preview(row["token"],OWNER)
        self.cfg.allowed_group_ids.add(NEW)
        q=await self.click("mg:keep:"+row["token"])
        btn=q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertIn("确认保留目标",btn.text)
        ok=await self.click(btn.callback_data)
        self.assertIn("未迁移",ok.answer.await_args.args[0])
        self.assertEqual(self.service.binding(OLD)["state"],"abandoned")
        self.assertEqual(self.rows("trusted_users",NEW)[0]["user_id"],99)
        self.assertEqual(self.rows("trusted_users",OLD)[0]["user_id"],BUYER)
        self.assertEqual(self.engine.get_group_settings(NEW).spam_score,70)
        self.assertTrue(self.engine.is_group_allowed(NEW))
        self.cfg.allowed_group_ids.remove(NEW)
        self.assertFalse(self.engine.is_group_allowed(NEW))
        self.assertFalse(self.engine.is_group_allowed(OLD))

    async def test_frozen_queue_does_not_starve_other_groups(self):
        row=await self.stage()
        for i in range(40):
            self.sql("""INSERT INTO shop_jobs(chat_id,user_id,kind,subject_id,status,touched_at)
                VALUES(?,?,'code',?,'queued',1)""",(OLD,BUYER,i+1))
        self.sql("""INSERT INTO shop_jobs(chat_id,user_id,kind,subject_id,status,touched_at)
            VALUES(?,?,'code',999,'queued',1)""",(OTHER,BUYER))
        self.assertEqual([r["chat_id"] for r in self.db.addons.shop.next_jobs(100)],[OTHER])

    async def test_new_feature_scopes_and_lifecycle_floor(self):
        # Tables may already exist in the integrated release; equivalent
        # schema seams in this isolated patch verify their exact migration.
        self.sql("""CREATE TABLE IF NOT EXISTS review_lifecycle_metrics(
            chat_id INTEGER PRIMARY KEY, session_resets INTEGER DEFAULT 0, stale_updates INTEGER DEFAULT 0,
            superseded_reviews INTEGER DEFAULT 0, evicted_update_id INTEGER DEFAULT -1, evicted_at REAL DEFAULT 0)""")
        self.sql("""INSERT OR REPLACE INTO review_lifecycle_metrics
            (chat_id,session_resets,stale_updates,superseded_reviews,evicted_update_id,evicted_at)
            VALUES(?,5,3,4,500,999)""",(OLD,))
        self.sql("""CREATE TABLE IF NOT EXISTS tg_rate_metrics(
            chat_id INTEGER PRIMARY KEY,retry_enabled INTEGER DEFAULT 1,retried INTEGER DEFAULT 0)""")
        self.sql("INSERT OR REPLACE INTO tg_rate_metrics(chat_id,retry_enabled,retried) VALUES(?,0,3)",(OLD,))
        self.sql("""CREATE TABLE IF NOT EXISTS ai_provider_attempt_daily(
            day TEXT NOT NULL,chat_id INTEGER NOT NULL,route TEXT NOT NULL,purpose TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,PRIMARY KEY(day,chat_id,route,purpose))""")
        self.sql("""INSERT OR REPLACE INTO ai_provider_attempt_daily(day,chat_id,route,purpose,attempts)
            VALUES('2026-12-28',?,'primary','review',10)""",(OLD,))
        self.sql("""INSERT OR REPLACE INTO ai_provider_attempt_daily(day,chat_id,route,purpose,attempts)
            VALUES('2026-12-28',0,'backup','probe',4)""")
        row=await self.stage()
        await self.service.confirm(self.bot,self.preview(row),OWNER)
        lifecycle=self.rows("review_lifecycle_metrics",NEW)[0]
        self.assertEqual((lifecycle["session_resets"],lifecycle["stale_updates"], lifecycle["superseded_reviews"]),(5,3,4))
        self.assertEqual((lifecycle["evicted_update_id"],lifecycle["evicted_at"]),(-1,0))
        rate=self.rows("tg_rate_metrics",NEW)[0]
        self.assertEqual((rate["retry_enabled"],rate["retried"]),(0,3))
        self.assertEqual(self.rows("ai_provider_attempt_daily",NEW)[0]["attempts"],10)
        self.assertEqual(self.rows("ai_provider_attempt_daily",0)[0]["attempts"],4)

    async def test_migration_waits_for_nonclaimed_background_receipt(self):
        from adkiller.group_migration import migration_io
        row=await self.stage()
        nonce=self.preview(row)
        with migration_io(self.engine,OLD):
            with self.assertRaises(MigrationBlocked):
                await self.service.confirm(self.bot,nonce,OWNER)
        self.assertEqual(self.service.active_io,{})
        await self.service.confirm(self.bot,self.preview(row),OWNER)
        self.assertTrue(self.engine.is_group_allowed(NEW))
