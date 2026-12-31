"""Native image smoke: real local HTTP game API + six engines, synthetic IDs only."""
import asyncio
import hashlib
import hmac
import json
import tempfile
import time
from types import SimpleNamespace as NS
from urllib.parse import urlencode

from aiohttp import ClientSession,web
from adkiller.config import AppConfig
from adkiller.storage import Storage
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.games_store import KINDS
from adkiller.worlds_store import WORLD_KINDS

TOKEN="12345:offline-test"
CID=-10042

def signed(uid):
    fields={"auth_date":str(int(time.time())),"query_id":"fixture","user":json.dumps({"id":uid,"first_name":f"Player {uid}"})}
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    fields["hash"]=hmac.new(hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest(),
                           check.encode(),hashlib.sha256).hexdigest()
    return urlencode(fields)

async def main():
    with tempfile.TemporaryDirectory() as td:
        db=Storage(td+"/adkiller.db")
        llm=UniversalAIClient("","","")
        engine=GuardEngine(AppConfig(telegram_bot_token=TOKEN,owner_ids={1}),db,llm)
        build_application(engine,TOKEN)
        svc=engine.games
        class Bot:
            username="OfflineBot"
            async def get_chat_member(self,cid,uid):
                return NS(user=NS(id=uid,is_bot=False),status="member" if cid==CID and uid<=4 else "left")
        svc.bot=Bot()
        svc.web_url="https://offline.example/games/"
        engine.get_group_settings(CID,"Offline")
        engine.ops_v22.store.set_rollout("games","public")
        db.games.configure(CID,enabled=True)
        for kind in KINDS:db.games.configure(CID,kind=kind,kind_enabled=True)
        engine.ops_v22.store.set_rollout("worlds","public")
        svc.worlds.store.configure(CID,"lobby",True)
        for world in WORLD_KINDS:svc.worlds.store.configure(CID,world,True)
        now=time.time()
        for world,key in (("beast","start_training"),("chess","round"),("planet","start")):
            svc.worlds.store.admin(world,key,now)
        runner=web.AppRunner(svc.application(),access_log=None)
        await runner.setup()
        await web.TCPSite(runner,"127.0.0.1",0).start()
        svc.runner=runner
        base=f"http://127.0.0.1:{runner.addresses[0][1]}/games/"
        try:
            async with ClientSession() as client:
                for path in ("","app.js","style.css"):
                    async with client.get(base+path) as response:
                        assert response.status==200 and len(await response.read())>100
                async with client.post(base+"api",json={"op":"lobby","chat_id":str(CID)}) as response:
                    assert response.status==401
                async def op(uid,operation,**data):
                    async with client.post(base+"api",json={"op":operation,"chat_id":str(CID),**data},
                        headers={"Origin":"https://offline.example","X-Telegram-Init-Data":signed(uid)}) as res:
                        result=await res.json()
                        assert res.status==200 and result["ok"],result
                        return result
                assert len((await op(1,"lobby"))["kinds"])==6
                for kind,(_,capacity,_) in KINDS.items():
                    room=(await op(1,"create",kind=kind))["room"]
                    rid=room["id"]
                    for uid in range(2,capacity+1):
                        room=(await op(uid,"join",room_id=rid))["room"]
                    room=(await op(1,"start",room_id=rid,revision=room["revision"]))["room"]
                    hands=[]
                    for uid in range(1,capacity+1):
                        game=(await op(uid,"room",room_id=rid))["room"]["game"]
                        hands.append({c["id"] for c in game["hand"]})
                        assert "hands" not in game and "wall" not in game
                    assert all(not hands[i]&hands[j] for i in range(capacity) for j in range(i))
                    row=db.games.room(CID,rid)
                    db.games.timeout(row,row["deadline"]+1)
                    assert db.games.room(CID,rid)["revision"]>row["revision"]
                    db.games.cancel(db.games.room(CID,rid),time.time(),"offline smoke")
                    print("Offline game: "+kind+" OK",flush=True)
                for asset in ("worlds/","worlds/worlds.js","worlds/worlds.css",*(f"worlds/world_{k}.{e}" for k in WORLD_KINDS for e in ("js","css"))):
                    async with client.get(base+asset) as response:
                        assert response.status==200 and len(await response.read())>100,asset
                assert len((await op(1,"world_lobby"))["kinds"])==8
                async def world_action(kind,action,uid=1):
                    return (await op(uid,"world_action",kind=kind,action=action))["state"]
                async def view(kind,uid=1):return (await op(uid,"world_view",kind=kind))["state"]
                f=await world_action("farm",{"type":"join","role":"farm","revision":0});assert f["role"]=="farm"
                f=await world_action("farm",{"type":"plant","crop":"carrot","slot":0,"revision":f["revision"]});assert f["own"]["plots"][0]["crop"]=="carrot"
                f=await world_action("farm",{"type":"join","role":"restaurant","revision":0},2);assert f["shared"]["teams"]["farm"]==1
                b=await view("beast");initial=b["hp"];b=await world_action("beast",{"op":"join","event_id":b["event_id"]});assert b["self"]["your_turn"]
                b=await world_action("beast",{"op":"couplet","ticket":b["self"]["ticket"],"event_id":b["event_id"]});assert b["hp"]<initial and (await view("beast",2))["hp"]==b["hp"]
                q=await view("chess");q=await world_action("chess",{"op":"choose","city":q["boards"][0]["red"],"season":q["season"]});match=q["boards"][0];m=match["legal"][0]
                q=await world_action("chess",{"op":"vote","match_id":match["id"],"ply":match["ply"],"src":m[0],"dst":m[1]});assert q["boards"][0]["my_vote"]==m and (await view("chess",2))["boards"][0]["total"]==1
                p=await view("planet");p=await world_action("planet",{"op":"explore","season":p["season"]["id"],"revision":p["self"]["revision"],"day":p["self"]["day"],"sector":0});assert p["self"]["balance"]>=2
                p=await world_action("planet",{"op":"contribute","season":p["season"]["id"],"revision":p["self"]["revision"],"day":p["self"]["day"],"sector":0,"stage":0,"amount":1});assert p["regions"][0]["progress"]==1
                i=await world_action("island",{"type":"join","faction":"sun","revision":0});initial=i["own"]["inventory"]["grain"]
                i=await world_action("island",{"type":"gather","revision":i["revision"]});assert i["own"]["inventory"]["grain"]>initial
                f=await world_action("friendfarm",{"type":"join","revision":0}); assert len(f["own"]["plots"])==6
                f=await world_action("friendfarm",{"type":"plant","revision":f["revision"],"slot":0,"crop":"cabbage"}); assert f["own"]["plots"][0]["crop"]=="cabbage"
                p=await world_action("parking",{"type":"join","revision":0}); assert p["own"]["spaces"]==3
                c=await world_action("charging",{"type":"join","revision":0}); assert c["own"]["spaces"]==3 and c["cars"][0]["name"]=="老头乐"
                print("Offline eight worlds: real shared state and all static assets OK",flush=True)
                assert db.conn.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        finally:
            await svc.stop()
            await engine.cas.close()
            await llm.close()
            db.close()

if __name__=="__main__":asyncio.run(main())
