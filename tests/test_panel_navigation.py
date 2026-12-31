"""Real menu builders and callback routing: no stranded management views."""
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import Chat, User, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.storage import Storage
from adkiller import panel, appeal_panel, impersonation, moderation_v22, review_diagnosis, games_panel, worlds_panel, job_panel, module_roles
from adkiller.community_extensions import FEATURES, InputDraft
from adkiller.community_panel import Draft
from adkiller.shop_panel import Session
from adkiller.ops_alerts import center_view

CID=-10098765
OTHER=-10098766

class NavigationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.db=Storage(tmp.name+"/test.db");self.addCleanup(self.db.close)
        llm=UniversalAIClient("","","");self.addAsyncCleanup(llm.close)
        self.engine=GuardEngine(AppConfig(telegram_bot_token="123:synthetic",owner_ids={1}),self.db,llm)
        self.addAsyncCleanup(self.engine.cas.close);self.app=build_application(self.engine,"123:synthetic")
        for cid in (CID,OTHER):self.engine.get_group_settings(cid,"导航测试群")
        self.gs=self.engine.get_group_settings(CID)
        async def member(cid,uid):
            return NS(user=NS(id=uid,is_bot=False),status="creator" if uid==1 else "member",
                      can_delete_messages=uid==1,can_restrict_members=uid==1,can_pin_messages=uid==1)
        self.bot=NS(username="FixtureBot",id=777,get_chat_member=AsyncMock(side_effect=member),
                    get_chat_administrators=AsyncMock(return_value=[]),send_message=AsyncMock(return_value=NS(message_id=999)),
                    edit_message_text=AsyncMock(),delete_message=AsyncMock(return_value=True))
        self.ctx=NS(application=self.app,bot=self.bot,args=[])
        self.ext=self.engine.community_extensions;self.wb=self.app.bot_data["workbench"]
        self.samples=self.app.bot_data["sample_actions"];self.community=self.app.bot_data["community"]
        self.cp=self.app.bot_data["community_panel"];self.shop=self.community.shop_panel
        self.ops=self.engine.ops_v22
        self.engine.games.bot=self.bot
        self.engine.games.web_url="https://game.example/games/";self.engine.games.runner=object()
        for group in (CID,OTHER):
            for feature in ("shop","raffle"):self.db.addons.set_enabled(group,feature,True)
        for f in ("community","jobs","commerce","workbench","moderation","games","worlds"):
            if f in __import__('adkiller.ops_v22',fromlist=['FEATURES']).FEATURES:
                self.ops.store.set_rollout(f,"public")

    def callbacks(self,view):
        kb=view[1]
        rows=kb.inline_keyboard if isinstance(kb,InlineKeyboardMarkup) else kb
        return [(b.text,b.callback_data) for row in rows for b in row if b.callback_data]
    def assert_target(self,view,target):
        self.assertIn(target,[c for _,c in self.callbacks(view)])
        if not target.startswith(("cfg:","nav:","stats:","brand:","aiconf:")):
            self.assertTrue(any(h.pattern is not None and h.pattern.match(target) for h in self.app.handlers[0] if isinstance(h,CallbackQueryHandler)),target)
    async def click(self,data,uid=1,chat=None,mid=101,text=None,delete=True):
        chat=chat or Chat(uid,"private")
        msg=NS(chat=chat,message_id=mid,photo=None,reply_text=AsyncMock(return_value=NS(message_id=102)),
               delete=AsyncMock(return_value=delete),message_thread_id=None,text=text)
        q=NS(data=data,from_user=User(uid,"导航",False),message=msg,answer=AsyncMock(),edit_message_text=AsyncMock())
        for h in self.app.handlers[0]:
            if isinstance(h,CallbackQueryHandler) and (h.pattern is None or h.pattern.match(data)):
                await h.callback(NS(callback_query=q),self.ctx)
                return q
        self.fail("Unrouted "+data)

    def test_all_management_roots_and_subpages_have_a_real_target(self):
        cfg=f"cfg:open:{CID}"
        # Main owner/dashboard and its core group settings.
        cases=[
            ("private root",panel.build_start_dashboard(self.engine,1),"nav:close"),
            ("group config",panel.build_panel_view(self.engine,self.gs),f"cfg:close:{CID}"),
            ("private group config",panel.build_panel_view(self.engine,self.gs,private=True),"nav:private"),
            ("AI config",panel.build_ai_config_view(self.engine),"aiconf:back"),
            ("backup",panel.build_backup_view(self.engine),"aiconf:menu"),
            ("branding",panel.build_branding_view(self.engine),"brand:back"),
            ("stats",panel.build_stats_view(self.engine),"stats:back"),
            ("logs",panel.build_log_view(self.engine,self.gs),cfg),
            ("exempts",panel.build_exempts_view(self.engine,self.gs),cfg),
            ("announce",panel.build_announce_view(self.engine,self.gs),cfg),
            ("budget",panel.build_budget_view(self.engine,self.gs),cfg),
            ("rate",panel.build_rate_view(self.engine,self.gs),cfg),
            ("diagnosis",review_diagnosis.view(self.engine,CID),cfg),
            ("impersonation",impersonation.panel_view(self.engine,CID),cfg),
            ("appeal",appeal_panel.build_view(self.engine,CID),cfg),
            ("appeal list",appeal_panel.pending_view(self.engine,CID),f"cfg:appeal_menu:{CID}"),
            ("appeal stale record",appeal_panel.case_view(self.engine,CID,"0123456789abcdef"),f"cfg:appeal_pending_0:{CID}"),
            ("moderation",moderation_v22._home(self.engine,CID,self.bot),cfg),
            ("tier receipts",moderation_v22._tier_receipts(self.engine,CID),f"mv22:{CID}:home"),
            ("text records",moderation_v22._text_records(self.engine,CID),f"mv22:{CID}:home"),
            ("sample tests",moderation_v22._samples(self.engine,CID),f"mv22:{CID}:home"),
            ("workbench",self.wb.build_home(CID),cfg),
            ("reports",self.wb.build_reports(CID,0),f"wb:home:{CID}"),
            ("recent logs",self.wb.build_logs(CID,0),f"wb:home:{CID}"),
            ("pending appeals",self.wb.build_appeals(CID,0),f"wb:home:{CID}"),
            ("sample queue",self.samples.queue_view(1),"nav:private"),
            ("sample history",self.samples.history_view(CID),f"cfg:sample_menu:{CID}"),
            ("community",self.ext._admin_render(CID),f"ce:back:{CID}"),
            ("points",self.ext.points.admin_view(CID),f"ce:admin:{CID}"),
            ("points pending",self.ext.points.admin_view(CID,"pending"),f"ce:pa:{CID}:home"),
            ("jobs",job_panel._view(self.community.jobs,self.db.addons.shop,CID),cfg),
            ("jobs raffle",job_panel._view(self.community.jobs,self.db.addons.shop,CID,"raffle"),f"jobs:home:{CID}"),
            ("jobs shop",job_panel._view(self.community.jobs,self.db.addons.shop,CID,"shop"),f"jobs:home:{CID}"),
            ("games",games_panel.panel_view(self.engine,CID),cfg),
            ("game rooms",games_panel.rooms_view(self.engine.games,CID),f"games:home:{CID}"),
            ("GD rules",games_panel.gd_view(self.engine.games,CID),f"games:home:{CID}"),
            ("worlds",worlds_panel.panel_view(self.engine.games.worlds,CID,True),cfg),
            ("world global",worlds_panel.global_view(self.engine.games.worlds,CID,"farm"),f"worlds:home:{CID}"),
            ("ops",self.ops.home(CID,1),cfg),
            ("templates",self.ops._template_menu(CID,1),f"ox:home:{CID}"),
            ("pilot",self.ops._pilot_menu(CID,1),f"ox:home:{CID}"),
            ("pilot detail",self.ops._feature_menu(CID,1,"games"),f"ox:pilot:{CID}"),
            ("backup",self.ops._backup_menu(CID),f"ox:home:{CID}"),
            ("cost",self.ops._cost_view(CID),f"ox:home:{CID}"),
            ("alerts",center_view(self.ops.alerts,CID,CID,True),f"ox:home:{CID}"),
            ("migration",self.engine.group_migrations.listing(),"aiconf:back"),
            ("module roles",module_roles._home(module_roles.roles_store(self.engine),CID),cfg),
        ]
        for feature in FEATURES:
            cases.append((feature,self.ext._admin_render(CID,feature),f"ce:admin:{CID}"))
        for kind in __import__('adkiller.worlds_store',fromlist=['WORLD_KINDS']).WORLD_KINDS:
            cases.append((kind,worlds_panel.global_view(self.engine.games.worlds,CID,kind),f"worlds:home:{CID}"))
        for page in ("tasks","history","task","claim"):
            cases.append((page,self.ext.points.admin_view(CID,page),f"ce:pa:{CID}:home"))
        for name,view,target in cases:
            with self.subTest(name=name):self.assert_target(view,target)

    async def test_compact_root_and_every_original_action_is_reachable(self):
        # This exact inventory is the complete old /config action set.
        old={"mode","score","antiraid","vision","gray","cas","captcha","flood",
             "swarm","edited","malware","viabot","service","announce_menu",
             "localrules","exempts","community_shop","community_raffle",
             "shop_panel","raffle_panel","log_menu","reprobe","budget_menu",
             "cache_menu","rate_menu","diagnosis_menu","games","worlds","imp_menu",
             "appeal_menu","sample_menu","mv22","wb","ce","jobs","ox","roles"}
        for chat in (Chat(CID,"supergroup"),Chat(1,"private")):
            private=chat.type=="private"
            q=await self.click(f"cfg:open:{CID}",chat=chat)
            text=q.edit_message_text.call_args.args[0]
            self.assertLess(len(text.splitlines()),14)
            markup=q.edit_message_text.call_args.kwargs["reply_markup"]
            self.assertLessEqual(len(markup.inline_keyboard),8)
            found=set()
            for b in (b for row in markup.inline_keyboard for b in row):
                key=panel._config_button_key(b)
                if key in old:found.add(key)
            self.assertEqual(found,{"mode","score","antiraid"})
            for category in panel.CONFIG_CATEGORIES:
                data=f"cfg:cat_{category}:{CID}"
                self.assert_target((None,markup),data)
                q=await self.click(data,chat=chat)
                sub=q.edit_message_text.call_args.kwargs["reply_markup"]
                self.assertIn(panel.CONFIG_CATEGORIES[category][0],q.edit_message_text.call_args.args[0])
                self.assert_target((None,sub),f"cfg:open:{CID}")
                for row in sub.inline_keyboard:
                    for b in row:
                        key=panel._config_button_key(b)
                        if key in old:
                            self.assertNotIn(key,found)
                            found.add(key)
                            self.assertLessEqual(len(b.callback_data.encode()),64)
                            self.assertTrue(any(h.pattern is None or h.pattern.match(b.callback_data)
                                                for h in self.app.handlers[0] if isinstance(h,CallbackQueryHandler)))
                self.assert_target((None,sub),f"cfg:close:{CID}")
                await self.click(f"cfg:open:{CID}",chat=chat)
            self.assertEqual(found,old)
            q=await self.click(f"cfg:detail:{CID}",chat=chat)
            detail=q.edit_message_text.call_args.args[0]
            for term in ("今日 CAS 请求","首句审核","重新入群审核","编辑与会话保护",
                         "重启恢复","验证通过","当前引擎","今日 Token","审计日志","群主题"):
                self.assertIn(term,detail)
            self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),f"cfg:open:{CID}")
            root=await self.click(f"cfg:open:{CID}",chat=chat)
            private_back=any(c=="nav:private" for _,c in self.callbacks((None,root.edit_message_text.call_args.kwargs["reply_markup"])))
            self.assertEqual(private_back,private)

    async def test_category_toggle_and_back_preserve_real_state_and_scope(self):
        for category,action,field in (("review","vision","vision_enabled"),("security","flood","anti_flood"),
                                      ("audit","service","clean_service_msgs")):
            previous=getattr(self.engine.get_group_settings(CID),field)
            untouched=getattr(self.engine.get_group_settings(OTHER),field)
            q=await self.click(f"cfg:{action}:{CID}",chat=Chat(1,"private"))
            self.assertNotEqual(getattr(self.engine.get_group_settings(CID),field),previous)
            self.assertEqual(getattr(self.engine.get_group_settings(OTHER),field),untouched)
            self.assertIn(panel.CONFIG_CATEGORIES[category][0],q.edit_message_text.call_args.args[0])
            self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),f"cfg:open:{CID}")
            q=await self.click(f"cfg:{action}:{CID}",chat=Chat(OTHER,"supergroup"))
            q.edit_message_text.assert_not_awaited()
            self.assertNotEqual(getattr(self.engine.get_group_settings(CID),field),previous)
        original=self.db.addons.enabled(CID,"shop")
        q=await self.click(f"cfg:community_shop:{CID}",chat=Chat(CID,"supergroup"))
        self.assertEqual(self.db.addons.enabled(CID,"shop"),not original)
        self.assertIn("娱乐与群运营",q.edit_message_text.call_args.args[0])
        old_score=self.engine.get_group_settings(CID).spam_score
        q=await self.click(f"cfg:score:{CID}",chat=Chat(CID,"supergroup"))
        self.assertNotEqual(self.engine.get_group_settings(CID).spam_score,old_score)
        self.assertIn("管理面板",q.edit_message_text.call_args.args[0])
        self.engine.set_admin_input_state(1,1,OTHER,"announce_template",101)
        await self.click(f"cfg:cat_audit:{CID}")
        self.assertEqual(self.engine.pending_admin_input[(1,1)].target_group_id,OTHER)
        self.engine.set_admin_input_state(1,1,CID,"announce_template",101)
        await self.click(f"cfg:cat_audit:{CID}")
        self.assertNotIn((1,1),self.engine.pending_admin_input)

    async def test_private_game_controls_and_module_permissions(self):
        # Only live admins with the community module may edit games, even from
        # the valid private root; wrong group/chat/member still denied.
        self.engine.games.store.configure(CID,enabled=False)
        self.engine.games.worlds.store.configure(CID,"lobby",False)
        for prefix,op in (("games","toggle"),("worlds","enable")):
            data=f"{prefix}:home:{CID}"
            q=await self.click(data)
            self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),f"cfg:cat_community:{CID}")
            q=await self.click(data,chat=Chat(OTHER,"supergroup"));q.edit_message_text.assert_not_awaited()
            q=await self.click(data,chat=Chat(2,"private"));q.edit_message_text.assert_not_awaited()
            q=await self.click(data,uid=2);q.edit_message_text.assert_not_awaited()
            q=await self.click(f"{prefix}:{op}:{CID}")
            q.edit_message_text.assert_awaited_once()
        self.assertTrue(self.engine.games.store.settings(CID)[0])
        self.assertTrue(self.engine.games.worlds.store.settings(CID)[0])
        async def member(cid,uid):
            return NS(user=NS(id=uid,is_bot=False),status="creator" if uid==1 else "administrator",
                      can_delete_messages=True,can_restrict_members=True)
        self.bot.get_chat_member.side_effect=member
        self.db.module_roles.set_enabled(CID,True)
        self.db.module_roles.set_role(CID,2,"review",True)
        q=await self.click(f"cfg:cat_community:{CID}",uid=2)
        q.edit_message_text.assert_awaited_once()  # category itself is navigation
        q=await self.click(f"games:toggle:{CID}",uid=2)
        q.edit_message_text.assert_not_awaited()
        self.assertTrue(self.engine.games.store.settings(CID)[0])
        self.db.module_roles.set_role(CID,2,"community",True)
        q=await self.click(f"games:toggle:{CID}",uid=2)
        q.edit_message_text.assert_awaited_once()
        self.assertFalse(self.engine.games.store.settings(CID)[0])
        q=await self.click(f"cfg:mode:{CID}",uid=2)
        q.edit_message_text.assert_not_awaited()  # category access never grants config rights
        q=await self.click(f"cfg:cat_review:{CID}",uid=3,chat=Chat(4,"private"))
        q.edit_message_text.assert_not_awaited()

    async def test_community_back_real_callback_clears_only_same_group_draft(self):
        actor=1;key=(actor,actor)
        self.ext.pending[key]=InputDraft("0123456789ab","resources","resource",CID,actor,actor,None,777,time.monotonic()+60,0)
        q=await self.click(f"ce:back:{CID}")
        self.assertNotIn(key,self.ext.pending)
        self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),"nav:private")
        self.ext.pending[key]=InputDraft("1123456789ab","resources","resource",OTHER,actor,actor,None,778,time.monotonic()+60,0)
        await self.click(f"ce:back:{CID}")
        self.assertEqual(self.ext.pending[key].chat,OTHER)

    async def test_private_return_renders_safe_owner_or_member_home(self):
        q=await self.click("nav:private",1)
        self.assertIn("欢迎使用",q.edit_message_text.call_args.args[0])
        q=await self.click("nav:private",2)
        self.assertNotIn("运行状态",q.edit_message_text.call_args.args[0])
        self.assertNotIn("API Key",q.edit_message_text.call_args.args[0])
        q=await self.click("nav:private",1,Chat(CID,"supergroup"))
        q.edit_message_text.assert_not_awaited()
        q=await self.click("nav:close",1)
        q.message.delete.assert_awaited_once()

    async def test_root_returns_through_actual_config_handler(self):
        for builder in (self.wb.build_home(CID),impersonation.panel_view(self.engine,CID),
                        job_panel._view(self.community.jobs,self.db.addons.shop,CID)):
            self.assert_target(builder,f"cfg:open:{CID}")
            q=await self.click(f"cfg:open:{CID}")
            self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),"nav:private")
        q=await self.click(f"mv22:{CID}:home")
        self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),f"cfg:open:{CID}")
        q=await self.click(f"cfg:sample_menu:{CID}")
        self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),f"cfg:open:{CID}")

    async def test_draft_and_shop_returns_are_owner_bound(self):
        for feature,stage in (("raffle","home"),("shop","list")):
            token="abc123456789"
            d=Draft(token,feature,CID,"测试群",None,1,1,panel_id=101,stage=stage)
            self.cp.drafts[token]=d
            self.assert_target(self.cp.render(d),f"cp:{token}:backcfg")
            q=await self.click(f"cp:{token}:backcfg",uid=2)
            self.assertIn(token,self.cp.drafts);q.edit_message_text.assert_not_awaited()
            q=await self.click(f"cp:{token}:backcfg")
            self.assertNotIn(token,self.cp.drafts)
            self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),"nav:private")
        token="def123456789"
        session=Session(token,CID,1,True,panel=101)
        self.shop.sessions[token]=session
        self.assert_target(self.shop.render(session),f"sx:{token}:backcfg")
        q=await self.click(f"sx:{token}:backcfg",uid=2)
        self.assertIn(token,self.shop.sessions);q.edit_message_text.assert_not_awaited()
        q=await self.click(f"sx:{token}:backcfg")
        self.assertNotIn(token,self.shop.sessions)
        self.assert_target((None,q.edit_message_text.call_args.kwargs["reply_markup"]),"nav:private")

    async def test_close_only_bound_panel_and_safe_preview(self):
        token="abc123456789"
        d=Draft(token,"raffle",CID,"测试群",None,1,1,panel_id=101,stage="home")
        self.cp.drafts[token]=d
        q=await self.click(f"cp:{token}:close",uid=2)
        q.message.delete.assert_not_awaited();self.assertIn(token,self.cp.drafts)
        # Even after the feature is turned off, the owner may dismiss their own UI.
        self.db.addons.set_enabled(CID,"raffle",False)
        q=await self.click(f"cp:{token}:close")
        q.message.delete.assert_awaited_once();self.assertNotIn(token,self.cp.drafts)
        token="def123456789"
        self.shop.sessions[token]=Session(token,CID,1,True,panel=101)
        q=await self.click(f"sx:{token}:close",uid=2)
        q.message.delete.assert_not_awaited();self.assertIn(token,self.shop.sessions)
        q=await self.click(f"sx:{token}:close",delete=False)
        q.message.delete.assert_awaited_once();q.edit_message_text.assert_awaited_once()
        self.assertNotIn(token,self.shop.sessions)
        q=await self.click("ce:previewclose",uid=1,chat=Chat(CID,"supergroup"))
        q.message.delete.assert_not_awaited()
        q=await self.click("ce:previewclose")
        q.message.delete.assert_awaited_once()

    async def test_sample_queue_refresh_is_in_place_not_duplicate(self):
        q=await self.click("sample:queue:0",text="🔬 样本确认队列 · 待确认 0 条")
        q.edit_message_text.assert_awaited_once()
        q.message.reply_text.assert_not_awaited()
        q=await self.click("sample:queue:0",text="🔬 样本 #1 · 已加入独立待确认队列")
        q.message.reply_text.assert_awaited_once()
        q.edit_message_text.assert_not_awaited()
