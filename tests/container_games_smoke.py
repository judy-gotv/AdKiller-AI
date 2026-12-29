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
        for kind in KINDS:db.games.configure(CID,kind=kind)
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
                async def op(uid,action,**data):
                    async with client.post(base+"api",json={"op":action,"chat_id":str(CID),**data},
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
                assert db.conn.execute("PRAGMA quick_check").fetchone()[0]=="ok"
        finally:
            await svc.stop()
            await engine.cas.close()
            await llm.close()
            db.close()

if __name__=="__main__":asyncio.run(main())
