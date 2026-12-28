"""AI model proof vs temporary health and actual per-provider request accounting."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from adkiller.ai_usage import AIUsageStore, utc_day
from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import handle_callback, build_budget_view
from adkiller.storage import Storage
from test_ai_stability import response, error


def color(name="orange"):
    r = response()
    r.choices[0].message.content = name
    return r


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "d.db")
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.cfg = AppConfig(telegram_bot_token="test", owner_ids={999}, cas_api_key="")
        self.llm = UniversalAIClient("primary-key", "https://primary.test/v1", "primary")
        self.addAsyncCleanup(self.llm.close)
        self.eng = GuardEngine(self.cfg, self.db, self.llm)
        self.addAsyncCleanup(self.eng.cas.close)
        self.api = AsyncMock(return_value=response())
        self.llm.client.chat.completions.create = self.api
        self.g = self.eng.get_group_settings(-1001)
        self.g.vision_enabled = True
        self.db.save_group(self.g)
        self.bot = NS(id=1, send_message=AsyncMock(return_value=NS(message_id=11)))
        self.ctx = NS(bot=self.bot,application=NS(bot_data={"engine":self.eng}))

    async def configure_backup(self, enabled=True):
        for field,value in (("base_url","https://standby.test/v1"),("model","standby"),("api_key","backup-key")):
            await self.eng.update_backup_config(field=field,value=value)
        if enabled:
            await self.eng.confirm_backup_consent(999,self.eng.begin_backup_consent(999))
        api = AsyncMock(return_value=response())
        self.llm.backup.client.chat.completions.create = api
        return api

    async def click(self, data, uid=999, cid=999, typ="private"):
        query = NS(data=data, from_user=NS(id=uid), message=NS(chat=NS(id=cid,type=typ)),
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=query),self.ctx)
        return query

    async def test_transient_retains_proof_across_restart_and_config_invalidates(self):
        self.api.side_effect = [response(), color()]
        report = await self.llm.probe_capabilities()
        self.assertTrue(report.vision_supported)
        self.api.side_effect = error(429)
        report = await self.llm.probe_capabilities()
        self.assertFalse(report.text_ok)
        self.assertFalse(report.vision_supported) # current probe failed
        self.assertTrue(self.llm.vision_supported) # past proof unchanged
        self.assertFalse(self.llm.vision_can_attempt)
        self.assertIn("等待恢复复测", self.llm.vision_status())
        other = UniversalAIClient("primary-key","https://primary.test/v1","primary")
        self.addAsyncCleanup(other.close)
        other.bind_capability_store(self.db,"primary")
        self.assertTrue(other.vision_supported)
        self.assertIn("等待恢复复测",other.vision_status())
        await other.reconfigure(model="different")
        self.assertFalse(other.vision_supported)
        self.assertNotIn("曾通过",other.vision_status())

    async def test_recovery_after_success_uses_only_synthetic_image_and_counts_budget(self):
        self.api.side_effect = error(503)
        self.assertFalse((await self.llm.probe_capabilities()).text_ok)
        self.llm._recovery_due = 0
        self.api.side_effect = [response(),color(),response()]
        verdict = await self.llm.classify(summary_text="private-group-message", chat_id=-1001)
        self.assertFalse(verdict.used_vision)
        self.assertTrue(self.llm.vision_supported)
        messages = self.api.call_args_list[-1].kwargs["messages"]
        self.assertNotIn("private-group-message",str(messages))
        self.assertEqual(messages[0]["content"][1]["type"],"image_url")
        verdict = await self.llm.classify(summary_text="other",image_data_url="data:image/jpeg;base64,sample",chat_id=-1001)
        self.assertTrue(verdict.used_vision)
        rows, legacy = self.eng.ai_usage.provider_rows(-1001)
        self.assertEqual(legacy,0)
        self.assertEqual(rows["primary","review"]["attempts"],2)
        self.assertEqual(rows["primary","review"]["image_attempts"],1)
        self.assertEqual(rows["primary","recovery"]["attempts"],1)
        self.assertEqual(rows["primary","recovery"]["image_successes"],1)
        self.assertEqual(self.eng.ai_usage.today(-1001)[0],3)

    async def test_wrong_color_definitely_unverified_no_automatic_probe(self):
        self.llm.vision_supported = True
        self.api.side_effect = [response(),color("blue"),response()]
        report = await self.llm.probe_capabilities()
        self.assertTrue(report.text_ok)
        self.assertFalse(self.llm.vision_supported)
        self.assertIn("颜色验证失败",self.llm.vision_status())
        await self.llm.classify(summary_text="text",chat_id=-1001)
        self.assertEqual(self.api.await_count,3)

    async def test_budget_blocks_recovery_does_not_invalidate_valid_review(self):
        self.api.side_effect = error(503)
        await self.llm.probe_capabilities()
        self.llm._recovery_due = 0
        self.api.side_effect = None
        self.eng.ai_usage.set_limits(-1001,1,0)
        verdict = await self.llm.classify(summary_text="valid review",chat_id=-1001)
        self.assertFalse(verdict.is_spam)
        self.assertEqual(self.api.await_count,2) # denied recovery never reaches API
        self.assertEqual(self.eng.ai_usage.today(-1001)[0],1)
        rows,_=self.eng.ai_usage.provider_rows(-1001)
        self.assertNotIn(("primary","recovery"),rows)
        self.assertIn("等待恢复复测",self.llm.vision_status())

    async def test_disabled_group_vision_and_backup_no_auto_probe(self):
        self.api.side_effect = error(503)
        await self.llm.probe_capabilities()
        self.api.side_effect = None
        self.llm._recovery_due = 0
        self.g.vision_enabled=False
        self.db.save_group(self.g)
        backup = await self.configure_backup(enabled=False)
        self.llm.backup._vision_state="transient"
        self.llm.backup._recovery_due=0
        await self.llm.classify(summary_text="valid",chat_id=-1001,allow_vision=False)
        backup.assert_not_awaited()
        self.assertEqual(self.api.await_count,2)

    async def test_recovery_cooldown_and_concurrency(self):
        self.api.side_effect=error(503)
        await self.llm.probe_capabilities()
        self.llm._recovery_due=0
        async def send(**kwargs):
            if isinstance(kwargs["messages"][0]["content"], list):
                await asyncio.sleep(.02)
                raise error(503)
            return response()
        self.api.side_effect=send
        await asyncio.gather(*(self.llm.classify(summary_text=f"review{i}",chat_id=-1001) for i in range(4)))
        rows,_=self.eng.ai_usage.provider_rows(-1001)
        self.assertEqual(rows["primary","review"]["attempts"],4)
        self.assertEqual(rows["primary","recovery"]["attempts"],1)
        await self.llm.classify(summary_text="one more",chat_id=-1001)
        rows,_=self.eng.ai_usage.provider_rows(-1001)
        self.assertEqual(rows["primary","recovery"]["attempts"],1)

    async def test_backup_recovery_and_owner_probe_attributed_separately(self):
        backup=await self.configure_backup(enabled=True)
        backup.side_effect=error(429)
        report=await self.eng.probe_backup()
        self.assertFalse(report.text_ok)
        self.llm.backup._recovery_due=0
        backup.side_effect=[response(),color()]
        self.api.side_effect=error(429)
        verdict=await self.llm.classify(summary_text="text",chat_id=-1001)
        self.assertEqual(verdict.provider_route,"backup")
        self.assertTrue(self.llm.backup.vision_supported)
        self.assertEqual(self.eng.backup_config()["vision"],"1")
        rows,_=self.eng.ai_usage.provider_rows()
        self.assertEqual(rows["backup","probe"]["failures"],1)
        self.assertEqual(rows["backup","recovery"]["attempts"],1)
        self.assertEqual(rows["backup","review"]["retries"],1)
        self.assertEqual(self.eng.ai_usage.today(-1001)[0],3)

    async def test_actual_attempt_transport_failure_retry_tokens_and_group_isolation(self):
        backup = await self.configure_backup()
        self.llm.backup.vision_supported=True
        self.api.side_effect=error(429)
        backup.side_effect=[response(0,99),response()]
        verdict=await self.llm.classify(summary_text="text",image_data_url="data:image/jpeg;base64,image",chat_id=-1001)
        self.assertTrue(verdict.used_vision)
        rows,_=self.eng.ai_usage.provider_rows(-1001)
        self.assertEqual((rows["primary","review"]["attempts"],rows["primary","review"]["failures"],rows["primary","review"]["unknown_usage"]),(1,1,1))
        b=rows["backup","review"]
        self.assertEqual((b["attempts"],b["successes"],b["failures"],b["retries"],b["image_attempts"],b["image_successes"],b["prompt_tokens"],b["completion_tokens"]),(2,1,1,2,2,1,40,6))
        req,charge,actual,unknown=self.eng.ai_usage.today(-1001)
        self.assertEqual((req,actual,unknown),(3,46,1))
        self.assertEqual(charge,sum(r["charged_tokens"] for r in rows.values()))
        self.assertFalse(self.eng.ai_usage.provider_rows(-1002)[0])
        with Storage(self.path) as other:
            self.assertEqual(AIUsageStore(other.conn).provider_rows(-1001),(rows,0))

    async def test_unconfirmed_and_legacy_are_not_zero_cost(self):
        with self.db.conn:
            self.db.conn.execute("INSERT INTO ai_attempt_daily(day,chat_id,requests) VALUES(?,?,?)",(utc_day(),-1001,7))
        began=asyncio.Event()
        async def send(**kwargs):
            began.set()
            await asyncio.Event().wait()
        self.api.side_effect=send
        task=asyncio.create_task(self.llm.classify(summary_text="test",chat_id=-1001))
        await began.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        rows,legacy=self.eng.ai_usage.provider_rows(-1001)
        self.assertEqual(legacy,7)
        r=rows["primary","review"]
        self.assertEqual((r["unconfirmed"],r["unknown_usage"],r["failures"]),(1,1,0))
        self.assertGreater(r["charged_tokens"],0)
        self.assertIn("旧版未分主备",self.eng.ai_usage.provider_report(-1001))

    async def test_report_callback_permissions_and_exact_group(self):
        await self.llm.classify(summary_text="group",chat_id=-1001)
        self.api.return_value=response()
        await self.llm.classify(summary_text="owner global")
        owner = await self.click("stats:providers_day")
        self.assertIn("全局",owner.edit_message_text.await_args.args[0])
        deny = await self.click("stats:providers_week",uid=123,cid=123)
        deny.edit_message_text.assert_not_awaited()
        self.eng.check_admin_perm=AsyncMock(return_value=False)
        await self.click("cfg:providers_day:-1001",uid=123,cid=-1001,typ="supergroup")
        self.bot.send_message.assert_not_awaited()
        self.eng.check_admin_perm=AsyncMock(return_value=True)
        await self.click("cfg:providers_day:-1001",uid=123,cid=-1001,typ="supergroup")
        msg=self.bot.send_message.await_args.args[1]
        self.assertIn("主模型/审核：1 次",msg)
        self.assertNotIn("全局含",msg)
        self.assertIn("本群主备用量",str(build_budget_view(self.eng,self.g)[1]))

    async def test_config_changed_during_recovery_drops_old_verdict_and_proof(self):
        self.api.side_effect=error(503)
        await self.llm.probe_capabilities()
        self.llm._recovery_due=0
        entered=asyncio.Event()
        release=asyncio.Event()
        async def send(**kwargs):
            if isinstance(kwargs["messages"][0]["content"],list):
                entered.set()
                await release.wait()
                return color()
            return response()
        self.api.side_effect=send
        task=asyncio.create_task(self.llm.classify(summary_text="test",chat_id=-1001))
        await entered.wait()
        await self.llm.reconfigure(model="new")
        release.set()
        with self.assertRaises(RuntimeError):
            await task
        self.assertFalse(self.llm.vision_supported)
        self.assertNotEqual(self.llm._vision_state,"ready")

