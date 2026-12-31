"""LOCAL TEST ONLY: real game API + synthetic bot identities; no Telegram requests."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

# When directly invoked from tests/.
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from aiohttp import web
from adkiller.config import AppConfig
from adkiller.storage import Storage
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.games_store import KINDS
from adkiller.worlds_store import WORLD_KINDS
import time

TOKEN="12345:synthetic"
GROUPS=(-10023456,-10034567,-10045678,-10056789,-10067890,-10078901)


async def main():
    with tempfile.TemporaryDirectory() as td:
        db=Storage(td+"/fixture.db")
        llm=UniversalAIClient("","","")
        engine=GuardEngine(AppConfig(telegram_bot_token=TOKEN,owner_ids={1}),db,llm)
        build_application(engine,TOKEN)
        service=engine.games
        class Bot:
            username="FixtureBot"
            async def get_chat_member(self,cid,uid):
                return NS(user=NS(id=uid,is_bot=False),
                          status="member" if cid in GROUPS and 1<=uid<=4 else "left")
        service.bot=Bot()
        service.web_url="https://game.example/games/"
        engine.ops_v22.store.set_rollout("games","public")
        for cid in GROUPS:
            engine.get_group_settings(cid,"Synthetic group")
            db.games.configure(cid,enabled=True,seconds=90)
            for kind in KINDS:db.games.configure(cid,kind=kind,kind_enabled=True)
        engine.ops_v22.store.set_rollout("worlds","public")
        for cid in GROUPS[:5]:
            service.worlds.store.configure(cid,"lobby",True)
            for kind in WORLD_KINDS:service.worlds.store.configure(cid,kind,True)
        now=time.time()
        for kind,key in (("beast","start_training"),("chess","round"),("planet","start"),("farm","pace_fast")):
            service.worlds.store.admin(kind,key,now)
        runner=web.AppRunner(service.application(),access_log=None)
        await runner.setup()
        await web.TCPSite(runner,"127.0.0.1",0).start()
        service.runner=runner
        print(json.dumps({"port":runner.addresses[0][1]}),flush=True)
        try:await asyncio.Event().wait()
        finally:
            await service.stop()
            await engine.cas.close()
            await llm.close()
            db.close()

if __name__=="__main__":asyncio.run(main())
