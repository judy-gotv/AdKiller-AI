"""Operational alerts: real SQLite, guard/worker/panel entrypoints, fake Telegram only."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, Forbidden, TimedOut

from adkiller.addons import CommunityService
from adkiller.community_extensions import CommunityExtensions
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.ops_alerts import center_view
from adkiller.ops_v22 import OpsV22, ops_v22_callback
from adkiller.panel import build_start_dashboard
from adkiller.storage import Storage
from test_adkiller import _fake_msg
from test_ai_stability import response, error

CHAT=-1001
OTHER=-1002
OWNER=999
ADMIN=555


class AlertTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"state.db")
        self.storage=Storage(self.path)
        self.addCleanup(self.storage.close)
        self.llm=UniversalAIClient("fake-private-key","https://example.invalid/v1","test-model")
        self.addAsyncCleanup(self.llm.close)
        cfg=AppConfig(telegram_bot_token="synthetic",owner_ids={OWNER},cas_api_key="")
        self.engine=GuardEngine(cfg,self.storage,self.llm)
        self.alerts=self.engine.ops_alerts
        self.engine.ops_v22=OpsV22(self.engine)
        self.engine.community_extensions=CommunityExtensions(self.engine)
        self.engine.ops_v22.store.set_rollout("community","public")
        self.engine.ops_v22.store.set_rollout("jobs","public")
        for cid in (CHAT,OTHER):
            gs=self.engine.get_group_settings(cid)
            gs.cas_enabled=False
            gs.announce_in_group=False
            self.storage.save_group(gs)
        self.bot=NS(id=1,username="example_bot",get_chat_administrators=AsyncMock(return_value=[]),
            get_chat=AsyncMock(return_value=NS(photo=object(),bio="",personal_chat=None)),
            get_chat_member=AsyncMock(return_value=NS(status="administrator",can_restrict_members=True,can_pin_messages=True)),
            delete_message=AsyncMock(),ban_chat_member=AsyncMock(),restrict_chat_member=AsyncMock(),
            send_message=AsyncMock(return_value=NS(message_id=101)),edit_message_text=AsyncMock())
        self.ctx=NS(bot=self.bot,application=NS(bot_data={"engine":self.engine}))

    async def press(self,data,uid=ADMIN,chatid=None,kind="private"):
        q=NS(data=data,from_user=NS(id=uid),
             message=NS(chat=NS(id=uid if chatid is None else chatid,type=kind)),
             answer=AsyncMock(),edit_message_text=AsyncMock())
        await ops_v22_callback(NS(callback_query=q),self.ctx)
        return q

    async def test_dedup_history_persistence_and_ack_is_not_recovery(self):
        self.assertTrue(self.alerts.record(CHAT,"ai",now=1))
        self.alerts.record(CHAT,"ai",now=2)
        row=self.alerts.page(CHAT,"active")[0]
        self.assertEqual(row["count"],2)
        self.assertEqual(row["first_at"],1)
        with Storage(self.path) as reopened:
            other=type(self.alerts)(NS(storage=reopened,is_group_allowed=lambda _:True))
            row=other.page(CHAT,"active")[0]
            self.assertFalse(other.acknowledge(OTHER,row["id"],ADMIN,now=3))
            self.assertTrue(other.acknowledge(CHAT,row["id"],ADMIN,now=3))
            self.assertFalse(other.page(CHAT,"active"))
            self.assertEqual(other.page(CHAT,"ack")[0]["resolved_at"],0)
            other.recover(CHAT,"ai",now=4)
            self.assertEqual(other.page(CHAT,"resolved")[0]["resolved_at"],4)
            other.record(CHAT,"ai",now=5)
            self.assertEqual(len(other.page(CHAT,"all")),2)

    async def test_scope_permissions_and_panel_genuine_buttons(self):
        self.alerts.record(CHAT,"announcement",resource=7)
        self.alerts.record(OTHER,"raffle_result",resource=9)
        self.alerts.record(0,"db")
        q=await self.press(f"ox:home:{CHAT}")
        actions=[b.callback_data for row in q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        alert=next(a for a in actions if a.startswith("ox:alerts:"))
        q=await self.press(alert)
        self.assertIn("公告发送异常",q.edit_message_text.call_args.args[0])
        self.assertNotIn("开奖结果公布异常",q.edit_message_text.call_args.args[0])
        self.assertNotIn("数据库完整性检查失败",q.edit_message_text.call_args.args[0])
        actions=[b.callback_data for row in q.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        acknowledge=next(a for a in actions if a.startswith("ox:alertack:"))
        q=await self.press(acknowledge)
        self.assertIn("底层异常仍待恢复",q.edit_message_text.call_args.args[0])
        self.assertEqual(len(self.alerts.page(CHAT,"ack")),1)
        q=await self.press(f"ox:alerts:{CHAT}:gactive:0")
        q.edit_message_text.assert_not_awaited()
        q=await self.press("ox:alerts:0:gactive:0",uid=ADMIN)
        q.edit_message_text.assert_not_awaited()
        _, markup=build_start_dashboard(self.engine,OWNER)
        owner_link=next(b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data=="ox:alerts:0:gactive:0")
        q=await self.press(owner_link,OWNER)
        self.assertIn("数据库完整性检查失败",q.edit_message_text.call_args.args[0])
        self.bot.get_chat_member.return_value=NS(status="member")
        q=await self.press(alert)
        q.edit_message_text.assert_not_awaited()
        q=await self.press(f"ox:alerts:{CHAT}:cactive:0",chatid=CHAT,kind="supergroup")
        q.edit_message_text.assert_not_awaited()

    async def test_notifications_default_off_fresh_permission_and_persistent_throttle(self):
        await self.alerts.report(self.bot,CHAT,"ai")
        self.bot.send_message.assert_not_awaited()
        gs=self.engine.get_group_settings(CHAT); gs.log_chat_id=ADMIN; self.storage.save_group(gs)
        self.storage.moderation.set_enabled(CHAT,"dm_log",True)
        self.alerts.bind(CHAT,ADMIN)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_restrict_members=True,user=NS(id=ADMIN,is_bot=False))
        q=await self.press(f"ox:alertnotify:{CHAT}:c:on")
        self.assertIn("已开启私信提醒",q.edit_message_text.call_args.args[0])
        await self.alerts.report(self.bot,CHAT,"announcement",resource=1)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.bot.send_message.call_args.args[0],ADMIN)
        await self.alerts.report(self.bot,CHAT,"announcement",resource=2)
        self.assertEqual(self.bot.send_message.await_count,1)
        with Storage(self.path) as db:
            self.assertGreater(db.conn.execute("SELECT last_attempt FROM ops_incident_settings WHERE chat_id=?",(CHAT,)).fetchone()[0],0)
        with self.storage.conn:
            self.storage.conn.execute("UPDATE ops_incident_settings SET last_attempt=0")
        self.bot.get_chat_member.return_value=NS(status="member")
        await self.alerts.report(self.bot,CHAT,"raffle_notice",resource=7)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertTrue(self.alerts.page(CHAT,"raffle_notice"))
        self.storage.moderation.set_enabled(CHAT,"dm_log",False)
        await self.alerts.report(self.bot,CHAT,"ai")
        self.assertEqual(self.bot.send_message.await_count,1)

    async def test_ai_guard_failure_and_valid_recovery(self):
        mock=AsyncMock(side_effect=error(402))
        self.llm.client.chat.completions.create=mock
        self.bot.get_chat_member.return_value=NS(status="member")
        msg=_fake_msg(chat_id=CHAT,user_id=500,msg_id=12,text="ordinary text review")
        await self.engine.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.assertTrue(self.alerts.page(CHAT,"ai"))
        mock.side_effect=None; mock.return_value=response()
        second=_fake_msg(chat_id=CHAT,user_id=501,msg_id=13,text="other ordinary text")
        await self.engine.handle_message(NS(message=second,edited_message=None),NS(bot=self.bot))
        self.assertEqual(len(self.alerts.page(CHAT,"resolved")),1)

    async def test_unresolved_ai_conflict_and_recovery(self):
        mock=AsyncMock(return_value=response(0,98))
        self.llm.client.chat.completions.create=mock
        self.bot.get_chat_member.return_value=NS(status="member")
        msg=_fake_msg(chat_id=CHAT,user_id=501,msg_id=30,text="ordinary review")
        await self.engine.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.assertEqual(len(self.alerts.page(CHAT,"ai_conflict")),1)
        self.bot.ban_chat_member.assert_not_awaited()
        mock.return_value=response()
        msg=_fake_msg(chat_id=CHAT,user_id=502,msg_id=31,text="other ordinary text")
        await self.engine.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        self.assertGreater(self.alerts.page(CHAT,"ai_conflict")[0]["resolved_at"],0)

    async def test_announcements_timedout_is_unknown_not_reposted(self):
        ext=self.engine.community_extensions
        ext.store.set(CHAT,"announcements",True)
        now=int(time.time())
        id_=ext.store.add_announcement(CHAT,None,"private content",now,now+100,0,"+08:00",ADMIN)
        self.bot.send_message.side_effect=TimedOut()
        await ext.tick(self.bot,now)
        await ext.tick(self.bot,now+10)
        self.assertEqual(self.bot.send_message.await_count,1)
        row=self.alerts.page(CHAT,"announcement")[0]
        self.assertEqual((row["resource"],row["reason"],row["count"]),(id_,"unknown",1))
        text,_=center_view(self.alerts,CHAT,CHAT,False,"all")
        self.assertNotIn("private content",text)

    async def test_raffle_actual_failure_and_retry_keeps_draw(self):
        service=CommunityService(self.engine)
        self.storage.addons.set_enabled(CHAT,"raffle",True)
        service.jobs.set_dm(CHAT,True)
        now=int(time.time()); rid=self.storage.addons.create_raffle(CHAT,None,"private prize",now+60,1)
        self.bot.send_message.side_effect=Forbidden("private recipient")
        with self.assertRaises(Forbidden):
            await service.publish_card(self.bot,rid)
        self.assertTrue(self.alerts.page(CHAT,"raffle_card"))
        self.bot.send_message.side_effect=None
        self.assertTrue(await service.publish_card(self.bot,rid))
        self.assertEqual(len(self.alerts.page(CHAT,"resolved")),1)
        self.assertEqual(self.storage.addons.enter(rid,CHAT,101,678,"member",now),"joined")
        self.bot.edit_message_text.side_effect=BadRequest("message to edit not found")
        self.bot.send_message.side_effect=Forbidden("private recipient")
        await service._raffle_tick(self.bot,now+60)
        self.assertTrue(self.alerts.page(CHAT,"raffle_result"))
        hit=self.alerts.page(CHAT,"raffle_notice")[0]
        job=service.jobs.job(CHAT,hit["resource"])
        self.assertEqual(job["state"],"failed")
        self.assertTrue(service.jobs.retry(CHAT,job["id"],job["revision"],now=now+61))
        self.bot.send_message.side_effect=None
        await service.jobs.tick(self.bot,now+62)
        self.assertEqual(self.alerts.page(CHAT,"raffle_notice")[0]["resolved_at"]>0,True)

    async def test_lease_after_restart_not_automatically_replayed(self):
        service=CommunityService(self.engine); now=int(time.time())
        self.storage.addons.set_enabled(CHAT,"raffle",True)
        service.jobs.set_dm(CHAT,True)
        rid=self.storage.addons.create_raffle(CHAT,None,"prize",now,1)
        service.jobs.track_card(CHAT,rid)
        self.storage.addons.attach_card(rid,101)
        self.storage.addons.enter(rid,CHAT,101,678,"member",now-1)
        self.storage.addons.finish_due(now); service.jobs._seed(now)
        job=service.jobs.jobs(CHAT)[0]
        self.assertTrue(service.jobs._claim(job["id"],now))
        await service.jobs.tick(self.bot,now+121)
        row=self.alerts.page(CHAT,"raffle_notice")[0]
        self.assertEqual((row["reason"],row["resource"]),("unknown",job["id"]))
        self.bot.send_message.assert_not_awaited()

    async def test_health_and_backup_real_entrypoints_and_failed_store_guard(self):
        ops=self.engine.ops_v22
        with patch("adkiller.ops_v22.read_sqlite",return_value=False):
            await ops.health(self.bot,CHAT)
        self.assertTrue(self.alerts.page(0,"db"))
        await ops.health(self.bot,CHAT)
        self.assertTrue(self.alerts.page(0,"db")[0]["resolved_at"])
        with patch("adkiller.ops_v22.make_backup",side_effect=OSError("secret path")):
            text,_=await ops._backup_operation(CHAT,"backupdo",self.bot)
        self.assertIn("失败",text)
        self.assertTrue(self.alerts.page(0,"backup"))
        ops._backup_last=float("-inf")
        text,_=await ops._backup_operation(CHAT,"backupdo",self.bot)
        self.assertIn("校验通过",text)
        self.assertTrue(self.alerts.page(0,"backup")[0]["resolved_at"])
        with self.storage.conn:
            self.storage.conn.execute("DROP TABLE ops_incidents")
        self.assertFalse(self.alerts.record(CHAT,"ai"))
        view,_=center_view(self.alerts,CHAT,CHAT,False)
        self.assertIn("不能据此判断运行正常",view)

    async def test_retention_and_unknown_scope_safe(self):
        self.assertFalse(self.alerts.record(-9000,"ai"))
        for n in range(230):
            self.alerts.record(CHAT,"announcement",resource=n+1)
        count=self.storage.conn.execute("SELECT COUNT(*) FROM ops_incidents WHERE chat_id=?",(CHAT,)).fetchone()[0]
        self.assertEqual(count,200)

    async def test_independent_recipient_and_revocation(self):
        # Existing routine log binding remains untouched.
        gs=self.engine.get_group_settings(CHAT); gs.log_chat_id=777; self.storage.save_group(gs)
        self.storage.moderation.set_enabled(CHAT,"dm_log",False)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_restrict_members=True,user=NS(id=ADMIN,is_bot=False))
        q=await self.press(f"ox:alertself:{CHAT}")
        self.assertIn("已绑定本人",q.edit_message_text.call_args.args[0])
        self.assertEqual(self.alerts.recipient(CHAT),ADMIN)
        self.assertFalse(self.alerts.notify_enabled(CHAT))
        self.assertEqual(self.engine.get_group_settings(CHAT).log_chat_id,777)
        q=await self.press(f"ox:alertnotify:{CHAT}:c:on")
        self.assertIn("已开启私信提醒",q.edit_message_text.call_args.args[0])
        await self.alerts.report(self.bot,CHAT,"ai")
        self.assertEqual(self.bot.send_message.call_args.args[0],ADMIN)
        with self.storage.conn:
            self.storage.conn.execute("UPDATE ops_incident_settings SET last_attempt=0")
        self.bot.get_chat_member.return_value=NS(status="member",user=NS(id=ADMIN,is_bot=False))
        await self.alerts.report(self.bot,CHAT,"ai_conflict")
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertTrue(self.alerts.page(CHAT,"ai_conflict"))

    async def test_cost_panel_actual_model_snapshot_and_alert(self):
        cost=self.engine.ai_usage.cost
        q=await self.press(f"ox:costcur:{CHAT}:USD")
        self.assertIn("已保存币种",q.edit_message_text.call_args.args[0])
        q=await self.press(f"ox:cost:{CHAT}:day")
        self.assertIn("AI 费用估算",q.edit_message_text.call_args.args[0])
        cost.set_rate(CHAT,"primary","test-model",1000000,2000000)
        r=self.engine.ai_usage.reserve(CHAT,[{"role":"user","content":"test"}],model="test-model")
        cost.set_rate(CHAT,"primary","test-model",9000000,9000000)
        self.engine.ai_usage.finish(r,(100,20,0),succeeded=True)
        r=self.engine.ai_usage.reserve(CHAT,[{"role":"user","content":"test"}],model="other-model")
        self.engine.ai_usage.finish(r,(20,0,0),succeeded=True)
        r=self.engine.ai_usage.reserve(CHAT,[{"role":"user","content":"test"}],model="test-model")
        self.engine.ai_usage.finish(r,(20,0,0),succeeded=False,cost_known=False)
        from adkiller.ai_usage import utc_day
        rows=cost.rows(CHAT,utc_day())
        by_model={x[1]:tuple(x[2:]) for x in rows}
        self.assertEqual(by_model["test-model"],(2,1,0,1,100,20,140))
        self.assertEqual(by_model["other-model"],(1,0,1,0,20,0,0))
        self.assertEqual(cost.total(CHAT,utc_day()),140)
        self.assertEqual(cost.total(OTHER,utc_day()),0)
        cost.set_limit(CHAT,"daily",140)
        await self.engine.ops_v22._cost_tick(self.bot)
        await self.engine.ops_v22._cost_tick(self.bot)
        self.assertEqual(self.alerts.page(CHAT,"ai_cost")[0]["count"],1)
        q=await self.press(f"ox:cost:{CHAT}:month")
        self.assertIn("0.00014",q.edit_message_text.call_args.args[0])
        with self.assertRaises(ValueError):
            cost.set_currency(CHAT,"CNY")

    async def test_cost_real_guard_model_usage(self):
        cost=self.engine.ai_usage.cost
        cost.set_rate(CHAT,"primary","test-model",1000000,1000000)
        self.llm.client.chat.completions.create=AsyncMock(return_value=response())
        self.bot.get_chat_member.return_value=NS(status="member")
        msg=_fake_msg(chat_id=CHAT,user_id=500,msg_id=12,text="ordinary text review")
        await self.engine.handle_message(NS(message=msg,edited_message=None),NS(bot=self.bot))
        from adkiller.ai_usage import utc_day
        self.assertEqual(cost.total(CHAT,utc_day()),23)

    async def test_typed_fields_via_private_entrypoint(self):
        ops=self.engine.ops_v22
        async def prompt(data):
            q=NS(data=data,from_user=NS(id=ADMIN),message=NS(chat=NS(id=ADMIN,type="private"),
                reply_text=AsyncMock(return_value=NS(message_id=999))),answer=AsyncMock(),edit_message_text=AsyncMock())
            await ops.callback(NS(callback_query=q),self.ctx)
            q.message.reply_text.assert_awaited_once()
        async def reply(val):
            msg=NS(chat=NS(id=ADMIN,type="private"),text=val,reply_to_message=NS(message_id=999),reply_text=AsyncMock())
            self.assertTrue(await ops.receive(NS(message=msg,effective_user=NS(id=ADMIN)),self.ctx))
            return msg.reply_text.call_args.args[0]
        await prompt(f"ox:costrate:{CHAT}:primary")
        self.assertIn("已保存",await reply("2 3"))
        self.assertEqual(self.engine.ai_usage.cost.rate(CHAT,"primary","test-model"),(2000000,3000000))
        await prompt(f"ox:costlimit:{CHAT}:monthly")
        self.assertIn("已保存",await reply("15.5"))
        self.assertEqual(self.engine.ai_usage.cost.settings(CHAT)[2],15500000)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_restrict_members=True,user=NS(id=ADMIN,is_bot=False))
        await prompt(f"ox:alertbind:{CHAT}")
        self.assertIn("已保存",await reply(str(ADMIN)))
        self.assertEqual(self.alerts.recipient(CHAT),ADMIN)
        self.assertFalse(self.alerts.notify_enabled(CHAT))
