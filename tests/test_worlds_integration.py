"""Integrated admission, Telegram callbacks, world scope, and real HTTP API."""
import json
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from aiohttp import ClientSession, web
from telegram import Chat,User
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.storage import Storage
from adkiller.games_web import verify_init_data
from adkiller.worlds_store import WORLD_KINDS
from adkiller.worlds_panel import callback, worlds_start
from adkiller.group_migration import GLOBAL, SCOPED
from test_games_service import signed,TOKEN

A,B,C=-100010,-100020,-100030


class WorldsIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.db=Storage(self.tmp.name+'/app.db');self.addCleanup(self.db.close)
        llm=UniversalAIClient('','','');self.addAsyncCleanup(llm.close)
        self.engine=GuardEngine(AppConfig(telegram_bot_token=TOKEN,owner_ids={1}),self.db,llm);self.addAsyncCleanup(self.engine.cas.close)
        self.app=build_application(self.engine,TOKEN);self.games=self.engine.games;self.world=self.games.worlds
        self.members={A:{1,2,3},B:{1,2,4},C:{1,2}}
        async def member(cid,uid):
            return NS(user=NS(id=uid,is_bot=False),status='creator' if uid==1 else 'administrator' if uid==2 and uid in self.members.get(cid,set()) else 'member' if uid in self.members.get(cid,set()) else 'left',can_restrict_members=uid in {1,2})
        self.bot=NS(username='FixtureBot',get_chat_member=AsyncMock(side_effect=member));self.games.bot=self.bot
        self.games.web_url='https://game.example/games/';self.games.runner=object();self.ctx=NS(application=self.app,bot=self.bot,args=[])
        for cid in self.members:self.engine.get_group_settings(cid,'synthetic')

    def enable(self,cid,*modes):
        self.world.store.configure(cid,'lobby',True)
        for k in WORLD_KINDS:self.world.store.configure(cid,k,k in modes)

    async def op(self,cid,uid,op,**data):
        return await self.games.dispatch({'op':op,'chat_id':str(cid),**data},uid,'Synthetic')

    async def test_shareable_world_invites_and_private_fallback(self):
        for kind in WORLD_KINDS:
            data=await self.op(A,1,'world_view',kind=kind)
            self.assertEqual(data['invite_url'],f'https://t.me/FixtureBot?start=worlds_{-A}_{kind}')
            self.assertEqual(data['friend_invite_url'],'')
            self.assertEqual(data['guild_invite_url'],'')
        for kind in ('friendfarm','parking','charging'):
            self.games.invites.main_available=True
            self.games.invites.set(A,'direct',True)
            first=await self.op(A,1,'world_action',kind=kind,action={'type':'join','revision':0})
            code=first['state']['own'].get('invite') or first['state']['own']['code']
            payload=f'worlds_{-A}_{kind}_f_{code}'
            self.assertEqual(first['friend_invite_url'],f'https://t.me/FixtureBot?startapp={payload}')
            self.assertLessEqual(len(payload),64)
            msg=NS(chat=Chat(2,'private'),reply_text=AsyncMock())
            self.ctx.args=[payload]
            await worlds_start(NS(message=msg,effective_user=User(2,'P',False)),self.ctx)
            url=msg.reply_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].web_app.url
            self.assertEqual(url,f'https://game.example/games/worlds/?chat={A}&ui=7&kind={kind}&invite=f_{code}')
            second=await self.op(A,2,'world_action',kind=kind,action={'type':'join','revision':0})
            # No friendship on merely opening the invitation or creating a profile.
            self.assertFalse(second['state']['friends'])
            self.assertFalse(second['state']['requests'])
            self.assertNotEqual(second['friend_invite_url'],first['friend_invite_url'])
            current=await self.op(A,1,'world_view',kind=kind)
            await self.op(A,1,'world_action',kind=kind,action={'type':'rotate_invite' if kind=='friendfarm' else 'rotate_code','revision':current['state']['revision']})
            with self.assertRaises(ValueError):
                await self.op(A,2,'world_action',kind=kind,action={'type':'friend','code':code,'revision':second['state']['revision']})
            now=await self.op(A,1,'world_view',kind=kind)
            new=now['state']['own'].get('invite') or now['state']['own']['code']
            self.assertNotEqual(now['friend_invite_url'],first['friend_invite_url'])
            requested=await self.op(A,2,'world_action',kind=kind,action={'type':'friend','code':new,'revision':second['state']['revision']})
            self.assertFalse(requested['state']['friends'])
            self.assertEqual(len(requested['state']['outgoing']),1)
            received=await self.op(A,1,'world_view',kind=kind)
            accepted=await self.op(A,1,'world_action',kind=kind,action={'type':'accept','alias':received['state']['requests'][0]['alias'],'revision':received['state']['revision']})
            self.assertEqual(len(accepted['state']['friends']),1)
        state=await self.op(A,1,'world_view',kind='friendfarm')
        guild=await self.op(A,1,'world_action',kind='friendfarm',action={'type':'guild_create','revision':state['state']['revision']})
        code=guild['state']['guild']['code']
        self.assertEqual(guild['guild_invite_url'],f'https://t.me/FixtureBot?startapp=worlds_{-A}_friendfarm_g_{code}')
        self.assertFalse((await self.op(A,2,'world_view',kind='friendfarm'))['guild_invite_url'])
        s2=await self.op(A,2,'world_view',kind='friendfarm')
        joined=await self.op(A,2,'world_action',kind='friendfarm',action={'type':'guild_join','code':code,'revision':s2['state']['revision']})
        self.assertEqual(joined['state']['guild']['members'],2)
        msg=NS(chat=Chat(2,'private'),reply_text=AsyncMock())
        self.ctx.args=[f'worlds_{-A}_parking_g_{code}']
        await worlds_start(NS(message=msg,effective_user=User(2,'P',False)),self.ctx)
        self.assertNotIn('reply_markup',msg.reply_text.call_args.kwargs)

    async def test_worlds_default_open_and_cross_group_sharing(self):
        self.assertEqual({x["id"] for x in (await self.op(A,1,'world_lobby'))['kinds']},set(WORLD_KINDS))
        self.assertEqual({x["id"] for x in (await self.op(B,1,'world_lobby'))['kinds']},set(WORLD_KINDS))
        self.enable(A,'farm');self.enable(B,'farm')
        self.games.store.configure(B,enabled=False)
        self.engine.ops_v22.store.set_rollout('worlds','off')
        with self.assertRaises(ValueError):await self.op(A,1,'world_lobby')
        self.engine.ops_v22.store.set_rollout('worlds','pilot')
        self.engine.ops_v22.store.set_group_flag(A,'worlds','admitted',True)
        with self.assertRaises(ValueError):await self.op(B,1,'world_lobby')
        self.engine.ops_v22.store.set_group_flag(B,'worlds','admitted',True)
        self.assertEqual([x['id'] for x in (await self.op(A,1,'world_lobby'))['kinds']],['farm'])
        result=await self.op(A,1,'world_action',kind='farm',action={'type':'join','role':'farm','revision':0})
        self.assertEqual(result['state']['role'],'farm')
        other=await self.op(B,1,'world_view',kind='farm')
        self.assertEqual(other['state']['role'],'farm')
        with self.assertRaises(ValueError):await self.op(B,1,'world_action',kind='farm',action={'type':'join','role':'farm','revision':0})
        result=await self.op(B,4,'world_action',kind='farm',action={'type':'join','role':'restaurant','revision':0})
        self.assertEqual(result['state']['role'],'restaurant')
        self.assertEqual((await self.op(A,1,'world_view',kind='farm'))['state']['shared']['teams']['restaurant'],1)
        with self.assertRaises(ValueError):await self.op(A,4,'world_action',kind='farm',action={'type':'join','role':'restaurant','revision':0})
        self.world.store.configure(A,'lobby',False)
        with self.assertRaises(ValueError):await self.op(A,1,'world_view',kind='farm')
        self.assertEqual((await self.op(B,1,'world_view',kind='farm'))['state']['role'],'farm')
        with self.assertRaises(ValueError):await self.op(B,1,'world_view',kind='chess')
        self.assertFalse(self.games.active(B)) # entirely independent of card lobby

    async def click(self,uid,data):
        q=NS(data=data,from_user=User(uid,'P',False),message=NS(chat=Chat(A,'supergroup')),answer=AsyncMock(),edit_message_text=AsyncMock())
        await callback(NS(callback_query=q),self.ctx);return q

    async def test_panel_permissions_and_one_time_owner_confirm(self):
        q=await self.click(2,f'worlds:enable:{A}');self.assertTrue(self.world.store.settings(A)[0]);q.answer.assert_awaited()
        q=await self.click(2,f'worlds:on:{A}:planet');self.assertIn('planet',self.world.store.settings(A)[1])
        q=await self.click(2,f'worlds:admin:{A}:planet');self.assertIn('仅机器人所有者',q.answer.call_args.args[0])
        q=await self.click(1,f'worlds:ask:{A}:planet:start');kb=q.edit_message_text.call_args.kwargs['reply_markup'];confirmation=kb.inline_keyboard[0][0].callback_data
        q=await self.click(2,confirmation);self.assertIn('仅机器人所有者',q.answer.call_args.args[0])
        await self.click(1,confirmation)
        self.assertEqual(self.world.store.view('planet',1,time.time())['season']['status'],'active')
        q=await self.click(1,confirmation);self.assertIn('已过期',q.answer.call_args.args[0])

    async def test_owner_lifecycle_confirmation_targets_original_event(self):
        now=time.time();ws=self.world.store
        ws.admin('beast','start_training',now)
        label,token=ws.admin_offer('beast','cancel',now)
        event=ws.view('beast',1,now)
        e,_=ws.action('beast',1,{'op':'join','event_id':event['event_id']},now)
        ws.action('beast',1,{'op':'couplet','event_id':e['event_id'],'ticket':e['self']['ticket']},now)
        # New HP totals are not a different event; owner can still cancel it.
        ws.admin('beast','cancel',now,expected_snapshot=token)
        ws.admin('beast','start_training',now+1)
        with self.assertRaises(ValueError):ws.admin('beast','cancel',now+1,expected_snapshot=token)
        self.assertEqual(ws.view('beast',1,now+1)['phase'],'prep')

    async def test_http_signature_routes_and_private_entry(self):
        self.engine.ops_v22.store.set_rollout('worlds','public');self.enable(A,*WORLD_KINDS)
        runner=web.AppRunner(self.games.application(),access_log=None);await runner.setup();await web.TCPSite(runner,'127.0.0.1',0).start()
        self.addAsyncCleanup(runner.cleanup)
        base=f'http://127.0.0.1:{runner.addresses[0][1]}/games/'
        async with ClientSession() as c:
            async with c.get(base+'worlds/') as r:self.assertEqual(r.status,200);self.assertIn('worlds.js?v=7',await r.text())
            for k in WORLD_KINDS:
                for ext in ('js','css'):
                    async with c.get(base+f'worlds/world_{k}.{ext}?v=7') as r:self.assertEqual(r.status,200);self.assertGreater(len(await r.read()),100)
            async with c.get(base+'worlds/worlds.py') as r:self.assertEqual(r.status,404)
            for signature,expect in [('',401),(signed(8),400),(signed(1),200)]:
                async with c.post(base+'api',json={'op':'world_lobby','chat_id':str(A)},headers={'X-Telegram-Init-Data':signature,'Origin':'https://game.example'}) as r:
                    self.assertEqual(r.status,expect);body=await r.json()
                    if expect==200:self.assertEqual(len(body['kinds']),8)
        msg=NS(chat=Chat(1,'private'),reply_text=AsyncMock());self.ctx.args=['worlds_'+str(-A)]
        await worlds_start(NS(message=msg,effective_user=User(1,'P',False)),self.ctx)
        self.assertEqual(msg.reply_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].web_app.url,f'https://game.example/games/worlds/?chat={A}&ui=7')

    async def test_schema_group_scope_and_existing_game_storage(self):
        self.enable(A,*WORLD_KINDS)
        names={r[0] for r in self.db.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        self.assertIn('world_group_settings',SCOPED)
        for name in names:
            if name.startswith(('wf_','beast_world_','wc_','wp_','wi_','pk_','ch_')):
                self.assertIn(name,GLOBAL)
                columns={r[1] for r in self.db.conn.execute('PRAGMA table_info('+name+')')}
                self.assertFalse(columns&{'chat_id','chat','group_id','cid'})
        self.assertEqual(self.db.conn.execute('PRAGMA quick_check').fetchone()[0],'ok')
