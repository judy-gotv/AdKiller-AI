"""Cross-feature 0.2.7 tests against the actual application and persistent stores."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.main import build_application
from adkiller.panel import build_budget_view, build_panel_view, build_start_dashboard, build_stats_view
from adkiller.storage import Storage


class CombinedReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Storage(str(Path(tmp.name)/"data.db"))
        self.addCleanup(self.db.close)
        self.llm=UniversalAIClient("","","")
        self.addAsyncCleanup(self.llm.close)
        # Unrestricted .env specifically exercises the new-side migration
        # service message before a target group has ever registered.
        self.engine=GuardEngine(AppConfig(telegram_bot_token="123456:TEST_LOCAL",owner_ids={99},
                                          allowed_group_ids=set(),cas_api_key=""),self.db,self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.app=build_application(self.engine,"123456:TEST_LOCAL")
        self.addAsyncCleanup(self.app.bot.request.shutdown)
        self.owner=User(99,"Admin",False)
        self.old=Chat(-12345,"group",title="Old")
        self.new=Chat(-1001234567890,"supergroup",title="New")
        self.gs=self.engine.get_group_settings(self.old.id,"Old")
        self.gs.group_topic="测试保存主题"
        self.db.save_group(self.gs)

    def route(self, value):
        q=CallbackQuery("test",self.owner,"instance",data=value,
                        message=Message(1,datetime.now(timezone.utc),self.old,from_user=self.owner,text="test"))
        update=Update(1,callback_query=q)
        for h in self.app.handlers[0]:
            if isinstance(h,CallbackQueryHandler) and h.check_update(update):
                return h.callback.__name__
        self.fail("Missing callback "+value)

    async def test_all_new_panels_have_real_handlers(self):
        # Inspect actual shipped buttons, not an independent list or mocks.
        group=build_panel_view(self.engine,self.gs,page="ops")
        detail=build_panel_view(self.engine,self.gs,page="detail")
        dashboard=build_start_dashboard(self.engine,99)
        budget=build_budget_view(self.engine,self.gs)
        stats=build_stats_view(self.engine,view="overview")
        for rendered, expected in (
            (group,{"cfg:cache_menu:":"handle_callback","cfg:rate_menu:":"handle_callback"}),
            (dashboard,{"mg:list":"handle_migration_callback"}),
            (budget,{"cfg:providers_day:":"handle_callback","cfg:providers_week:":"handle_callback"}),
            (stats,{"stats:providers_day":"handle_callback","stats:providers_week":"handle_callback"}),
        ):
            for prefix,target in expected.items():
                buttons=[b.callback_data for row in rendered[1].inline_keyboard for b in row
                         if b.callback_data and b.callback_data.startswith(prefix)]
                self.assertTrue(buttons,prefix)
                for button in buttons:
                    self.assertLessEqual(len(button.encode()),64)
                    self.assertEqual(self.route(button),target)
        self.assertIn("重新入群审核",detail[0])
        self.assertIn("编辑与会话保护",detail[0])

    async def test_migration_new_side_with_all_generation_and_usage_tables(self):
        cid,new=self.old.id,self.new.id
        self.db.increment_clean_count(cid,42)
        self.db.trust_user(cid,42,"keep")
        self.engine.invalidate_audit_cache(cid)
        oldrev=self.engine.audit_cache_revision(cid)
        self.engine.moderation_rate.toggle(cid)
        reserve=self.engine.ai_usage.reserve(cid,[{"role":"user","content":"test"}],route="backup",purpose="review")
        self.engine.ai_usage.finish(reserve,(20,3,1),succeeded=True)
        # Persist an ordinary source message revision; no real Telegram API.
        src=Message(101,datetime.now(timezone.utc),self.old,from_user=User(42,"Tester",False),text="normal")
        with self.engine.order.observing(Update(101,message=src)):
            token=self.engine.capture_review_token(src)
            self.assertIsNotNone(token)
        bot=NS(id=1,get_chat=AsyncMock(return_value=self.new),
               get_chat_member=AsyncMock(return_value=NS(status="administrator",can_delete_messages=True,can_restrict_members=True)),
               send_message=AsyncMock(),delete_message=AsyncMock(),ban_chat_member=AsyncMock(),leave_chat=AsyncMock())
        ctx=NS(bot=bot,application=self.app)
        msg=Message(200,datetime.now(timezone.utc),self.new,from_user=self.owner,migrate_from_chat_id=cid)
        event=Update(200,message=msg)
        handler=next(h for h in self.app.handlers[-3] if h.check_update(event))
        # Match dispatcher ordering: revision observer runs prior to migration handler.
        with self.engine.order.observing(event):
            with self.assertRaises(ApplicationHandlerStop):
                await handler.callback(event,ctx)
        migration=self.engine.group_migrations
        row=migration.binding(cid)
        self.assertIsNotNone(row)
        self.assertFalse(self.engine.is_group_allowed(new))
        self.assertFalse(self.engine.is_group_allowed(cid))
        preview=migration.preview(row["token"],99)
        self.assertEqual(preview[2],[])
        await migration.confirm(bot,preview[3],99)
        self.assertTrue(self.engine.is_group_allowed(new))
        self.assertFalse(self.engine.is_group_allowed(cid))
        self.assertTrue(self.db.is_trusted(new,42))
        self.assertEqual(self.db.get_clean_count(new,42),1)
        self.assertEqual(self.db.get_session_clean_count(new,42),0)
        self.assertEqual(self.engine.ai_usage.today(new)[0],1)
        self.assertEqual(self.db.conn.execute(
            "SELECT attempts FROM ai_provider_attempt_daily WHERE chat_id=? AND route='backup'",(new,)).fetchone()[0],1)
        self.assertFalse(self.engine.moderation_rate.preference(new)[0])
        self.assertNotEqual(self.engine.audit_cache_revision(cid),oldrev)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_message_revision WHERE chat_id=?",(new,)).fetchone()[0],0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM review_message_revision WHERE chat_id=?",(cid,)).fetchone()[0],1)
        self.assertEqual(self.db.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        bot.ban_chat_member.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        bot.leave_chat.assert_not_awaited()
