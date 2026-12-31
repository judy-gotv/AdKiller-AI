"""Real persistent room/store engines and HTTP auth, synthetic Telegram membership."""
import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from datetime import datetime,timezone
from types import SimpleNamespace as NS
from urllib.parse import urlencode

from aiohttp.test_utils import make_mocked_request
from telegram import Chat,Message,Update,User
from unittest.mock import AsyncMock

from adkiller.storage import Storage
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.games_store import KINDS
from adkiller.games_web import GameService,verify_init_data,validate_url
from adkiller.games_panel import handle_games_panel, games_start, panel_view

CID=-10023456
OTHER=-10034567
TOKEN="12345:synthetic"
MEMBERS={1,2,3,4,5}


def signed(uid=1,ts=None,token=TOKEN):
    fields={"auth_date":str(int(time.time() if ts is None else ts)),
            "query_id":"local-fixture","user":json.dumps({"id":uid,"first_name":f"P{uid}"},separators=(",",":"))}
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    key=hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
    fields["hash"]=hmac.new(key,check.encode(),hashlib.sha256).hexdigest()
    return urlencode(fields)


class GamesAuthTest(unittest.TestCase):
    def test_signed_and_modified_expired_duplicate(self):
        raw=signed()
        self.assertEqual(verify_init_data(raw,TOKEN),(1,"P1"))
        for bad in (raw.replace("P1","P2"),raw+"&auth_date=1",signed(ts=time.time()-30000),signed(token="wrong"),"","hash=foo"):
            with self.subTest(bad=bad[:12]),self.assertRaises(ValueError):
                verify_init_data(bad,TOKEN)
    def test_https_path(self):
        self.assertEqual(validate_url("https://example.com/games"),"https://example.com/games/")
        for raw in ("http://example.com","https://user:pass@example.com/","https://example.com/?foo=bar","https://example.com/../api"):
            with self.assertRaises(ValueError):validate_url(raw)


class GamesServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=self.tmp.name+"/app.db"
        self.db=Storage(self.path)
        self.addCleanup(self.db.close)
        self.llm=UniversalAIClient("","","")
        self.addAsyncCleanup(self.llm.close)
        self.engine=GuardEngine(AppConfig(telegram_bot_token=TOKEN,owner_ids={1}),self.db,self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.app=build_application(self.engine,TOKEN)
        self.service=self.engine.games
        self.members=set(MEMBERS)
        async def member(cid,uid):
            return NS(user=NS(id=uid,is_bot=False),status="creator" if uid==1 else "member" if uid in self.members else "left",can_restrict_members=uid==1)
        self.bot=NS(username="FixtureBot",get_chat_member=AsyncMock(side_effect=member))
        self.service.bot=self.bot
        self.service.web_url="https://game.example/games/"
        self.service.runner=object() # The actual HTTP app is exercised below without internet.
        for cid in (CID,OTHER):
            self.engine.get_group_settings(cid,"test")
        self.ctx=NS(application=self.app,bot=self.bot,args=[])
        self.store=self.db.games

    def enable(self,cid=CID):
        self.engine.ops_v22.store.set_rollout("games","public")
        self.store.configure(cid,enabled=True)
        for kind in KINDS:self.store.configure(cid,kind=kind,kind_enabled=True)

    async def op(self,uid,op,**fields):
        cid=fields.pop("cid",CID)
        return await self.service.dispatch({"op":op,"chat_id":str(cid),**fields},uid,f"P{uid}")

    async def create_start(self,kind):
        r=(await self.op(1,"create",kind=kind))["room"]
        for uid in range(2,KINDS[kind][1]+1):
            r=(await self.op(uid,"join",room_id=r["id"]))["room"]
        # only host can start, exact latest revision
        with self.assertRaises(ValueError):await self.op(2,"start",room_id=r["id"],revision=r["revision"])
        return (await self.op(1,"start",room_id=r["id"],revision=r["revision"]))["room"]

    async def test_default_open_permission_and_scope(self):
        self.assertEqual({x["id"] for x in (await self.op(1,"lobby"))["kinds"]},set(KINDS))
        self.store.configure(CID,kind="landlord",kind_enabled=False)
        self.assertNotIn("landlord",{x["id"] for x in (await self.op(1,"lobby"))["kinds"]})
        self.store.configure(CID,kind="landlord",kind_enabled=True)
        self.engine.ops_v22.store.set_rollout("games","off")
        with self.assertRaises(ValueError):await self.op(1,"lobby")
        self.enable()
        with self.assertRaises(ValueError):await self.op(8,"lobby")
        r=(await self.op(1,"create",kind="landlord"))["room"]
        self.enable(OTHER)
        with self.assertRaises(ValueError):await self.op(1,"room",cid=OTHER,room_id=r["id"])
        with self.assertRaises(ValueError):await self.op(5,"room",room_id=r["id"])
        self.store.configure(CID,enabled=False)
        with self.assertRaises(ValueError):await self.op(1,"room",room_id=r["id"])

    async def test_legacy_cards_default_all_and_explicit_optouts_survive_restart(self):
        from adkiller.games_store import GamesStore
        with self.db.conn:
            self.db.conn.execute("DROP TABLE game_settings")
            self.db.conn.execute("CREATE TABLE game_settings(chat_id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 0,modes TEXT NOT NULL DEFAULT '[]',seconds INTEGER NOT NULL DEFAULT 40)")
            self.db.conn.execute("INSERT INTO game_settings VALUES(?,?,?,?)",(CID,1,'["landlord"]',90))
            self.db.conn.execute("INSERT INTO game_settings VALUES(?,?,?,?)",(OTHER,0,'["sichuan"]',60))
        store=GamesStore(self.db.conn)
        self.assertEqual(store.settings(CID),(True,set(KINDS),90))
        self.assertEqual(store.settings(OTHER),(False,set(KINDS),60))
        store.configure(CID,kind="tractor",kind_enabled=False)
        self.assertEqual(GamesStore(self.db.conn).settings(CID),(True,set(KINDS)-{"tractor"},90))

    async def test_six_engines_room_private_views_and_real_progress(self):
        self.enable()
        for kind in KINDS:
            r=await self.create_start(kind)
            self.assertEqual(r["kind"],kind)
            rid=r["id"]
            hands=[]
            for uid in range(1,KINDS[kind][1]+1):
                sr=(await self.op(uid,"room",room_id=rid))["room"]
                hands.append(set(c["id"] for c in sr["game"]["hand"]))
                self.assertNotIn("state",sr)
                self.assertNotIn("wall",sr["game"])
                self.assertNotIn("hands",sr["game"])
                self.assertEqual(sr["seat"],uid-1)
            for i in range(len(hands)):
                for j in range(i):self.assertFalse(hands[i]&hands[j])
            with self.assertRaises(ValueError):await self.op(5,"room",room_id=rid)
            row=self.store.room(CID,rid)
            self.store.timeout(row,row["deadline"]+1)
            after=self.store.room(CID,rid)
            self.assertGreater(after["revision"],row["revision"])
            # Restart with durable state intact, then cancel for next variant.
            reopen=Storage(self.path)
            try:self.assertEqual(reopen.games.room(CID,rid)["state"],after["state"])
            finally:reopen.close()
            self.store.cancel(after,time.time(),"test")
            self.assertEqual(self.store.room(CID,rid)["state"],"")

    async def test_actual_move_and_no_duplicate_or_forged_card(self):
        self.enable()
        r=await self.create_start("landlord")
        rid=r["id"]
        r=(await self.op(1,"move",room_id=rid,revision=r["revision"],action={"type":"bid","value":3}))["room"]
        self.assertEqual(len(r["game"]["hand"]),20)
        foreign=(await self.op(2,"room",room_id=rid))["room"]["game"]["hand"][0]["id"]
        with self.assertRaises(ValueError):
            await self.op(1,"move",room_id=rid,revision=r["revision"],action={"type":"play","cards":[foreign]})
        card=r["game"]["hand"][0]["id"];rev=r["revision"]
        action={"type":"play","cards":[card]}
        after=(await self.op(1,"move",room_id=rid,revision=rev,action=action))["room"]
        self.assertEqual(after["revision"],rev+1)
        self.assertEqual(len(after["game"]["hand"]),19)
        with self.assertRaises(ValueError):await self.op(1,"move",room_id=rid,revision=rev,action=action)
        self.members.remove(2);self.service.invalidate_member(CID,2)
        with self.assertRaises(ValueError):await self.op(2,"room",room_id=rid)

    async def test_matching_waiting_host_transfer_and_member_start_recheck(self):
        self.enable()
        r=(await self.op(1,"match",kind="paodekuai"))["room"]
        rid=r["id"]
        self.assertEqual((await self.op(2,"match",kind="paodekuai"))["room"]["id"],rid)
        await self.op(1,"leave",room_id=rid)
        r=(await self.op(2,"room",room_id=rid))["room"]
        self.assertTrue(r["host"]);self.assertEqual(r["seat"],0)
        await self.op(3,"join",room_id=rid)
        r=(await self.op(4,"join",room_id=rid))["room"]
        self.members.remove(3)
        with self.assertRaises(ValueError):await self.op(2,"start",room_id=rid,revision=r["revision"])
        self.assertEqual(self.store.room(CID,rid)["phase"],"waiting")

    async def test_panel_actual_callback_and_rule_snapshot(self):
        self.enable()
        chat=Chat(CID,"supergroup")
        q=NS(data=f"games:gdrule:{CID}:seven_pairs",from_user=User(1,"Admin",False),
             message=NS(chat=chat),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_games_panel(NS(callback_query=q),self.ctx)
        self.assertFalse(self.store.gd_rules(CID)["seven_pairs"])
        self.assertIn("已保存",q.answer.await_args.args[0])
        # Even a non-admin bot owner cannot configure the game via group callback.
        self.engine.get_owner_ids = lambda: {1,2}
        q.from_user=User(2,"Not admin",False)
        await handle_games_panel(NS(callback_query=q),self.ctx)
        self.assertIn("需要本群管理员",q.answer.await_args.args[0])
        self.assertFalse(self.store.gd_rules(CID)["seven_pairs"])
        r=await self.create_start("guangdong")
        state=json.loads(self.store.room(CID,r["id"])["state"])
        self.assertFalse(state["rules"]["seven_pairs"])
        self.store.set_gd_rules(CID,{"seven_pairs":True})
        self.assertFalse(json.loads(self.store.room(CID,r["id"])["state"])["rules"]["seven_pairs"])

    async def test_deep_link_uses_private_webapp_button_no_auto_join(self):
        self.enable()
        user=User(1,"Admin",False)
        msg=NS(chat=Chat(1,"private"),reply_text=AsyncMock())
        self.ctx.args=[f"games_{-CID}"]
        self.assertTrue(await games_start(NS(message=msg,effective_user=user),self.ctx))
        button=msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.web_app.url,f"https://game.example/games/?chat={CID}&ui=8")
        self.assertIsNone(self.store.active(CID,1))
        _,markup=panel_view(self.engine,CID)
        self.assertTrue(any(b.callback_data==f"games:gd:{CID}" for row in markup.inline_keyboard for b in row))
        self.assertTrue(any(h.callback.__name__=="handle_games_panel" for h in self.app.handlers[0]))

    async def test_auth_endpoint_and_rank_opt_in(self):
        self.enable()
        async def api(raw,body,origin="https://game.example"):
            req=make_mocked_request("POST","/games/api",headers={"X-Telegram-Init-Data":raw,"Origin":origin})
            req.json=AsyncMock(return_value=body)
            return await self.service.handle_api(req)
        data={"op":"lobby","chat_id":str(CID)}
        self.assertEqual((await api("",data)).status,401)
        self.assertEqual((await api(signed(),data,"https://other.example")).status,403)
        response=await api(signed(),data)
        self.assertEqual(response.status,200)
        self.assertEqual(len(json.loads(response.text)["kinds"]),6)
        self.assertEqual((await api(signed(9),data)).status,400)
        self.assertFalse(self.store.visible(CID,1))
        # Opt in and opt out both persist.
        resp=await api(signed(),{"op":"visibility","chat_id":str(CID),"visible":True})
        self.assertTrue(json.loads(resp.text)["rank_visible"])
        self.assertTrue(self.store.visible(CID,1))
        self.assertFalse(json.loads((await api(signed(),{"op":"visibility","chat_id":str(CID),"visible":False})).text)["rank_visible"])
        self.assertFalse(self.store.visible(CID,1))

    async def test_complete_room_history_is_private_and_no_hidden_state(self):
        self.enable()
        r=await self.create_start("paodekuai")
        rid=r["id"];row=self.store.room(CID,rid)
        for _ in range(300):
            if row["phase"]=="finished":break
            self.store.timeout(row,row["deadline"]+1)
            row=self.store.room(CID,rid)
        self.assertEqual(row["phase"],"finished")
        self.assertEqual(row["state"],"")
        self.assertEqual(len(self.store.history(CID,1)),1)
        self.assertEqual(self.store.history(CID,5),[])
        self.assertEqual(self.store.leaderboard(CID),[])
        self.store.set_visible(CID,1,True)
        self.assertEqual(self.store.leaderboard(CID)[0]["name"],"P1")
        self.store.set_visible(CID,1,False)
        self.assertEqual(self.store.leaderboard(CID),[])
