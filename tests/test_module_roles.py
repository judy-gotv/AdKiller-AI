"""Real SQLite and administrative entrypoint coverage; no live Telegram."""
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram.error import TimedOut

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.module_roles import module_allowed, handle_role_callback, message_allowed
from adkiller.panel import handle_callback, handle_private_owner_input, cmd_sban, cmd_settopic
from adkiller.appeals import handle_appeal_callback, dispatch_case
from adkiller.addons import cmd_shopadmin, cmd_raffle
from adkiller.community_panel import handle_community_panel
from adkiller.shop_panel import ShopPanel, Session
from adkiller.moderation_workbench import handle_workbench_callback
from adkiller.moderation_v22 import handle_panel as moderation_panel
from adkiller.job_panel import handle_job_callback
from adkiller.storage import Storage

CID, OTHER, OWNER, REVIEWER, SHOPKEEPER, APPEALER, MEMBER, CREATOR = -1001, -1002, 999, 51, 52, 53, 54, 55


def current(uid, status="administrator", restrict=True, delete=True, username=""):
    return NS(status=status, user=NS(id=uid, username=username, is_bot=False, full_name=f"User {uid}"),
              can_restrict_members=restrict, can_delete_messages=delete, can_pin_messages=True)


class ModuleRoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = d.name + "/db.sqlite"
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("", "", "")
        self.addAsyncCleanup(self.llm.close)
        self.engine = GuardEngine(AppConfig(telegram_bot_token="1:test", owner_ids={OWNER}), self.db, self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        for cid in (CID, OTHER):
            self.engine.get_group_settings(cid, "测试群")
        self.app = build_application(self.engine, "1:test")
        self.roles = self.db.module_roles
        for feature in ("workbench","moderation","community","commerce","jobs"):
            self.engine.ops_v22.store.set_rollout(feature, "public")
        self.members = {
            (CID,OWNER): current(OWNER),
            (CID,CREATOR): current(CREATOR,"creator"),
            (CID,REVIEWER): current(REVIEWER, username="reviewer"),
            (CID,SHOPKEEPER): current(SHOPKEEPER, username="shopkeeper"),
            (CID,APPEALER): current(APPEALER),
            (CID,MEMBER): current(MEMBER, "member"),
            (OTHER,REVIEWER): current(REVIEWER),
            (CID,1): current(1),
        }
        self.bot = NS(id=1, username="test_bot",
            get_chat_member=AsyncMock(side_effect=self.member),
            get_chat_administrators=AsyncMock(side_effect=self.admins),
            send_message=AsyncMock(return_value=NS(message_id=100)),
            delete_message=AsyncMock(return_value=True), ban_chat_member=AsyncMock(return_value=True),
            unban_chat_member=AsyncMock(return_value=True), restrict_chat_member=AsyncMock(return_value=True),
            edit_message_text=AsyncMock(), get_chat=AsyncMock(return_value=NS(id=CID, permissions=None, linked_chat_id=None)))
        self.ctx = NS(bot=self.bot, application=self.app, args=[])
        self.roles.set_role(CID, REVIEWER, "review", True)
        self.roles.set_role(CID, SHOPKEEPER, "shop", True)
        self.roles.set_role(CID, APPEALER, "appeal", True)
        self.roles.set_enabled(CID, True)

    async def member(self, cid, uid):
        return self.members.get((cid,uid), current(uid,"member"))

    async def admins(self, cid):
        return [v for (c,_),v in self.members.items() if c == cid and v.status in ("creator","administrator")]

    def query(self, data, uid, private=True, mid=70):
        return NS(data=data, from_user=NS(id=uid, full_name=f"User {uid}", is_bot=False),
                  message=NS(chat=NS(id=uid if private else CID, type="private" if private else "supergroup"),
                             message_id=mid, reply_text=AsyncMock(return_value=NS(message_id=99))),
                  answer=AsyncMock(), edit_message_text=AsyncMock())

    async def click(self, data, uid=REVIEWER, fn=handle_callback, private=True, mid=70):
        q = self.query(data, uid, private, mid)
        await fn(NS(callback_query=q),self.ctx)
        return q

    def msg(self, uid, private=False, text="", reply=None, sender_chat=None):
        user=NS(id=uid, full_name=f"User {uid}", username=None, is_bot=False)
        msg=NS(chat=NS(id=uid if private else CID, type="private" if private else "supergroup", title="测试群"),
               from_user=user, text=text, message_id=80, reply_to_message=reply, sender_chat=sender_chat,
               reply_text=AsyncMock(return_value=NS(message_id=81)))
        return NS(message=msg, effective_user=user, effective_message=msg, edited_message=None)

    async def test_opt_in_persists_and_never_grants_telegram_authority(self):
        self.assertTrue(await module_allowed(self.engine,self.bot,CID,REVIEWER,"review"))
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,REVIEWER,"shop"))
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,MEMBER,"shop"))
        self.roles.set_role(CID,MEMBER,"shop",True)
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,MEMBER,"shop"))
        self.roles.set_enabled(OTHER,True)
        self.assertFalse(await module_allowed(self.engine,self.bot,OTHER,REVIEWER,"review"))
        self.members[(CID,REVIEWER)].can_delete_messages=False
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,REVIEWER,"review",require_delete=True))
        self.members[(CID,OWNER)].status="member"
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,OWNER,"config"))
        self.assertTrue(await module_allowed(self.engine,self.bot,CID,CREATOR,"config"))
        self.bot.get_chat_member.side_effect=TimedOut()
        self.assertFalse(await module_allowed(self.engine,self.bot,CID,REVIEWER,"review"))
        with Storage(self.path) as reopened:
            self.assertTrue(reopened.module_roles.enabled(CID))
            self.assertEqual(reopened.module_roles.modules(CID,SHOPKEEPER),{"shop"})
        self.roles.set_enabled(CID,False)
        # Legacy authorization is deliberately unchanged by extra gate when disabled.
        self.assertTrue(await module_allowed(self.engine,self.bot,CID,REVIEWER,"shop"))

    async def test_real_group_config_role_panel_only_creator_and_bound_input(self):
        denied=await self.click(f"cfg:roles:{CID}",SHOPKEEPER,private=False)
        self.assertIn("群主",denied.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()
        await self.click(f"cfg:roles:{CID}",CREATOR,private=False)
        self.assertEqual(self.bot.send_message.await_args.args[0],CREATOR)
        self.assertIn("模块权限",self.bot.send_message.await_args.args[1])
        await self.click(f"roles:add:{CID}",CREATOR,fn=handle_role_callback)
        stale=self.msg(CREATOR,True,"@reviewer",NS(message_id=90))
        await handle_private_owner_input(stale,self.ctx)
        stale.message.reply_text.assert_not_awaited()
        msg=self.msg(CREATOR,True,"@reviewer",NS(message_id=99))
        await handle_private_owner_input(msg,self.ctx)
        self.assertIn("已核验现任管理员",msg.message.reply_text.await_args.args[0])
        q=await self.click(f"roles:grant:{CID}:{REVIEWER}:shop",CREATOR,fn=handle_role_callback)
        self.assertIn("已分配",q.edit_message_text.await_args.args[0])
        self.assertIn("shop",self.roles.modules(CID,REVIEWER))
        # Double-click of an old grant is idempotent, not an implicit revoke.
        await self.click(f"roles:grant:{CID}:{REVIEWER}:shop",CREATOR,fn=handle_role_callback)
        self.assertIn("shop",self.roles.modules(CID,REVIEWER))
        # Forged card from delegated admin cannot assign.
        await self.click(f"roles:remove:{CID}:{REVIEWER}",SHOPKEEPER,fn=handle_role_callback)
        self.assertIn("shop",self.roles.modules(CID,REVIEWER))
        await self.click(f"roles:remove:{CID}:{REVIEWER}",CREATOR,fn=handle_role_callback)
        self.assertFalse(self.roles.modules(CID,REVIEWER))
        await self.click(f"roles:grant:{CID}:{MEMBER}:raffle",CREATOR,fn=handle_role_callback)
        self.assertFalse(self.roles.modules(CID,MEMBER))

    async def test_general_config_and_legacy_commands_cannot_bypass(self):
        initial=self.engine.get_group_settings(CID).spam_score
        await self.click(f"cfg:score:{CID}",REVIEWER)
        self.assertEqual(self.engine.get_group_settings(CID).spam_score,initial)
        self.ctx.args=["not allowed"]
        await cmd_settopic(self.msg(REVIEWER),self.ctx)
        self.assertEqual(self.engine.get_group_settings(CID).group_topic,"")
        self.ctx.args=["add","商品","|","免费","|","https://example.com"]
        self.db.addons.set_enabled(CID,"shop",True)
        await cmd_shopadmin(self.msg(REVIEWER),self.ctx)
        self.assertFalse(self.db.addons.products(CID))
        await cmd_shopadmin(self.msg(SHOPKEEPER),self.ctx)
        self.assertTrue(self.db.addons.products(CID))
        pending=self.msg(REVIEWER,sender_chat=NS(id=CID))
        self.assertFalse(await message_allowed(self.engine,self.bot,pending.message,"review"))
        self.ctx.args=["create","奖品","|","60","|","1"]
        self.db.addons.set_enabled(CID,"raffle",True)
        await cmd_raffle(self.msg(SHOPKEEPER),self.ctx)
        self.assertIsNone(self.db.addons.active_raffle(CID))

    async def test_stale_shop_draft_and_admin_deeplink_revocation(self):
        self.db.addons.set_enabled(CID,"shop",True)
        await self.click(f"cfg:shop_panel:{CID}",SHOPKEEPER,private=False)
        panel=self.app.bot_data["community_panel"]
        draft=next(d for d in panel.drafts.values() if d.author==SHOPKEEPER)
        self.roles.revoke(CID,SHOPKEEPER)
        q=await self.click(f"cp:{draft.token}:new",SHOPKEEPER,fn=handle_community_panel,private=False,mid=draft.panel_id)
        self.assertIn("权限已变更",q.answer.await_args.args[0])
        self.assertNotIn(draft.token,panel.drafts)
        self.assertFalse(await ShopPanel(self.engine).allowed(self.bot,Session("x",CID,SHOPKEEPER,True)))

    async def test_appeal_dispatch_and_decision_use_appeal_role(self):
        self.db.moderation.set_enabled(CID,"appeal",True)
        token=self.db.moderation.record(CID,MEMBER,"测试","成员","audit reason",int(time.time()))
        await self.click(f"appeal:apply:{token}",MEMBER,fn=handle_appeal_callback)
        # With no explicit route, dispatch chooses currently eligible appeal reviewer/creator.
        self.assertTrue(self.bot.send_message.await_count)
        receiver=self.bot.send_message.await_args_list[-1].args[0]
        self.assertNotIn(receiver,(REVIEWER,SHOPKEEPER))
        q=await self.click(f"appeal:allow:{token}",REVIEWER,fn=handle_appeal_callback)
        self.bot.unban_chat_member.assert_not_awaited()
        self.assertIn("管理员",q.answer.await_args.args[0])
        await self.click(f"appeal:allow:{token}",APPEALER,fn=handle_appeal_callback)
        self.bot.unban_chat_member.assert_awaited_once()

    async def test_workbench_split_and_pending_batch_revocation(self):
        q=await self.click(f"wb:home:{CID}",APPEALER,fn=handle_workbench_callback)
        labels=[b.text for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("待处理申诉",labels)
        self.assertNotIn("待审消息 / 举报",labels)
        denied=await self.click(f"wb:reports:{CID}:0",APPEALER,fn=handle_workbench_callback)
        self.assertIn("权限",denied.answer.await_args.args[0])
        denied=await self.click(f"wb:appeals:{CID}:0",REVIEWER,fn=handle_workbench_callback)
        self.assertIn("权限",denied.answer.await_args.args[0])
        w=self.app.bot_data["workbench"]
        self.assertTrue(await w.admin(self.bot,CID,REVIEWER,restrict=True))
        self.roles.revoke(CID,REVIEWER)
        self.assertFalse(await w.admin(self.bot,CID,REVIEWER,restrict=True))
        # Direct batch execution must not reset global rule settings for module managers.
        gs=self.engine.get_group_settings(CID); gs.spam_score=95; self.db.save_group(gs)
        row={"chat_id":CID,"kind":"reset","payload":"{}", "proposer":SHOPKEEPER,"expires":int(time.time())+100}
        result,status=await w.execute_batch(self.bot,row,CREATOR)
        self.assertEqual(status,"partial")
        self.assertEqual(self.engine.get_group_settings(CID).spam_score,95)

    async def test_mixed_job_panel_only_authorized_module_and_review_config(self):
        self.db.addons.set_enabled(CID,"raffle",True)
        q=await self.click(f"jobs:home:{CID}",SHOPKEEPER,fn=handle_job_callback)
        labels=[b.text for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertNotIn("查看中奖私聊",labels)
        denied=await self.click(f"jobs:dmon:{CID}",SHOPKEEPER,fn=handle_job_callback)
        self.assertIn("模块权限",denied.answer.await_args.args[0])
        self.assertFalse(self.app.bot_data["community"].jobs.dm_enabled(CID))
        was=self.engine.mod_v22.settings(CID)["high_risk_direct"]
        await self.click(f"mv22:{CID}:high_risk_direct",REVIEWER,fn=moderation_panel)
        self.assertEqual(self.engine.mod_v22.settings(CID)["high_risk_direct"],was)

    async def test_legacy_audit_buttons_and_log_recipient_revocation(self):
        await self.click(f"rptban:{CID}:{MEMBER}:77",SHOPKEEPER)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        await self.click(f"unban:{CID}:{MEMBER}",REVIEWER)
        self.bot.unban_chat_member.assert_not_awaited()
        gs=self.engine.get_group_settings(CID); gs.log_chat_id=REVIEWER; self.db.save_group(gs)
        self.assertEqual(await self.engine.resolve_log_chat(self.bot,gs),REVIEWER)
        self.roles.revoke(CID,REVIEWER)
        self.assertIsNone(await self.engine.resolve_log_chat(self.bot,gs))
        self.assertEqual(self.engine.get_group_settings(CID).log_chat_id,REVIEWER)

    async def test_moderation_sample_and_community_permissions(self):
        self.db.moderation.set_enabled(CID,"sample_enforcement",True)
        self.assertTrue(await self.app.bot_data["sample_actions"].authorized(self.bot,CID,REVIEWER))
        self.assertFalse(await self.app.bot_data["sample_actions"].authorized(self.bot,CID,SHOPKEEPER))
        ext=self.engine.community_extensions
        self.assertFalse(await ext._allowed(self.bot,CID,SHOPKEEPER))
        self.roles.set_role(CID,SHOPKEEPER,"community",True)
        self.assertTrue(await ext._allowed(self.bot,CID,SHOPKEEPER))
        self.roles.set_role(CID,SHOPKEEPER,"community",False)
        self.assertFalse(await ext._allowed(self.bot,CID,SHOPKEEPER))

    async def test_revoked_review_role_cannot_save_old_moderation_prompt(self):
        q=await self.click(f"mv22:{CID}:sample_ok",REVIEWER,fn=moderation_panel)
        key=(REVIEWER,REVIEWER)
        self.assertIn(key,self.engine.mod_v22.pending)
        self.roles.revoke(CID,REVIEWER)
        m=self.msg(REVIEWER,True,"某个正常样本")
        await handle_private_owner_input(m,self.ctx)
        self.assertNotIn(key,self.engine.mod_v22.pending)
        self.assertFalse(self.engine.mod_v22.selected_samples(CID))
