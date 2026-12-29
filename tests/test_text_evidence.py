import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import test_moderation_v22 as base
from test_adkiller import _fake_msg
from adkiller.text_evidence import obfuscated, link_risk, TextEvidence
from adkiller.moderation_v22 import handle_panel


class TextEvidenceUnit(unittest.TestCase):
    def test_obfuscated_and_normal(self):
        self.assertTrue(obfuscated("兼·职·日·结 私信窝"))
        self.assertTrue(obfuscated("预付\u200b开工 私聊我"))
        self.assertFalse(obfuscated("ＧＰＵ · 跑分 测试"))
        self.assertFalse(obfuscated("谨防兼·职·日·结骗局，别信私信窝"))
        self.assertFalse(obfuscated("兼·职·日·结"))
        self.assertFalse(obfuscated("兼职日结 私聊我"))

    def test_utf16_links_and_same_host(self):
        label = "https://t.me/channel"
        ent = NS(type="text_link", offset=2, length=len(label), url="https://example.test")
        msg = _fake_msg(text="🔥"+label, entities=[ent])
        self.assertTrue(link_risk(msg))
        ent.url = "https://t.me/other"
        self.assertFalse(link_risk(msg))
        msg.text = "🔥点击这里"
        ent.length = 4
        ent.url = "https://example.test"
        self.assertFalse(link_risk(msg))
        ent.url = "https://t.me.example.test"
        self.assertTrue(link_risk(msg))
        ent.url = "https://t.me@example.test"
        self.assertTrue(link_risk(msg))


class TextEvidenceHandler(unittest.IsolatedAsyncioTestCase):
    setUp = base.ModerationV22Tests.setUp

    def actions(self):
        return list(self.storage.conn.execute("SELECT reason, preview FROM action_logs WHERE trigger_type='text_evidence_review' ORDER BY id"))

    async def post(self, mid, text, uid=42, group=-1001, topic=1, date=None, edit=False, **kwargs):
        msg = _fake_msg(chat_id=group, msg_id=mid, user_id=uid, text=text)
        msg.date = date or datetime.now(timezone.utc)
        msg.message_thread_id = topic
        for k,v in kwargs.items():
            setattr(msg,k,v)
        if edit:
            msg.edit_date = datetime.now(timezone.utc)
        msg.to_dict = lambda: {"chat":{"id":group},"message_id":mid,"text":text,"from":{"id":uid}}
        update = NS(update_id=mid+10000 if edit else mid,message=None if edit else msg,edited_message=msg if edit else None)
        await self.engine.handle_message(update,self.ctx)
        return msg

    async def test_split_scope_and_panel(self):
        self.group.first_message_only = True
        self.storage.save_group(self.group)
        self.bot.get_chat_member.return_value = NS(status="administrator",can_restrict_members=True)
        q = NS(data="mv22:-1001:split_ads", from_user=NS(id=1,is_bot=False),
               message=NS(chat=NS(id=-1001,type="supergroup")),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_panel(NS(callback_query=q), self.ctx)
        self.assertIn("已保存",q.edit_message_text.await_args.args[0])
        self.assertEqual(self.store.settings(-1001)["split_ads"],1)
        self.bot.get_chat_member.return_value = NS(status="member")
        await self.post(20,"兼职日结")
        await self.post(21,"私聊我",uid=43)
        await self.post(22,"私聊我",topic=2)
        self.assertEqual(self.actions(),[])
        await self.post(23,"私聊我")
        self.assertIn("#20", self.actions()[0]["reason"])
        self.assertEqual(self.actions()[0]["preview"],"")
        self.wb.queue_review.assert_called_once()
        self.assertEqual(self.wb.queue_review.call_args.args[0].message_id,23)
        self.llm.classify.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_trial_expiration_and_edit_fence(self):
        self.store.set(-1001,"split_ads",1)
        self.store.set(-1001,"obfuscated_ads",1)
        old = datetime.now(timezone.utc) - timedelta(seconds=80)
        await self.post(30,"兼职日结",date=old)
        await self.post(31,"私聊我")
        self.assertEqual(self.actions(),[])
        first = await self.post(32,"兼职日结",uid=44)
        await self.post(32,"日常聊天",uid=44,date=first.date,edit=True)
        await self.post(33,"私聊我",uid=44)
        self.assertEqual(self.actions(),[])
        self.group.dry_run = True
        self.storage.save_group(self.group)
        await self.post(34,"兼·职·日·结 私信窝")
        self.assertIn("试运行拟复核",self.actions()[0]["reason"])
        self.wb.queue_review.assert_not_called()
        self.bot.delete_message.assert_not_awaited()

    async def test_link_handler_default_off_then_enabled(self):
        text="https://t.me"
        ent=NS(type="text_link",offset=0,length=len(text),url="https://example.test")
        await self.post(40,text,entities=[ent])
        self.assertEqual(self.actions(),[])
        self.store.set(-1001,"masked_links",1)
        await self.post(41,text,entities=[ent])
        self.assertIn("masked_links",self.actions()[0]["reason"])
        self.assertNotIn("example.test",self.actions()[0]["reason"])
        self.wb.queue_review.assert_called_once()
        self.bot.delete_message.assert_not_awaited()

    async def test_trial_and_pilot_authority_are_not_bypassed(self):
        from unittest.mock import patch
        from adkiller.moderation_v22 import handle_start
        self.store.set(-1001,"obfuscated_ads",1)
        with patch("adkiller.guard.pilot_moderation",return_value=False):
            await self.post(70,"兼·职·日·结 私信窝")
        self.assertEqual([],self.actions())
        # Private history access must be checked even if pilot later disabled.
        msg = NS(chat=NS(type="private"),reply_text=AsyncMock())
        self.ctx.args = ["mv22x_1001"]
        self.bot.get_chat_member.return_value = NS(status="member")
        self.assertTrue(await handle_start(NS(effective_message=msg,effective_user=NS(id=42,is_bot=False)),self.ctx))
        self.assertIn("仅限",msg.reply_text.await_args.args[0])
        self.bot.get_chat_member.return_value = NS(status="administrator",can_restrict_members=True)
        self.assertTrue(await handle_start(NS(effective_message=msg,effective_user=NS(id=1,is_bot=False)),self.ctx))
        self.assertIn("文本风险复核记录",msg.reply_text.await_args.args[0])
