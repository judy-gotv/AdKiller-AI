"""Actual semantic moderation entry points, backed by SQLite and mocked Telegram/AI."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import SpamVerdict, UniversalAIClient
from adkiller.ops_store import OpsStore
from adkiller.panel import build_panel_view, cmd_settopic, handle_callback
from adkiller.storage import Storage
from adkiller.xray import extract_xray
from test_adkiller import _fake_msg

TEXT = "这是本群测试缓存规则与完整内容重复审核的模拟消息"
A, B = -1001, -1002


class AuditCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = str(Path(d.name) / "audit-cache.db")
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("key-placeholder", "https://example.invalid/v1", "test-model")
        self.addAsyncCleanup(self.llm.close)
        self.llm.classify = AsyncMock(return_value=SpamVerdict(True, 95, "模拟广告"))
        self.cfg = AppConfig(telegram_bot_token="t", ai_api_key="key-placeholder",
                             owner_ids={999}, cas_api_key="")
        self.engine = GuardEngine(self.cfg, self.db, self.llm)
        self.bot = NS(
            id=1,
            get_chat_administrators=AsyncMock(return_value=[]),
            get_chat=AsyncMock(return_value=NS(photo=object(), bio="", personal_chat=None, linked_chat_id=None)),
            get_chat_member=AsyncMock(side_effect=lambda cid, uid: NS(
                status="administrator" if uid == 999 else "member",
                can_delete_messages=uid == 999, can_restrict_members=uid == 999,
            )),
            delete_message=AsyncMock(return_value=True),
            ban_chat_member=AsyncMock(return_value=True),
            restrict_chat_member=AsyncMock(return_value=True),
            send_message=AsyncMock(return_value=NS(message_id=9)),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine": self.engine}))
        for cid in (A, B):
            gs = self.engine.get_group_settings(cid)
            gs.first_message_only = False
            gs.cas_enabled = False
            gs.anti_flood = False
            gs.swarm_guard = False
            gs.announce_in_group = False
            self.db.save_group(gs)
        self.engine.audit_cache_revision(A)

    def fp(self, cid):
        return self.engine.spam_cache.fingerprint_message(cid, extract_xray(
            _fake_msg(chat_id=cid, text=TEXT)), None)

    async def moderate(self, cid, mid, uid):
        msg = _fake_msg(chat_id=cid, msg_id=mid, user_id=uid, text=TEXT)
        await self.engine.handle_message(NS(message=msg, edited_message=None), self.ctx)

    async def seed(self, cid):
        # A contextual verdict alone is a hint. A second distinct actor and an
        # independent pure-content decision are needed before the shared hit.
        await self.moderate(cid, 11, 101)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(cid)))
        self.assertEqual(self.engine._get_flagged_fp(self.fp(cid)), 101)
        await self.moderate(cid, 12, 102)
        self.assertEqual(self.engine.spam_cache.lookup(self.fp(cid)), (95, "模拟广告"))

    async def settopic(self, cid, text):
        msg = _fake_msg(chat_id=cid, msg_id=90, user_id=999, text="/settopic")
        msg.reply_text = AsyncMock()
        ctx = NS(bot=self.bot, application=self.ctx.application, args=[text])
        await cmd_settopic(NS(message=msg, effective_user=msg.from_user), ctx)
        self.assertIn("已设", msg.reply_text.await_args.args[0])

    async def test_topic_changes_invalidate_only_target_group_actual_review(self):
        await self.seed(A)
        await self.seed(B)
        old_a, old_b = self.engine.audit_cache_revision(A), self.engine.audit_cache_revision(B)
        # Actual command, not a speculative state stub.
        await self.settopic(A, "这个群允许讨论测试内容")
        self.assertNotEqual(self.engine.audit_cache_revision(A), old_a)
        self.assertEqual(self.engine.audit_cache_revision(B), old_b)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNone(self.engine._get_flagged_fp(self.fp(A)))
        self.assertIsNotNone(self.engine.spam_cache.lookup(self.fp(B)))
        self.llm.classify.reset_mock()
        self.llm.classify.return_value = SpamVerdict(False, 0, "新群规则允许")
        self.bot.ban_chat_member.reset_mock()
        await self.moderate(A, 13, 103)
        self.llm.classify.assert_awaited_once()
        self.bot.ban_chat_member.assert_not_awaited()
        await self.moderate(B, 13, 103)
        self.llm.classify.assert_awaited_once()
        self.bot.ban_chat_member.assert_awaited_once_with(B, 103, revoke_messages=True)
        # Older audit records survive generation bump.
        self.assertGreater(self.db.conn.execute("SELECT COUNT(*) FROM action_logs WHERE chat_id=?", (A,)).fetchone()[0], 0)

    async def test_rule_aba_changes_cannot_resurrect_cache_even_without_intermediate_review(self):
        await self.seed(A)
        old = self.engine.audit_cache_revision(A)
        gs = self.engine.get_group_settings(A)
        gs.spam_score = 99
        self.db.save_group(gs)
        gs.spam_score = 80
        self.db.save_group(gs)
        self.assertEqual(self.engine.audit_cache_revision(A)[1], old[1] + 2)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNone(self.engine._get_flagged_fp(self.fp(A)))
        # No-op save and presentation-only fields must not churn the generation.
        self.engine.spam_cache.remember(self.fp(A), 96, "新一代")
        after = self.engine.audit_cache_revision(A)
        gs.chat_title = "标题调整"
        gs.announce_template = "另一个播报格式"
        gs.log_chat_id = 123
        self.db.save_group(gs)
        self.db.save_group(gs)
        self.assertEqual(self.engine.audit_cache_revision(A), after)
        self.assertEqual(self.engine.spam_cache.lookup(self.fp(A)), (96, "新一代"))

    async def test_model_api_and_standby_config_invalidate_all_groups(self):
        for cid in (A, B):
            self.engine.spam_cache.remember(self.fp(cid), 95, "旧模型")
            self.engine._record_flagged_fp(self.fp(cid), 101)
        old = self.engine.audit_cache_revision(A)[0]
        # Actual owner-supported API, not direct monkeypatch of the revision.
        await self.engine.update_ai_config(model="replacement-model")
        self.assertGreater(self.engine.audit_cache_revision(A)[0], old)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNone(self.engine._get_flagged_fp(self.fp(B)))
        self.engine.spam_cache.remember(self.fp(A), 95, "旧备用")
        before = self.engine.audit_cache_revision(A)[0]
        await self.engine.update_backup_config(field="model", value="standby-model")
        self.assertGreater(self.engine.audit_cache_revision(A)[0], before)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.engine.spam_cache.remember(self.fp(A), 96, "备用新代")
        before = self.engine.audit_cache_revision(A)
        await self.engine.update_backup_config(field="model", value="standby-model")
        self.assertEqual(self.engine.audit_cache_revision(A), before)
        self.assertIsNotNone(self.engine.spam_cache.lookup(self.fp(A)))
        await self.engine.update_ai_config(api_key="replacement-key")
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))

    async def test_inflight_primary_verdict_from_old_revision_is_never_enforced_or_seeded(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def old_verdict(**kwargs):
            started.set()
            await finish.wait()
            return SpamVerdict(True, 99, "旧主题下的广告")

        self.llm.classify.side_effect = old_verdict
        task = asyncio.create_task(self.moderate(A, 20, 201))
        await asyncio.wait_for(started.wait(), timeout=2)
        await self.settopic(A, "新群主题")
        finish.set()
        await asyncio.wait_for(task, timeout=2)
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNone(self.engine._get_flagged_fp(self.fp(A)))
        rows = self.db.conn.execute("SELECT trigger_type,dry_run FROM action_logs WHERE chat_id=?", (A,)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("cache_revision_changed", 1)])

    async def test_inflight_pure_content_review_cannot_fill_new_generation(self):
        # First actor establishes a contextual hint, which is not a cache entry.
        await self.moderate(A, 21, 201)
        self.bot.ban_chat_member.reset_mock()
        self.bot.delete_message.reset_mock()
        started, finish = asyncio.Event(), asyncio.Event()

        async def second_verdict(**kwargs):
            # One call established the hint and the second contextual verdict
            # is immediately followed by an independent pure-content verdict.
            if self.llm.classify.await_count >= 3:
                started.set()
                await finish.wait()
            return SpamVerdict(True, 97, "旧代复核")

        self.llm.classify.side_effect = second_verdict
        task = asyncio.create_task(self.moderate(A, 22, 202))
        await asyncio.wait_for(started.wait(), timeout=2)
        # Global change invalidates every group, including an independent
        # pure-content review in flight.
        await self.engine.update_ai_config(model="new-test-model")
        finish.set()
        await asyncio.wait_for(task, timeout=2)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNone(self.engine._get_flagged_fp(self.fp(A)))
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()

    async def test_cached_action_rechecks_revision_between_delete_and_restrict(self):
        self.engine.spam_cache.remember(self.fp(A), 99, "当前代广告")

        async def delete_and_change(cid, mid):
            gs = self.engine.get_group_settings(cid)
            gs.group_topic = "删除期间的新规则"
            self.db.save_group(gs)
            return True

        self.bot.delete_message.side_effect = delete_and_change
        await self.moderate(A, 23, 203)
        self.bot.delete_message.assert_awaited_once_with(A, 23)
        self.bot.ban_chat_member.assert_not_awaited()
        self.llm.classify.assert_not_awaited()

    async def test_repeat_escalation_does_not_use_prior_generation(self):
        self.llm.classify.return_value = SpamVerdict(True, 66, "轻度确认")
        gs = self.engine.get_group_settings(A)
        gs.gray_zone_mute = False
        self.db.save_group(gs)
        await self.moderate(A, 24, 204)
        await self.settopic(A, "变更后的群规则")
        await self.moderate(A, 25, 204)
        self.bot.ban_chat_member.assert_not_awaited()
        hits = self.db.conn.execute("SELECT hit_count FROM repeat_suspects ORDER BY updated_at").fetchall()
        self.assertEqual([r[0] for r in hits], [1, 1])
        # Same new-generation repeated content still escalates as before.
        await self.moderate(A, 26, 204)
        self.bot.ban_chat_member.assert_awaited_once_with(A, 204, revoke_messages=True)

    async def test_panel_permission_and_manual_invalidation_is_group_local(self):
        self.engine.spam_cache.remember(self.fp(A), 99, "旧A")
        self.engine.spam_cache.remember(self.fp(B), 99, "旧B")
        text, markup = build_panel_view(self.engine, self.engine.get_group_settings(A),page="ops")
        self.assertTrue(any(b.callback_data == f"cfg:cache_menu:{A}" for row in markup.inline_keyboard for b in row))
        old = self.engine.audit_cache_revision(A)

        async def click(uid, name):
            q = NS(data=f"cfg:{name}:{A}", from_user=NS(id=uid),
                   message=NS(chat=NS(id=A), message_id=90),
                   edit_message_text=AsyncMock(return_value=True), answer=AsyncMock())
            await handle_callback(NS(callback_query=q), self.ctx)
            return q

        unauthorized = await click(123, "cache_clear")
        unauthorized.edit_message_text.assert_not_awaited()
        self.assertEqual(self.engine.audit_cache_revision(A), old)
        view = await click(999, "cache_menu")
        self.assertIn("当前有效广告缓存：1", view.edit_message_text.await_args.args[0])
        clear = await click(999, "cache_clear")
        self.assertIn("当前有效广告缓存：0", clear.edit_message_text.await_args.args[0])
        self.assertGreater(self.engine.audit_cache_revision(A)[1], old[1])
        self.assertIsNotNone(self.engine.spam_cache.lookup(self.fp(B)))

    async def test_wind_control_and_pilot_rule_updates_are_scoped(self):
        self.engine.spam_cache.remember(self.fp(A), 99, "旧A")
        self.engine.spam_cache.remember(self.fp(B), 99, "旧B")
        ops = OpsStore(self.db.conn)
        before = self.engine.audit_cache_revision(A)
        ops.set_rollout("community", "public")
        self.assertEqual(self.engine.audit_cache_revision(A), before)
        self.engine.mod_v22.set(A, "ocr", 1)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNotNone(self.engine.spam_cache.lookup(self.fp(B)))
        self.engine.spam_cache.remember(self.fp(A), 99, "新A")
        ops.set_group_flag(A, "moderation", "admitted", True)
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(A)))
        self.assertIsNotNone(self.engine.spam_cache.lookup(self.fp(B)))
        ops.set_rollout("moderation", "pilot")
        self.assertIsNone(self.engine.spam_cache.lookup(self.fp(B)))

    async def test_restart_same_model_preserves_generation_changed_env_does_not(self):
        first = self.engine.audit_cache_revision(A)
        # The generation is persisted so same-model repeat escalation remains
        # valid over restart; a changed server-side config cannot revive old data.
        with Storage(self.path) as restored:
            llm = UniversalAIClient("key-placeholder", "https://example.invalid/v1", "test-model")
            self.addAsyncCleanup(llm.close)
            eng = GuardEngine(self.cfg, restored, llm)
            self.assertEqual(eng.audit_cache_revision(A), first)
            llm.apply_sync(model="server-env-model")
            self.assertGreater(eng.audit_cache_revision(A)[0], first[0])
            self.assertEqual(restored.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
