import asyncio
from datetime import datetime, timezone, timedelta
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import Chat, User, Message, Update
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import build_panel_view,handle_callback
from adkiller.review_diagnosis import cmd_whyspam, render
from adkiller.storage import Storage


def answer(spam=False):
    return NS(choices=[NS(message=NS(content='{"state":1,"spam_score":99}' if spam else '{"state":0,"spam_score":10}'))])


class DiagnosisTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Storage(str(Path(tmp.name)/"data.db"))
        self.addCleanup(self.db.close)
        self.llm=UniversalAIClient("test","https://example.invalid/v1","mock")
        self.addAsyncCleanup(self.llm.close)
        self.eng=GuardEngine(AppConfig(telegram_bot_token="test",owner_ids={999},cas_api_key=""),self.db,self.llm)
        self.addAsyncCleanup(self.eng.cas.close)
        self.gs=self.eng.get_group_settings(-1001,"Test")
        self.gs.cas_enabled=False
        self.gs.anti_flood=False
        self.gs.announce_in_group=False
        self.gs.first_message_only=True
        self.gs.check_edited=True
        self.db.save_group(self.gs)
        self.db.moderation.set_enabled(-1001,"dm_log",False)
        self.bot=NS(id=1,get_chat_administrators=AsyncMock(return_value=[]),
                    get_chat_member=AsyncMock(return_value=NS(status="member")),
                    get_chat=AsyncMock(return_value=NS(photo=object(),bio="",personal_chat=None)),
                    send_message=AsyncMock(return_value=NS(message_id=100)),
                    delete_message=AsyncMock(return_value=True),ban_chat_member=AsyncMock(return_value=True),
                    restrict_chat_member=AsyncMock(return_value=True))
        self.ctx=NS(bot=self.bot,application=NS(bot_data={"engine":self.eng}))
        self.api=AsyncMock(return_value=answer())
        self.llm.client.chat.completions.create=self.api
        self.chat=Chat(-1001,"supergroup",title="Test")
        self.user=User(500,"Test",False)
        self.base=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=120)

    def update(self, uid, mid, posted, *, text="private-content-example",edited=None,user=None):
        m=Message(mid,self.base+timedelta(seconds=posted),self.chat,from_user=user or self.user,
                  text=text,edit_date=None if edited is None else self.base+timedelta(seconds=edited))
        return Update(uid,message=m if edited is None else None,edited_message=m if edited else None)

    async def submit(self,*args,**kwargs):
        await self.eng.handle_message(self.update(*args,**kwargs),self.ctx)

    async def test_opt_in_records_first_scope_and_whitelist_no_content(self):
        await self.submit(1,1,1)
        self.assertIsNone(self.eng.diagnosis.lookup(-1001,1))
        self.eng.diagnosis.set(-1001,True)
        await self.submit(2,2,2)
        self.assertEqual(self.eng.diagnosis.lookup(-1001,2)["stage"],"first_only")
        await self.submit(3,3,3,user=User(501,"new",False))
        row=self.eng.diagnosis.lookup(-1001,3)
        self.assertEqual(row["stage"],"ai_negative")
        self.assertEqual(json.loads(row["data"])["raw_score"],10)
        self.assertNotIn("private-content-example",row["data"])
        self.db.trust_user(-1001,502)
        await self.submit(4,4,4,user=User(502,"Trusted",False))
        self.assertEqual(self.eng.diagnosis.lookup(-1001,4)["stage"],"trusted")
        self.assertEqual(self.eng.diagnosis.count(-1001),3)
        self.eng.diagnosis.set(-1001,False)
        self.assertEqual(self.eng.diagnosis.count(-1001),0)

    async def test_latest_edit_does_not_get_overwritten(self):
        self.eng.diagnosis.set(-1001,True)
        entered,released=asyncio.Event(),asyncio.Event()
        async def classify(**kw):
            if "old test" in kw["messages"][-1]["content"]:
                entered.set()
                await released.wait()
                return answer(True)
            return answer()
        self.api.side_effect=classify
        task=asyncio.create_task(self.submit(11,41,10,text="old test"))
        await asyncio.wait_for(entered.wait(),2)
        await self.submit(12,41,10,text="new test",edited=11)
        released.set()
        await asyncio.wait_for(task,2)
        row=self.eng.diagnosis.lookup(-1001,41)
        self.assertEqual(row["stage"],"ai_negative")
        self.assertEqual(row["revision"],row["latest_revision"])
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_panel_toggle_and_private_query(self):
        self.eng.check_admin_perm=AsyncMock(return_value=True)
        buttons=[b.callback_data for row in build_panel_view(self.eng,self.gs,page="audit")[1].inline_keyboard for b in row]
        self.assertIn("cfg:diagnosis_menu:-1001",buttons)
        admin=User(999,"Admin",False)
        query=NS(data="cfg:diagnosis_toggle:-1001",from_user=admin,
                 message=NS(chat=self.chat,message_id=5),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=query),self.ctx)
        self.assertTrue(self.eng.diagnosis.state(-1001)[0])
        self.assertIn("已开启",query.edit_message_text.await_args.args[0])
        await self.submit(21,51,20)
        msg=NS(chat=self.chat,reply_to_message=NS(chat=self.chat,message_id=51),
               message_id=52,reply_text=AsyncMock(),sender_chat=None)
        await cmd_whyspam(NS(message=msg,effective_user=admin),self.ctx)
        self.assertEqual(self.bot.send_message.await_args.args[0],999)
        text=self.bot.send_message.await_args.args[1]
        self.assertIn("原始评分：10/100",text)
        self.assertIn("正常",text)
        self.eng.check_admin_perm.return_value=False
        self.bot.send_message.reset_mock()
        await cmd_whyspam(NS(message=msg,effective_user=admin),self.ctx)
        self.bot.send_message.assert_not_awaited()
        self.assertIn("不能推断",render(None,41))

    async def test_disable_during_review_does_not_recreate_old_epoch(self):
        self.eng.diagnosis.set(-1001,True)
        entered,released=asyncio.Event(),asyncio.Event()
        async def classify(**kw):
            entered.set()
            await released.wait()
            return answer()
        self.api.side_effect=classify
        task=asyncio.create_task(self.submit(31,61,30))
        await asyncio.wait_for(entered.wait(),2)
        self.eng.diagnosis.set(-1001,False)
        self.eng.diagnosis.set(-1001,True)
        released.set()
        await asyncio.wait_for(task,2)
        self.assertIsNone(self.eng.diagnosis.lookup(-1001,61))

    async def test_actual_enforcement_receipt_distinguishes_partial_results(self):
        self.eng.diagnosis.set(-1001,True)
        self.api.return_value=answer(True)
        self.bot.ban_chat_member.return_value=False
        await self.submit(41,71,40)
        row=self.eng.diagnosis.lookup(-1001,71)
        d=json.loads(row["data"])
        self.assertEqual(row["stage"],"enforcement")
        self.assertEqual((d["deleted"],d["banned"]),("confirmed","failed"))
        self.assertIn("触发消息删除：已确认",render(row,71))
        self.assertIn("封禁：失败",render(row,71))

    async def test_trial_reports_proposal_not_success(self):
        self.eng.diagnosis.set(-1001,True)
        self.gs.dry_run=True
        self.db.save_group(self.gs)
        self.api.return_value=answer(True)
        await self.submit(42,72,40)
        row=self.eng.diagnosis.lookup(-1001,72)
        d=json.loads(row["data"])
        self.assertTrue(d["trial"])
        self.assertEqual(d["action"],"ban")
        self.assertNotIn("banned",d)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_nonreview_module_cannot_read_diagnosis(self):
        self.eng.diagnosis.set(-1001,True)
        await self.submit(51,81,50)
        uid=222
        actor=User(uid,"Shop admin",False)
        roles=self.db.module_roles
        roles.set_enabled(-1001,True)
        roles.set_role(-1001,uid,"shop",True)
        self.eng.check_admin_perm=AsyncMock(return_value=True)
        self.bot.get_chat_member.return_value=NS(status="administrator",user=actor,can_restrict_members=True,can_delete_messages=True)
        self.bot.send_message.reset_mock()
        msg=NS(chat=self.chat,reply_to_message=NS(chat=self.chat,message_id=81),
               message_id=82,reply_text=AsyncMock(),sender_chat=None)
        await cmd_whyspam(NS(message=msg,effective_user=actor),self.ctx)
        self.bot.send_message.assert_not_awaited()
        roles.set_role(-1001,uid,"review",True)
        await cmd_whyspam(NS(message=msg,effective_user=actor),self.ctx)
        self.assertEqual(self.bot.send_message.await_args.args[0],uid)
