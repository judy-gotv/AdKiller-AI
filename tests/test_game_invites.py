"""Invitation cards use real SQLite/game engines; Telegram network is simulated."""
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from telegram import Chat,User
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.storage import Storage
from adkiller.games_store import KINDS
from adkiller.worlds_store import WORLD_KINDS
from adkiller.worlds_panel import cmd_worlds,worlds_start
from adkiller.games_panel import handle_games_panel
from adkiller.game_invites import GameInvites,card_name

CID=-10076543
OTHER=-10076544
TOKEN="123:synthetic"

class InvitesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.db=Storage(self.tmp.name+"/test.db");self.addCleanup(self.db.close)
        llm=UniversalAIClient("","","");self.addAsyncCleanup(llm.close)
        self.engine=GuardEngine(AppConfig(telegram_bot_token=TOKEN,owner_ids={1}),self.db,llm)
        self.addAsyncCleanup(self.engine.cas.close);self.app=build_application(self.engine,TOKEN)
        self.s=self.engine.games;self.cards=self.s.invites
        self.members={1,2,3,4,5}
        async def member(cid,uid):return NS(user=NS(id=uid,is_bot=False),status="creator" if uid==1 else "member" if uid in self.members else "left")
        self.bot=NS(username="FixtureBot",get_chat_member=AsyncMock(side_effect=member),get_me=AsyncMock(return_value=NS(has_main_web_app=True)),send_message=AsyncMock(return_value=NS(message_id=77)),edit_message_text=AsyncMock())
        self.s.bot=self.bot;self.s.web_url="https://game.example/games/";self.s.runner=object()
        for cid in (CID,OTHER):
            self.engine.get_group_settings(cid,"fixture")
            self.s.store.configure(cid,enabled=True)
            for k in KINDS:self.s.store.configure(cid,kind=k)
            self.s.worlds.store.configure(cid,"lobby",True)
            for k in WORLD_KINDS:self.s.worlds.store.configure(cid,k,True)
        self.engine.ops_v22.store.set_rollout("games","public")
        self.engine.ops_v22.store.set_rollout("worlds","public")
        self.ctx=NS(bot=self.bot,application=self.app,args=[])
    async def op(self,uid,op,**kwargs):
        return await self.s.dispatch({"op":op,"chat_id":str(CID),**kwargs},uid,"Fixture")
    def rows(self):
        return self.db.conn.execute("SELECT * FROM game_invite_cards ORDER BY created").fetchall()
    async def click(self,uid,op):
        q=NS(data=f"games:{op}:{CID}",from_user=User(uid,"Fixture",False),message=NS(chat=Chat(CID,"supergroup")),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_games_panel(NS(callback_query=q),self.ctx);return q
    async def test_all_six_room_types_real_card_render_and_updates(self):
        self.cards.set(CID,"rooms",True)
        self.assertTrue(await self.cards.detect_main_app());self.cards.set(CID,"direct",True)
        for kind,(label,count,_) in KINDS.items():
            self.db.conn.execute("DELETE FROM game_invite_cards");self.db.conn.commit()
            self.bot.send_message.reset_mock();self.bot.edit_message_text.reset_mock()
            r=(await self.op(1,"create",kind=kind))["room"];rid=r["id"]
            await self.cards.step(time.time());self.bot.send_message.assert_awaited_once()
            kw=self.bot.send_message.call_args.kwargs
            self.assertIn(label,kw["text"]);self.assertIn("已坐1人",kw["text"])
            kb=kw["reply_markup"].inline_keyboard
            self.assertEqual(kb[0][0].url,f"https://t.me/FixtureBot?startapp=games_{-CID}_{rid}")
            self.assertIn("?start=",kb[1][0].url)
            for uid in range(2,count+1):r=(await self.op(uid,"join",room_id=rid))["room"]
            await self.cards.step(time.time()+16)
            kw=self.bot.edit_message_text.call_args.kwargs
            self.assertEqual(kw["message_id"],77);self.assertIn("满员",kw["text"])
            self.assertFalse(kw["reply_markup"].inline_keyboard)
            r=(await self.op(1,"start",room_id=rid,revision=r["revision"]))["room"]
            await self.cards.step(time.time()+32)
            self.assertIn("对局中",self.bot.edit_message_text.call_args.kwargs["text"])
            self.s.store.cancel(self.s.store.room(CID,rid),time.time(),"test")
            await self.cards.step(time.time()+48)
            self.assertIn("已结束",self.bot.edit_message_text.call_args.kwargs["text"])
            self.assertEqual(self.rows()[0]["status"],"closed")
            self.bot.send_message.assert_awaited_once()
    async def test_all_five_world_cards_and_shared_status_refresh(self):
        self.cards.set(CID,"worlds",True);self.cards.set(CID,"direct",True);await self.cards.detect_main_app()
        msg=NS(chat=Chat(CID,"supergroup"),message_id=11,sender_chat=None,message_thread_id=9,reply_text=AsyncMock())
        await cmd_worlds(NS(effective_user=User(1,"Fixture",False),message=msg),self.ctx)
        msg.reply_text.assert_not_awaited()
        await self.cards.step(time.time())
        kw=self.bot.send_message.call_args.kwargs
        self.assertEqual(kw["message_thread_id"],9)
        buttons=kw["reply_markup"].inline_keyboard
        for i,k in enumerate(WORLD_KINDS):
            self.assertIn(WORLD_KINDS[k][0],kw["text"])
            self.assertEqual(buttons[i][0].url,f"https://t.me/FixtureBot?startapp=worlds_{-CID}_{k}")
        await self.s.dispatch({"op":"world_action","chat_id":str(OTHER),"kind":"farm","action":{"type":"join","role":"farm","revision":0}},2,"Other")
        await self.cards.step(time.time()+61)
        self.assertIn("农场 1 人",self.bot.edit_message_text.call_args.kwargs["text"])
        self.cards.set(CID,"worlds",False)
        await self.cards.step(time.time()+122)
        self.assertIn("邀请已关闭",self.bot.edit_message_text.call_args.kwargs["text"])
        self.assertEqual(self.rows()[0]["status"],"closed")
    async def test_default_off_optin_rights_and_fallback(self):
        r=(await self.op(1,"create",kind="landlord"))["room"]
        self.assertEqual(self.rows(),[])
        await self.click(2,"invites");self.assertFalse(self.cards.settings(CID)[0])
        await self.click(1,"invites");self.assertTrue(self.cards.settings(CID)[0])
        self.bot.get_me.return_value=NS(has_main_web_app=False)
        await self.click(1,"direct");self.assertFalse(self.cards.settings(CID)[2])
        self.assertIn("?start=",self.s.invite_url(CID,r["id"]))
        self.bot.get_me.return_value=NS(has_main_web_app=True)
        await self.click(1,"direct");self.assertTrue(self.cards.direct(CID))
        self.assertFalse(self.cards.direct(OTHER))
        self.assertIn("?startapp=",self.s.invite_url(CID,r["id"]))
        self.assertIn("?start=",self.s.invite_url(CID,r["id"],private=True))
    async def test_unknown_send_restart_and_membership(self):
        self.cards.set(CID,"rooms",True)
        r=(await self.op(1,"create",kind="landlord"))["room"]
        self.bot.send_message.side_effect=TimeoutError()
        await self.cards.step(time.time());self.assertEqual(self.rows()[0]["status"],"unknown")
        other=GameInvites(self.s);await other.step(time.time()+120)
        self.bot.send_message.assert_awaited_once()
        self.cards.set(CID,"worlds",True);self.assertTrue(self.cards.queue_world(CID,"farm",2,None,time.time()))
        self.members.remove(2)
        await self.cards.step(time.time()+1);self.bot.send_message.assert_awaited_once()
    def test_public_card_name_cannot_inject_clickable_url_or_mention(self):
        name=card_name("@foo https://spam.example 123456789")
        self.assertNotIn("@",name);self.assertNotIn(".",name);self.assertNotIn(":",name)
        self.assertNotIn("123456789",name)
    async def test_world_private_specific_entry(self):
        self.ctx.args=[f"worlds_{-CID}_chess"]
        msg=NS(chat=Chat(1,"private"),reply_text=AsyncMock())
        self.assertTrue(await worlds_start(NS(message=msg,effective_user=User(1,"Fixture",False)),self.ctx))
        self.assertIn("kind=chess",msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].web_app.url)
