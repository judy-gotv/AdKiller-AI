import sqlite3
import unittest
from unittest.mock import patch
from adkiller.worlds_store import WorldStore
from adkiller.world_friendfarm import CROPS, day

class FriendFarmTest(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:");self.conn.row_factory=sqlite3.Row
        self.world=WorldStore(self.conn);self.f=self.world.worlds["friendfarm"];self.now=1800000000
        for i in range(1,9):self.a(i,"join")
    def tearDown(self):self.conn.close()
    def v(self,u):return self.world.view("friendfarm",u,self.now)
    def a(self,u,op,**kw):return self.world.action("friendfarm",u,dict(type=op,revision=self.v(u)["revision"],**kw),self.now,cid=-1001)[0]
    def friend(self,a,b):
        self.a(a,"friend",code=self.v(b)["own"]["invite"]);self.a(b,"accept",alias=self.v(a)["own"]["alias"])
    def plant(self,u,slot=0):
        self.a(u,"plant",slot=slot,crop="cabbage");return self.v(u)["own"]["plots"][slot]
    def visit(self,u,target):return self.a(u,"visit",alias=self.v(target)["own"]["alias"])["visit"]
    def steal(self,u,t,slot=0,op="steal",**kw):
        v=self.visit(u,t);return self.a(u,op,slot=slot,id=v["plots"][slot]["id"],target_rev=v["rev"],**kw)
    def test_friend_nickname_only_shared_with_accepted_friends(self):
        self.a(1,"nickname",nickname="田园小白菜")
        self.a(1,"rank",enabled=True)
        self.friend(1,2)
        self.assertEqual(self.v(2)["friends"][0]["nickname"],"田园小白菜")
        self.assertNotIn("田园小白菜",str(self.v(3)))
        self.assertNotIn("nickname",self.v(3)["ranking"]["level"][0])
        with self.assertRaises(ValueError):self.a(1,"nickname",nickname="@spam.example")
        self.a(1,"nickname",nickname="")
        self.assertEqual(self.v(2)["friends"][0]["nickname"],"")
    def test_dashboard_availability_activity_and_return_home(self):
        self.f.admin("weather_rain",self.now)
        self.friend(1,2);self.plant(2,0);self.plant(2,1)
        self.assertEqual(self.v(1)["friends"][0]["stealable"],0)
        self.assertEqual(self.v(2)["own"]["activity"][-1]["kind"],"plant")
        self.now+=260000
        v=self.v(1)["friends"][0]
        self.assertEqual((v["mature"],v["stealable"]),(2,2))
        visit=self.visit(1,2)
        self.assertTrue(visit["plots"][0]["may_steal"])
        before=self.v(1)["revision"]
        self.a(1,"home")
        self.assertIsNone(self.v(1)["visit"])
        self.assertGreater(self.v(1)["revision"],before)
        self.steal(1,2)
        self.assertEqual(self.v(1)["friends"][0]["stealable"],0)
        self.assertFalse(self.v(1)["visit"]["plots"][1]["may_steal"])
        self.assertEqual(self.v(1)["own"]["activity"][-1]["kind"],"steal-out")
        self.assertEqual(self.v(2)["own"]["notes"][-1]["kind"],"steal")
        self.a(1,"safe",alias=self.v(2)["own"]["alias"])
        self.now+=86400
        self.assertTrue(self.v(1)["friends"][0]["protected"])
        self.assertEqual(self.v(1)["friends"][0]["stealable"],0)

    def test_offline_time_and_revision(self):
        plot=self.plant(1);self.assertEqual(plot["ready"]-self.now,600)
        with self.assertRaises(ValueError):self.a(1,"harvest",slot=0,id=plot["id"])
        self.now+=600;self.assertTrue(self.v(1)["own"]["plots"][0]["mature"])
        with self.assertRaises(ValueError):self.a(1,"harvest",slot=0,id="wrong")
        res=self.a(1,"harvest",slot=0,id=plot["id"]);self.assertGreaterEqual(res["own"]["goods"]["cabbage"],3)
        with self.assertRaises(ValueError):self.a(1,"harvest",slot=0,id=plot["id"])
    def test_protect_friend_cap_and_minimum(self):
        self.f.admin("weather_rain",self.now);self.friend(1,2);self.friend(3,2);self.plant(2,0);self.plant(2,1);self.now+=601
        with self.assertRaises(ValueError):self.steal(1,2)
        self.now+=259200
        self.steal(1,2)
        with self.assertRaises(ValueError):self.steal(1,2,1)
        with self.assertRaises(ValueError):self.steal(3,2,0)
        self.a(2,"safe",alias=self.v(3)["own"]["alias"])
        with self.assertRaises(ValueError):self.steal(3,2,1)
        p=self.v(2)["own"]["plots"][0];self.assertLessEqual(p["stolen"],1);self.assertGreaterEqual(p["output"],3)
        self.assertTrue(any(n["kind"]=="steal" for n in self.v(2)["own"]["notes"]))
        self.assertNotIn("uid",str(self.v(1)))
    def test_help_revenge_and_daily_total(self):
        self.f.admin("weather_drought",self.now);self.friend(1,2);self.plant(2);self.steal(1,2,op="help",help="water")
        self.assertEqual(self.v(2)["own"]["plots"][0]["water"],1)
        with self.assertRaises(ValueError):self.steal(1,2,op="help",help="water")
        self.assertGreaterEqual(self.v(1)["own"]["xp"],3)
        self.f.admin("weather_rain",self.now)
        for t in range(3,9):
            self.friend(1,t);self.plant(t)
        self.now+=259900
        for t in range(3,8):self.steal(1,t)
        with self.assertRaises(ValueError):self.steal(1,8)
        self.now+=86400;self.steal(1,8)
    def test_guild_snapshot_distribution_once(self):
        self.a(1,"guild_create");g=self.v(1)["guild"];self.a(2,"guild_join",code=g["code"])
        p=self.f._p(1);p["seeds"]["rare"]=3;self.f._save(1,p);self.conn.commit()
        for _ in range(3):self.a(1,"guild_seed",guild_rev=self.v(1)["guild"]["rev"])
        self.a(1,"guild_plant",guild_rev=self.v(1)["guild"]["rev"]);self.a(3,"guild_join",code=g["code"])
        self.now+=28800;self.a(2,"guild_harvest",guild_rev=self.v(2)["guild"]["rev"])
        self.assertEqual(self.v(1)["own"]["goods"]["rare"],5);self.assertEqual(self.v(2)["own"]["goods"]["rare"],5)
        self.assertEqual(self.v(3)["own"]["goods"]["rare"],0)
        with self.assertRaises(ValueError):self.a(1,"guild_harvest",guild_rev=self.v(1)["guild"]["rev"])
    def test_real_vote_receipt_and_reward(self):
        chess=self.world.worlds["chess"];chess.admin("round",self.now)
        s=chess.view(1,self.now);m=s["boards"][0]
        chess.action(1,{"op":"choose","city":m["red"],"season":s["season"]},self.now)
        s=chess.view(1,self.now);m=s["boards"][0];src,dst=m["legal"][0]
        chess.action(1,{"op":"vote","match_id":m["id"],"ply":m["ply"],"src":src,"dst":dst},self.now)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ff_chess_vote").fetchone()[0],1)
        # Simulate server's terminal transition, deleting active ballots.
        chess._finish(chess._match(m["id"]),m["red"],"test finished")
        self.a(1,"reward");self.assertEqual(self.v(1)["own"]["seeds"]["rare"],1)
        self.a(1,"reward");self.assertEqual(self.v(1)["own"]["seeds"]["rare"],1)
        self.a(2,"reward");self.assertEqual(self.v(2)["own"]["seeds"]["rare"],0)
    def test_reminder_opt_in_aggregate_dedup(self):
        self.plant(1,0);self.plant(1,1);self.now+=600
        self.assertFalse(self.f.reminder_candidates(self.now));self.a(1,"reminder",enabled=True)
        self.assertEqual(len(self.f.reminder_candidates(self.now)),1)
        self.assertEqual(self.f.claim_reminder(1,self.now),2);self.assertEqual(self.f.claim_reminder(1,self.now),0)
        self.assertFalse(self.f.reminder_candidates(self.now))
    def test_actual_card_finish_reward_guard_and_rank(self):
        import json
        from adkiller.games_store import GamesStore
        cards=GamesStore(self.conn);cid=-1001
        cards.configure(cid,enabled=True,kind="paodekuai",kind_enabled=True)
        r=cards.create(cid,1,"one","paodekuai",self.now)
        for uid in (2,3):r=cards.join(cid,r["id"],uid,str(uid),self.now)
        r=cards.start(cid,r["id"],1,r["revision"],self.now)
        for _ in range(600):
            if r["phase"]=="finished":break
            self.now=r["deadline"]
            cards.timeout(r,self.now);r=cards.room(cid,r["id"])
        self.assertEqual(r["phase"],"finished")
        winners=json.loads(r["result"])["winners"];self.assertTrue(winners)
        for uid in (1,2,3):
            self.a(uid,"reward");n=sum(self.v(uid)["own"]["items"].values())
            self.assertEqual(n,int(uid-1 in winners))
            self.a(uid,"reward");self.assertEqual(sum(self.v(uid)["own"]["items"].values()),n)
        cancelled=cards.create(cid,4,"cancelled","paodekuai",self.now)
        cards.cancel(cancelled,self.now,"test cancelled")
        self.a(4,"reward");self.assertEqual(sum(self.v(4)["own"]["items"].values()),0)
        self.assertEqual(self.v(1)["ranking"]["level"],[])
        self.a(1,"rank",enabled=True);self.assertEqual(len(self.v(2)["ranking"]["level"]),1)
        p=self.f._p(1);p["items"]["dog"]=2;self.f._save(1,p);self.conn.commit()
        self.a(1,"equip",item="dog")
        with self.assertRaises(ValueError):self.a(1,"equip",item="dog")
        self.assertEqual(self.v(1)["own"]["items"]["dog"],1)
        self.friend(1,2);self.f.admin("weather_rain",self.now);self.plant(1);self.now+=260000
        with patch("adkiller.world_friendfarm.secrets.randbelow",return_value=0):
            self.steal(2,1)
        self.assertEqual(self.v(1)["own"]["plots"][0]["stolen"],0)
        self.assertEqual(self.v(2)["own"]["coins"],95)
    def test_guild_steal_footprint_and_revenge(self):
        self.f.admin("weather_rain",self.now);self.friend(1,2)
        self.a(2,"guild_create");p=self.f._p(2);p["seeds"]["rare"]=3;self.f._save(2,p);self.conn.commit()
        for _ in range(3):self.a(2,"guild_seed",guild_rev=self.v(2)["guild"]["rev"])
        self.a(2,"guild_plant",guild_rev=self.v(2)["guild"]["rev"]);self.plant(2);self.plant(1)
        self.now+=260000
        self.a(1,"guild_steal",alias=self.v(2)["own"]["alias"],target_rev=self.v(2)["guild"]["rev"])
        self.assertEqual(self.v(2)["guild"]["plot"]["stolen"],1)
        self.assertEqual(len(self.v(2)["guild"]["notes"]),1)
        with self.assertRaises(ValueError):self.a(1,"guild_steal",alias=self.v(2)["own"]["alias"],target_rev=self.v(2)["guild"]["rev"])
        self.assertGreaterEqual(self.v(2)["guild"]["plot"]["output"],3)
        self.steal(1,2)
        self.assertIn(self.v(1)["own"]["alias"],self.v(2)["own"]["revenge"])
        self.steal(2,1,op="pest")
        self.assertEqual(self.v(1)["own"]["plots"][0]["pest"],1)
        self.assertGreaterEqual(self.v(1)["own"]["plots"][0]["output"],3)
        self.a(2,"safe",alias=self.v(1)["own"]["alias"])
        self.a(1,"remove",alias=self.v(2)["own"]["alias"])
        self.assertEqual(self.f._p(2)["safe"],[])
    def test_economy_and_expansion(self):
        self.f.admin("weather_rain",self.now)
        for slot,crop in enumerate(("cabbage","tomato","pumpkin")):
            if crop!="cabbage":self.a(1,"buy",crop=crop)
            p=self.a(1,"plant",slot=slot,crop=crop)["own"]["plots"][slot]
            self.assertEqual(p["ready"]-self.now,CROPS[crop][2])
        self.now+=28800
        for slot in range(3):
            p=self.v(1)["own"]["plots"][slot];self.a(1,"harvest",slot=slot,id=p["id"])
        before=self.v(1);price=before["crops"]["cabbage"]["price"]
        after=self.a(1,"sell",crop="cabbage")
        self.assertEqual(after["own"]["coins"],before["own"]["coins"]+price)
        self.assertEqual(after["own"]["goods"]["cabbage"],before["own"]["goods"]["cabbage"]-1)
        # Fixture resources for all level gates; normal operations still consume coins.
        p=self.f._p(1);p["xp"]=700;p["coins"]=1000;k=self.v(1)["order"]["crop"];p["goods"][k]=10
        self.f._save(1,p);self.conn.commit()
        before=self.v(1);after=self.a(1,"order")
        self.assertEqual(after["own"]["goods"][k],0);self.assertEqual(after["own"]["coins"],before["own"]["coins"]+before["order"]["reward"])
        with self.assertRaises(ValueError):self.a(1,"order")
        for _ in range(6):self.a(1,"expand")
        self.assertEqual(len(self.v(1)["own"]["plots"]),24)
        with self.assertRaises(ValueError):self.a(1,"expand")
        self.assertEqual(self.a(1,"decor")["own"]["decor"],1)
    def test_shield_scarecrow_and_holiday(self):
        self.f.admin("weather_rain",self.now);self.friend(1,2)
        self.plant(1);self.plant(2);self.now+=260000
        self.steal(1,2)
        p=self.f._p(1);p["items"]["shield"]=1;p["items"]["scarecrow"]=1;self.f._save(1,p);self.conn.commit()
        self.a(1,"equip",item="shield");self.a(1,"equip",item="scarecrow")
        self.assertEqual(self.v(1)["own"]["shield_remaining"],86400)
        with self.assertRaises(ValueError):self.steal(2,1,op="pest")
        self.now+=86401;self.steal(2,1,op="pest")
        self.assertEqual(self.v(1)["own"]["plots"][0]["pest"],0)
        from datetime import datetime,timezone
        self.now=datetime(2027,2,6,tzinfo=timezone.utc).timestamp()
        self.assertTrue(self.v(1)["crops"]["dumpling"]["available"])
        self.assertFalse(self.v(1)["crops"]["moonmelon"]["available"])
        self.a(1,"buy",crop="dumpling")
        self.now=datetime(2027,3,6,tzinfo=timezone.utc).timestamp()
        with self.assertRaises(ValueError):self.a(1,"buy",crop="dumpling")
    def test_reminder_worker_requires_member_and_dedup(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from adkiller.worlds_store import WorldService
        bot=SimpleNamespace(send_message=AsyncMock())
        svc=WorldService.__new__(WorldService);svc.store=self.world
        svc.games=SimpleNamespace(current_member=AsyncMock(return_value=False),bot=bot)
        svc.mode_active=lambda cid,kind: True
        self.plant(1);self.plant(2);self.a(1,"reminder",enabled=True);self.a(2,"reminder",enabled=True)
        self.now+=601;asyncio.run(svc.farm_reminders(self.now));bot.send_message.assert_not_called()
        svc.games.current_member.return_value=True
        self.now+=3601;self.a(2,"reminder",enabled=False)
        asyncio.run(svc.farm_reminders(self.now));asyncio.run(svc.farm_reminders(self.now))
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.args[0],1)
        self.assertTrue(all(call.kwargs["fresh"] for call in svc.games.current_member.call_args_list))
