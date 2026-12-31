"""Real JPEG extraction, SQLite records and production entry points; no external calls."""

import base64
import io
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from PIL import Image
from telegram import Chat, Message, MessageOriginUser, PhotoSize, User

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import UniversalAIClient
from adkiller.panel import build_panel_view, build_start_dashboard, handle_callback, handle_private_owner_input
from adkiller.sample_enforcement import SampleActions, cmd_checkspam, handle_sample_callback
from adkiller.storage import Storage
from test_ai_stability import response, error


class VisionConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "test.db")
        self.db = Storage(self.path)
        self.addCleanup(self.db.close)
        self.llm = UniversalAIClient("test-primary", "https://primary.example/v1", "primary")
        self.addAsyncCleanup(self.llm.close)
        self.engine = GuardEngine(AppConfig(telegram_bot_token="test", owner_ids={99}, cas_api_key=""), self.db, self.llm)
        self.addAsyncCleanup(self.engine.cas.close)
        self.group = Chat(-10012345, "supergroup", title="测试")
        self.private = Chat(99, "private")
        self.actor = User(51, "Sender", False)
        self.admin = User(99, "Admin", False)
        self.now = datetime.fromtimestamp(int(time.time()) - 10, timezone.utc)
        self.photo = PhotoSize("file-photo", "unique-photo", 32, 32, file_size=800)
        self.gs = self.engine.get_group_settings(self.group.id, self.group.title)
        self.gs.cas_enabled = False
        self.gs.announce_in_group = False
        self.gs.anti_flood = False
        self.gs.vision_enabled = True
        self.db.save_group(self.gs)
        self.db.moderation.set_enabled(self.group.id, "dm_log", False)
        self.samples = SampleActions(self.engine)
        self.samples.set_enabled(self.group.id, True)
        self.engine.get_profile = AsyncMock(return_value={"full_name": "Sender", "has_photo": True})
        self.primary = AsyncMock(return_value=response())
        self.llm.client.chat.completions.create = self.primary
        standby = UniversalAIClient("test-backup", "https://backup.example/v1", "backup")
        standby.vision_supported = True
        standby.text_ready = True
        self.backup = AsyncMock(return_value=response())
        standby.client.chat.completions.create = self.backup
        await self.llm.set_backup(standby, True)
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), "orange").save(buf, format="JPEG")
        jpg = buf.getvalue()

        async def download(*, out):
            out.write(jpg)

        async def member(cid, uid):
            return (NS(status="administrator", can_delete_messages=True, can_restrict_members=True)
                    if uid in (1, 99) else NS(status="member"))

        self.bot = NS(
            id=1, username="bot", get_chat_member=AsyncMock(side_effect=member),
            get_chat=AsyncMock(return_value=self.group), get_chat_administrators=AsyncMock(return_value=[]),
            get_file=AsyncMock(return_value=NS(file_size=len(jpg), download_to_memory=AsyncMock(side_effect=download))),
            forward_message=AsyncMock(), delete_message=AsyncMock(return_value=True),
            ban_chat_member=AsyncMock(return_value=True), restrict_chat_member=AsyncMock(return_value=True),
            send_message=AsyncMock(return_value=NS(message_id=700)),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine": self.engine, "sample_actions": self.samples}))

    def group_message(self, mid=85):
        msg = Message(mid, self.now, self.group, from_user=self.actor, photo=[self.photo], caption="测试图片")
        msg.set_bot(self.bot)
        return msg

    def forward(self, mid=100):
        msg = Message(mid, self.now, self.private, from_user=self.admin, photo=[self.photo], caption="测试图片",
                      forward_origin=MessageOriginUser(self.now, self.actor))
        msg.set_bot(self.bot)
        return msg

    async def checkspam(self, msg=None):
        msg = msg or self.group_message()
        command = NS(chat=self.group, message_id=900, sender_chat=None, reply_to_message=msg, reply_text=AsyncMock())
        await cmd_checkspam(NS(message=command, effective_user=self.admin), self.ctx)
        return self.bot.send_message.await_args.args[1]

    def assert_image(self, api, index=-1):
        content = api.await_args_list[index].kwargs["messages"][-1]["content"]
        self.assertIsInstance(content, list)
        self.assertIn("包含图像附件", content[0]["text"])
        url = content[1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as img:
            self.assertEqual(img.size, (32, 32))

    def assert_text(self, api, index=-1):
        content = api.await_args_list[index].kwargs["messages"][-1]["content"]
        self.assertIsInstance(content, str)
        self.assertIn("仅文字，无图像附件", content)

    async def test_checkspam_first_failover_then_standby_cooldown(self):
        self.assertTrue(self.llm.review_vision_supported)
        self.assertFalse(self.llm.active_vision_supported)
        self.primary.side_effect = error(429)
        first = await self.checkspam()
        self.assert_text(self.primary)
        self.assert_image(self.backup)
        self.assertIn("备用模型｜裁决请求带图", first)
        self.assertTrue(self.llm.active_vision_supported)
        second = await self.checkspam(self.group_message(86))
        self.assertIn("备用模型｜裁决请求带图", second)
        self.assertEqual(self.primary.await_count, 1)
        self.assertEqual(self.backup.await_count, 2)
        self.assertEqual(self.engine.ai_usage.today(self.group.id)[0], 3)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"], 2)
        self.assertIn("备用模型｜裁决请求带图", self.samples.history_view(self.group.id)[0])
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_private_diagnosis_then_confirm_original_group_first_switch(self):
        self.samples.observe(self.group_message())
        fwd = self.forward()
        self.primary.side_effect = error(429)
        await handle_private_owner_input(NS(message=fwd, effective_user=self.admin), self.ctx)
        self.assert_text(self.primary)
        self.assert_image(self.backup)
        row = self.db.list_forwarded_samples()[0]
        self.assertEqual((row["vision_attached"],row["vision_used"],row["ai_route"]), (1,1,"backup"))
        self.assertIn("备用模型｜裁决请求带图", self.bot.send_message.await_args.kwargs["text"])
        token = self.db.conn.execute("SELECT token FROM sample_task_choices").fetchone()[0]
        self.bot.forward_message.return_value = self.forward(200)
        # Force a fresh primary attempt for the actual original-group confirmation.
        self.llm._primary_until = time.monotonic()-1
        query = NS(message=NS(chat=self.private, message_id=700, reply_text=AsyncMock()), from_user=self.admin,
                   data=f"sample:pick:{token}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        await handle_sample_callback(NS(callback_query=query), self.ctx)
        self.assertEqual(self.primary.await_count, 2)
        self.assertEqual(self.backup.await_count, 2)
        self.assert_image(self.backup)
        self.assertIn("备用模型｜裁决请求带图", self.samples.history_view(self.group.id)[0])
        self.assertEqual(self.engine.ai_usage.today(self.group.id)[0], 2)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_ordinary_auto_moderation_first_failover(self):
        self.primary.side_effect = error(429)
        await self.engine.handle_message(NS(message=self.group_message(), edited_message=None), self.ctx)
        self.assert_text(self.primary)
        self.assert_image(self.backup)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"], 1)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_group_vision_off_never_uploads_to_either_backend(self):
        self.gs.vision_enabled = False
        self.db.save_group(self.gs)
        self.llm.vision_supported = True
        self.primary.side_effect = error(429)
        result = await self.checkspam()
        self.assert_text(self.primary)
        self.assert_text(self.backup)
        self.bot.get_file.assert_not_awaited()
        self.assertIn("仅文字裁决",result)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"],0)

    async def test_group_revokes_permission_during_first_failover(self):
        async def revoke_and_fail(**kwargs):
            gs = self.engine.get_group_settings(self.group.id)
            gs.vision_enabled = False
            self.db.save_group(gs)
            raise error(429)
        self.primary.side_effect = revoke_and_fail
        result = await self.checkspam()
        self.assert_text(self.primary)
        self.assertIn("识图设置已变化", result)
        self.backup.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.engine.ai_usage.today(self.group.id)[0], 1)

    async def test_group_revokes_permission_during_image_call_no_penalty(self):
        self.llm.vision_supported = True
        self.gs.local_rules_enabled = True
        self.db.save_group(self.gs)
        async def revoke_after_request(**kwargs):
            gs = self.engine.get_group_settings(self.group.id)
            gs.vision_enabled = False
            self.db.save_group(gs)
            return response(1, 99)
        self.primary.side_effect = revoke_after_request
        await self.engine.handle_message(NS(message=self.group_message(), edited_message=None), self.ctx)
        self.assert_image(self.primary)
        self.backup.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.assertIn("识图设置已变化",self.engine.ai_usage.recent_reviews(self.group.id)[0]["reason"])

    async def test_text_only_verdict_cannot_seed_whole_media_cache(self):
        self.gs.first_message_only = False
        self.db.save_group(self.gs)
        self.primary.return_value = response(1, 95)
        for uid, mid in ((51,85),(52,86),(53,87)):
            msg = Message(mid,self.now,self.group,from_user=User(uid,"Sender",False),
                          photo=[self.photo],caption="测试图片")
            await self.engine.handle_message(NS(message=msg,edited_message=None),self.ctx)
        self.assertEqual(self.primary.await_count, 3)
        self.assertFalse(self.engine._flagged_fps)
        self.backup.assert_not_awaited()

    async def test_standby_unauthorized_ignores_vision_capability(self):
        self.llm.backup_enabled = False
        self.assertFalse(self.llm.review_vision_supported)
        result = await self.checkspam()
        self.assert_text(self.primary)
        self.backup.assert_not_awaited()
        self.bot.get_file.assert_not_awaited()
        self.assertIn("主模型｜仅文字裁决", result)

    async def test_primary_healthy_and_recovery_do_not_send_to_standby(self):
        result = await self.checkspam()
        self.assert_text(self.primary)
        self.assertIn("已提取图片但本次裁决未带图",result)
        self.backup.assert_not_awaited()
        self.llm._primary_until = time.monotonic()-1
        result = await self.checkspam(self.group_message(86))
        self.assert_text(self.primary)
        self.assertIn("主模型｜仅文字裁决",result)
        self.backup.assert_not_awaited()
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"],0)

    async def test_primary_vision_backup_text_has_accurate_result(self):
        self.llm.vision_supported = True
        self.llm.backup.vision_supported = False
        self.primary.side_effect = error(429)
        result = await self.checkspam()
        self.assert_image(self.primary)
        self.assert_text(self.backup)
        self.assertIn("备用模型｜仅文字裁决",result)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"],0)

    async def test_vision_carrier_rejected_then_text_is_not_counted_as_vision(self):
        self.llm.vision_supported = True
        self.primary.side_effect = [error(400), response()]
        result = await self.checkspam()
        self.assert_image(self.primary, 0)
        self.assert_text(self.primary, 1)
        self.backup.assert_not_awaited()
        self.assertIn("主模型｜仅文字裁决",result)
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"],0)

    async def test_budget_and_conflict_do_not_force_vision_failover(self):
        self.engine.ai_usage.set_limits(self.group.id,1,0)
        self.primary.side_effect = error(429)
        result = await self.checkspam()
        self.assertIn("用量已达上限", result)
        self.backup.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.db.get_today_metrics(self.group.id)["vision_checks"],0)
        self.engine.ai_usage.set_limits(self.group.id,0,0)
        self.llm._primary_until = 0
        self.primary.side_effect = None
        self.primary.return_value = response(0,99)
        result = await self.checkspam(self.group_message(86))
        self.assertIn("裁决矛盾",result)
        self.backup.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_group_panel_permission_is_independent_of_provider_capability(self):
        self.assertIn("备用：已通过识图自检", build_panel_view(self.engine,self.gs,page="review")[0])
        self.assertIn("备用：已通过识图自检", build_start_dashboard(self.engine,99)[0])
        self.llm.backup_enabled = False
        query = NS(data=f"cfg:vision:{self.group.id}",from_user=self.admin,
                   message=NS(chat=self.group,message_id=900),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_callback(NS(callback_query=query), self.ctx)
        self.assertFalse(self.engine.get_group_settings(self.group.id).vision_enabled)
        self.assertIn("禁止向 AI 发送图片", query.answer.await_args.args[0])
        await handle_callback(NS(callback_query=query), self.ctx)
        self.assertTrue(self.engine.get_group_settings(self.group.id).vision_enabled)
        self.assertIn("暂仅文字", query.answer.await_args.args[0])

    async def test_legacy_rows_and_actual_vision_metadata_survive_restart(self):
        self.db.save_forwarded_sample(owner_id=99,origin_desc="old",origin_user_id=51,origin_profile={},
                                      media_type="photo",raw_payload={},xray_summary="old",vision_attached=True,
                                      ai_score=90,ai_reason="旧记录")
        # Simulate the prior schema using the actual old column set.
        with self.db.conn:
            self.db.conn.execute("ALTER TABLE forwarded_samples DROP COLUMN vision_used")
            self.db.conn.execute("ALTER TABLE forwarded_samples DROP COLUMN ai_route")
            self.db.conn.execute("ALTER TABLE sample_review_history DROP COLUMN vision_result")
            self.db.conn.execute("INSERT INTO sample_review_history(chat_id,mid,requester,created,state) VALUES (?,?,?,?,?)",
                                 (self.group.id, 81, 99, int(time.time()), "done"))
        with Storage(self.path) as restored:
            row = restored.list_forwarded_samples()[0]
            self.assertEqual((row["vision_attached"], row["vision_used"], row["ai_route"]), (1,None,""))
            eng = GuardEngine(AppConfig(telegram_bot_token="test", owner_ids={99}), restored, self.llm)
            self.addAsyncCleanup(eng.cas.close)
            SampleActions(eng)
            self.assertEqual(restored.conn.execute("SELECT vision_result FROM sample_review_history WHERE mid=81").fetchone()[0],"")
            self.assertEqual(restored.conn.execute("PRAGMA integrity_check").fetchone()[0],"ok")
