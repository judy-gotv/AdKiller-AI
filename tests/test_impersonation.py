import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram.error import NetworkError

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.impersonation import match_profiles
from adkiller.llm import UniversalAIClient
from adkiller.panel import build_panel_view, handle_callback
from adkiller.storage import Storage
from test_adkiller import _fake_msg


CID, OTHER = -1001, -1002
ADMIN = 42
RECIPIENT = 43


def profile(uid, name, username=""):
    return NS(id=uid, is_bot=False, full_name=name, first_name=name, username=username)


def member(user, status="member", restrict=False):
    return NS(user=user, status=status, can_restrict_members=restrict, can_delete_messages=restrict, is_member=True)


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "db")
        self.storage = Storage(self.path)
        self.addCleanup(lambda: self.storage.close())
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.config = AppConfig(telegram_bot_token="test", owner_ids={999}, cas_api_key="")
        self.engine = GuardEngine(self.config, self.storage, self.llm)
        for cid in (CID,OTHER):
            gs = self.engine.get_group_settings(cid)
            gs.cas_enabled = False
            gs.anti_flood = False
            gs.swarm_guard = False
            gs.local_rules_enabled = False
            gs.first_message_only = False
            gs.announce_in_group = False
            self.storage.save_group(gs)
        self.profiles = {
            ADMIN: member(profile(ADMIN, "Alice Chen", "aliceteam"), "administrator", True),
            RECIPIENT: member(profile(RECIPIENT,"Group Manager","groupmanager"), "administrator", True),
            999: member(profile(999,"Owner"), "creator",True),
        }
        self.bot = NS(
            id=1, get_chat_administrators=AsyncMock(side_effect=self.admins),
            get_chat_member=AsyncMock(side_effect=self.membership),
            get_chat=AsyncMock(return_value=NS(photo=object(), bio="", personal_chat=None, linked_chat_id=None)),
            send_message=AsyncMock(return_value=NS(message_id=9)),
            delete_message=AsyncMock(return_value=True),
            restrict_chat_member=AsyncMock(return_value=True),
            ban_chat_member=AsyncMock(return_value=True),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine":self.engine}))

    async def admins(self,cid):
        return [m for m in self.profiles.values() if m.status in ("creator","administrator")] if cid == CID else []

    async def membership(self,cid,uid):
        return self.profiles.get(uid, member(profile(uid,"Unrelated")))

    def restart(self):
        self.storage.close()
        self.storage = Storage(self.path)
        self.engine = GuardEngine(self.config,self.storage,self.llm)
        self.ctx.application.bot_data["engine"] = self.engine

    async def panel(self, action, uid=RECIPIENT, private=True, chat_id=CID):
        q = NS(data=f"cfg:imp_{action}:{chat_id}",from_user=self.profiles.get(uid,member(profile(uid,"陌生用户"))).user,
               message=NS(chat=NS(id=uid if private else chat_id,type="private" if private else "supergroup"),
                          message_id=99),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=q),self.ctx)
        return q

    async def post(self, uid, name, username="", *, cid=CID, mid=11, current_member=None):
        event_user = profile(uid,name,username)
        self.profiles[uid] = current_member or member(event_user)
        msg = _fake_msg(chat_id=cid,msg_id=mid,user_id=uid,text="今天大家好")
        msg.from_user = event_user
        await self.engine.handle_message(NS(message=msg,edited_message=None),self.ctx)

    def records(self):
        return self.storage.conn.execute("SELECT * FROM impersonation_alerts ORDER BY id").fetchall()

    def assert_no_penalty(self):
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_live_panel_and_persistent_dedup(self):
        _, buttons = build_panel_view(self.engine,self.engine.get_group_settings(CID),page="audit")
        self.assertIn("cfg:imp_menu:-1001", [b.callback_data for row in buttons.inline_keyboard for b in row])
        self.assertFalse(self.engine.impersonation.route(CID).enabled)
        await self.post(100,"Ａlice Cｈen")
        self.assertEqual(self.records(),[])
        q = await self.panel("menu",private=False)
        self.assertEqual(self.bot.send_message.await_args.args[0],RECIPIENT)
        self.assertIn("绑定本人",str(self.bot.send_message.await_args.kwargs["reply_markup"]))
        await self.panel("enable",private=False)
        self.assertFalse(self.engine.impersonation.route(CID).enabled)
        q = await self.panel("enable")
        self.assertIn("已保存",q.answer.await_args.args[0])
        self.assertEqual(self.engine.impersonation.route(CID).recipient,RECIPIENT)
        self.bot.send_message.reset_mock()
        await self.post(101,"Ａlice Cｈen")
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0],RECIPIENT)
        self.assertIn("仅供人工核实",self.bot.send_message.await_args.args[1])
        self.assertEqual(self.records()[0]["delivery"],"sent")
        self.assert_no_penalty()
        self.restart()
        self.bot.send_message.reset_mock()
        await self.post(101,"Ａlice Cｈen",mid=12)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(len(self.records()),1)
        q = await self.panel("menu")
        self.assertIn("1 · 已发送 1",q.edit_message_text.await_args.args[0])
        await self.panel("disable")
        self.assertFalse(self.engine.impersonation.route(CID).enabled)
        self.assertEqual(self.engine.impersonation.route(CID).recipient,0)

    async def test_stale_candidate_actor_admin_target_renamed_and_recipient_demoted(self):
        await self.panel("enable")
        await self.post(102,"Not a match")
        self.bot.send_message.reset_mock()
        # Snapshot was populated while the actor was not on the roster. Fresh
        # Telegram identity says they are now an administrator.
        await self.post(103,"Alice Chen",current_member=member(profile(103,"Alice Chen"),"administrator",True))
        self.assertEqual(self.records(),[])
        self.profiles[ADMIN] = member(profile(ADMIN,"Now renamed","newname"),"administrator",True)
        await self.post(104,"Alice Chen",mid=12)
        self.assertEqual(self.records(),[])
        self.profiles[ADMIN] = member(profile(ADMIN,"Alice Chen","aliceteam"),"administrator",True)
        self.profiles[RECIPIENT] = member(profile(RECIPIENT,"Group Manager","groupmanager"),"member")
        await self.post(105,"Alice Chen",mid=13)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual([r["delivery"] for r in self.records()],["recipient_unavailable"])
        self.assert_no_penalty()

    async def test_trial_whitelist_owner_and_group_isolation(self):
        await self.panel("enable")
        gs = self.engine.get_group_settings(CID)
        gs.dry_run = True
        self.storage.save_group(gs)
        self.bot.send_message.reset_mock()
        await self.post(106,"Alice Chen")
        self.assertEqual([r["delivery"] for r in self.records()],["trial"])
        self.bot.send_message.assert_not_awaited()
        gs.dry_run = False
        gs.exempt_trusted = False
        gs.exempt_owners = False
        self.storage.save_group(gs)
        self.storage.trust_user(CID,107)
        await self.post(107,"Alice Chen",mid=12)
        await self.post(999,"Alice Chen",mid=13)
        await self.post(108,"Alice Chen",cid=OTHER)
        self.assertEqual(len(self.records()),1)
        await self.post(106,"Alice Chen",mid=14)
        self.assertEqual([r["delivery"] for r in self.records()],["trial","sent"])
        self.assert_no_penalty()

    async def test_transport_unknown_never_replayed_and_disabled_race(self):
        await self.panel("enable")
        self.bot.send_message.side_effect = NetworkError("connection unknown")
        await self.post(110,"Alice Chen")
        self.assertEqual(self.records()[0]["delivery"],"uncertain")
        self.restart()
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = None
        await self.post(110,"Alice Chen",mid=12)
        self.bot.send_message.assert_not_awaited()
        original = self.membership
        async def race(cid,uid):
            if uid == 111:
                self.engine.impersonation.set_route(CID,enabled=False)
            return await original(cid,uid)
        self.bot.get_chat_member.side_effect = race
        await self.post(111,"Alice Chen",mid=13)
        self.assertEqual(len(self.records()),1)
        self.bot.send_message.assert_not_awaited()
        self.assert_no_penalty()

    async def test_observation_no_stale_negative_and_panel_permissions(self):
        await self.panel("enable")
        self.bot.get_chat_administrators.side_effect = NetworkError("lookup failed")
        await self.post(113,"Alice Chen")
        self.assertEqual(self.records(),[])
        s = self.storage.conn.execute("SELECT scan_status FROM impersonation_settings WHERE chat_id=?",(CID,)).fetchone()
        self.assertEqual(s[0],"failed")
        q = await self.panel("disable",uid=113)
        self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        self.assertTrue(self.engine.impersonation.route(CID).enabled)
        self.assert_no_penalty()

    async def test_rate_cap_persisted_and_suppress_profile_short_names(self):
        await self.panel("enable")
        self.bot.send_message.reset_mock()
        for ix in range(6):
            await self.post(300+ix,"Alice Chen",mid=20+ix)
        self.assertEqual(len(self.records()),3)
        self.assertEqual(self.bot.send_message.await_count,3)
        self.restart()
        self.bot.send_message.reset_mock()
        await self.post(399,"Alice Chen",mid=99)
        self.assertEqual(len(self.records()),3)
        self.bot.send_message.assert_not_awaited()
        self.assert_no_penalty()


class SkeletonTests(unittest.TestCase):
    def test_conservative_match(self):
        self.assertEqual(match_profiles((2,"Alice Chеn",""),(1,"Alice Chen","")),"name")
        self.assertEqual(match_profiles((2,"Someone","Admin_Ops"),(1,"Else","adminops")),"username")
        self.assertEqual(match_profiles((2,"＠Admin_ops","else"),(1,"Other","adminops")),"display_username")
        for a,b in [("admin","ADMIN"),("小明","小明"),("Alice X","Alice Y"),("群主","群主")]:
            self.assertIsNone(match_profiles((2,a,""),(1,b,"")))
        self.assertIsNone(match_profiles((1,"Alice Chen","aliceteam"),(1,"Alice Chen","aliceteam")))
