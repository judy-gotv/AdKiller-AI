"""Runtime moderation verification with fake Telegram; OCR can exercise the host binary."""
from __future__ import annotations

import base64
import io
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageDraw, ImageFont

from adkiller.config import AppConfig
from adkiller.guard import GuardEngine
from adkiller.llm import SpamVerdict
from adkiller.moderation_v22 import (
    ExtractedImage, consume_panel_input, extract_image_signals, handle_panel, handle_start,
    media_support, run_samples,
)
from adkiller.storage import Storage
from test_adkiller import _fake_msg


class ModerationV22Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(str(Path(self.tmp.name) / "tests.db"))
        self.addCleanup(self.storage.conn.close)
        self.llm = NS(
            is_configured=False, vision_supported=False, review_vision_supported=False, model="test-model",
            classify=AsyncMock(), api_key="", base_url="https://example.test/v1",
        )
        self.cfg = AppConfig(telegram_bot_token="t", ai_api_key="", owner_ids={1})
        self.engine = GuardEngine(self.cfg, self.storage, self.llm)
        self.bot = NS(
            id=7, username="testbot", get_chat_administrators=AsyncMock(return_value=[]),
            get_chat=AsyncMock(return_value=NS(photo=True, bio="", personal_chat=None)),
            get_chat_member=AsyncMock(return_value=NS(status="member")),
            send_message=AsyncMock(return_value=NS(message_id=99)),
            restrict_chat_member=AsyncMock(), delete_message=AsyncMock(),
            ban_chat_member=AsyncMock(), ban_chat_sender_chat=AsyncMock(),
        )
        self.ctx = NS(bot=self.bot, application=NS(bot_data={"engine": self.engine}))
        self.group = self.engine.get_group_settings(-1001, "群")
        self.group.cas_enabled = False
        self.group.anti_flood = False
        self.group.first_message_only = False
        self.group.announce_in_group = False
        self.storage.save_group(self.group)
        self.store = self.engine.mod_v22
        self.wb = NS(observe_message=Mock(), record_penalty=Mock(), queue_review=Mock(), clear_message=Mock())
        self.storage.workbench = self.wb
        p1 = patch("adkiller.guard.pilot_moderation", return_value=True)
        p2 = patch("adkiller.moderation_v22.pilot_moderation", return_value=True)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    async def msg(self, mid, text, *, uid=42, edit=False, **attrs):
        message = _fake_msg(chat_id=-1001, msg_id=mid, user_id=uid, text=text)
        for key, value in attrs.items():
            setattr(message, key, value)
        update = NS(message=None if edit else message, edited_message=message if edit else None)
        await self.engine.handle_message(update, self.ctx)
        return message

    async def join(self, uid):
        user = NS(id=uid, is_bot=False, full_name=f"用户 {uid}")
        await self.engine.handle_chat_member(NS(chat_member=NS(
            chat=NS(id=-1001, type="supergroup", title="群"), old_chat_member=NS(status="left"),
            new_chat_member=NS(status="member", user=user), date=datetime.now(timezone.utc),
        )), self.ctx)

    def actions(self):
        return list(self.storage.conn.execute("SELECT trigger_type,reason,dry_run FROM action_logs ORDER BY id"))

    async def test_shadow_text_join_flood_and_service_are_side_effect_free(self):
        self.group.dry_run = True
        self.group.join_captcha = True
        self.group.first_message_only = True
        self.group.anti_flood = True
        self.group.flood_max = 3
        self.storage.save_group(self.group)
        self.llm.is_configured = True
        self.llm.classify.return_value = SpamVerdict(True, 100, "模拟广告")
        await self.msg(10, "这是一条人工构造的广告测试样本")
        await self.join(53)
        await self.engine.handle_service_message(NS(message=NS(
            chat=NS(id=-1001, type="supergroup", title="群"), message_id=73,
        )), self.ctx)
        self.llm.classify.return_value = SpamVerdict(False, 0, "正常")
        for i in range(3):
            await self.msg(50+i, f"这是一条普通的很长消息，第 {i} 条", uid=56)
        self.bot.delete_message.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        rows = self.actions()
        self.assertTrue(all(row["dry_run"] == 1 and "试运行拟处置" in row["reason"] for row in rows))
        self.assertTrue({"ai_text", "captcha_join", "service_cleanup", "fast_chat"} <= {row["trigger_type"] for row in rows})
        self.assertEqual(self.storage.get_clean_count(-1001, 56), 0)
        self.assertTrue(self.storage.claim_first_message_review(-1001, 42, 999))
        self.assertTrue(all(c.kwargs.get("reply_markup") is None for c in self.bot.send_message.await_args_list))

    async def test_selective_auto_raid_state_expiry_and_pilot(self):
        self.store.set(-1001, "raid", 1)
        self.store.set(-1001, "join_count", 3)
        for uid in (42, 43, 44):
            await self.join(uid)
        self.assertGreater(self.store.active_raid(-1001), time.time())
        await self.msg(10, "https://example.test/link", uid=97)
        await self.msg(11, "新人正常的文字", uid=42)
        self.bot.delete_message.assert_not_awaited()
        await self.msg(12, "https://example.test/link", uid=42)
        self.bot.delete_message.assert_awaited_once_with(-1001, 12)
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        with self.storage.conn:
            self.storage.conn.execute("UPDATE mv22_raid SET until_at=0")
        await self.msg(13, "https://example.test/link", uid=42)
        with patch("adkiller.guard.pilot_moderation", return_value=False):
            for uid in (21, 22, 23):
                await self.join(uid)
        self.bot.delete_message.assert_awaited_once()
        self.assertEqual(self.store.active_raid(-1001), 0)

    async def test_shadow_raid_cannot_restrict_subsequent_live_mode(self):
        self.group.dry_run = True
        self.storage.save_group(self.group)
        self.store.set(-1001, "raid", 1)
        self.store.set(-1001, "join_count", 3)
        for uid in (42, 43, 44):
            await self.join(uid)
        self.assertEqual(self.store.active_raid(-1001), 0)
        self.assertGreater(self.store.active_raid(-1001, shadow=True), time.time())
        self.group.dry_run = False
        self.storage.save_group(self.group)
        await self.msg(12, "https://example.test/link")
        self.bot.delete_message.assert_not_awaited()

    async def test_ai_outage_cooldown_review_only_and_recovery(self):
        self.group.first_message_only = True
        self.group.local_rules_enabled = True
        self.storage.save_group(self.group)
        self.llm.is_configured = True
        self.llm.classify.side_effect = [RuntimeError("provider"), SpamVerdict(False, 0, "正常")]
        text = "刷单推广预付开工，帮发消息秒结算，私聊我，点我头像进群领：https://t.me/+Fixture"
        await self.msg(22, text)
        await self.msg(23, text)
        self.llm.classify.assert_awaited_once()
        self.bot.delete_message.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual(self.storage.get_clean_count(-1001, 42), 0)
        self.assertTrue(any(row["trigger_type"] == "ai_fallback_review" for row in self.actions()))
        self.wb.queue_review.assert_called()
        self.store._next_probe_at = 0
        await self.msg(24, "这条是正常的消息")
        self.llm.classify.assert_awaited_once()
        row = self.storage.conn.execute(
            "SELECT first_message_id, first_review_status FROM user_stats WHERE chat_id=? AND user_id=?",
            (-1001, 42),
        ).fetchone()
        self.assertEqual(tuple(row), (22, "failed"))
        # A different new member triggers the existing half-open probe; the failed first
        # message is not silently replaced by a later message from its sender.
        await self.msg(25, "这条是正常的消息", uid=43)
        self.assertEqual(self.llm.classify.await_count, 2)
        self.assertEqual(self.storage.get_clean_count(-1001, 43), 1)
        notice_texts = "\n".join(a.args[1] for a in self.bot.send_message.await_args_list)
        self.assertEqual(notice_texts.count("AI 暂时不可用"), 1)
        self.assertIn("已恢复", notice_texts)

    async def test_escalation_warn_then_temporary_mute_then_high_risk_ban(self):
        self.store.set(-1001, "escalation", 1)
        self.store.set(-1001, "mute_minutes", 1)
        self.llm.is_configured = True
        self.llm.classify.return_value = SpamVerdict(True, 99, "广告")
        await self.msg(30, "首条广告消息样本")
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        await self.msg(30, "同一个 Telegram 消息编辑后重新审核", edit=True)
        self.bot.restrict_chat_member.assert_not_awaited()
        await self.msg(31, "另一条高风险样本")
        self.bot.restrict_chat_member.assert_awaited_once()
        self.assertGreater(self.bot.restrict_chat_member.await_args.kwargs["until_date"], time.time() + 45)
        self.bot.ban_chat_member.assert_not_awaited()
        await self.msg(32, "新的一条高风险样本")
        self.bot.ban_chat_member.assert_awaited_once_with(-1001, 42, revoke_messages=True)
        self.assertEqual([call.args[2] for call in self.wb.record_penalty.call_args_list], ["mute", "ban"])

    async def test_high_risk_opt_in_direct_ban_and_strike_idempotence(self):
        self.store.set(-1001, "escalation", 1)
        self.assertEqual(self.store.settings(-1001)["high_risk_direct"],0)
        self.store.set(-1001, "high_risk_direct", 1)
        self.llm.is_configured = True
        self.llm.classify.return_value = SpamVerdict(True, 99, "明确广告")
        await self.msg(80, "人工构造的明确高风险广告样本")
        self.bot.delete_message.assert_awaited_once_with(-1001,80)
        self.bot.ban_chat_member.assert_awaited_once_with(-1001,42,revoke_messages=True)
        self.assertIn("明确高风险广告跳过阶梯提醒",self.actions()[-1]["reason"])
        self.assertEqual(self.storage.conn.execute("SELECT action FROM mv22_strikes WHERE mid=80").fetchone()[0],"ban")
        await self.msg(80,"人工构造的明确高风险广告样本")
        self.bot.ban_chat_member.assert_awaited_once()
        self.assertEqual(self.storage.conn.execute("SELECT COUNT(*) FROM mv22_strikes WHERE mid=80").fetchone()[0],1)

    async def test_gray_zone_and_profile_boost_do_not_bypass_ladder(self):
        self.store.set(-1001,"escalation",1)
        self.store.set(-1001,"high_risk_direct",1)
        self.llm.is_configured=True
        self.group.spam_score=80
        self.storage.save_group(self.group)
        self.llm.classify.return_value=SpamVerdict(True,70,"灰区")
        await self.msg(81,"人工构造的疑似广告样本",uid=43)
        self.assertIn("此轮只提醒", self.bot.send_message.await_args_list[0].args[1])
        with patch("adkiller.guard.analyze_profile_risk",return_value=(["引流"],20,True)):
            await self.msg(82,"人工构造的疑似广告加权样本",uid=44)
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()
        self.assertEqual([r[0] for r in self.storage.conn.execute("SELECT action FROM mv22_strikes ORDER BY mid")],["warn","warn"])

    async def test_high_risk_dry_run_and_negative_verdict_never_punish(self):
        self.store.set(-1001,"escalation",1)
        self.store.set(-1001,"high_risk_direct",1)
        self.llm.is_configured=True
        self.group.dry_run=True
        self.storage.save_group(self.group)
        self.llm.classify.return_value=SpamVerdict(True,99,"明确广告")
        await self.msg(83,"人工构造的试运行高风险广告")
        self.assertTrue(any("永久封禁" in row["reason"] and row["dry_run"] for row in self.actions()))
        self.assertEqual(self.storage.conn.execute("SELECT COUNT(*) FROM mv22_strikes").fetchone()[0],0)
        self.group.dry_run=False
        self.storage.save_group(self.group)
        self.llm.classify.return_value=SpamVerdict(False,60,"正常")
        await self.msg(84,"人工构造的普通正常消息")
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_high_risk_whitelist_and_typed_cache_provenance(self):
        self.store.set(-1001,"escalation",1)
        self.store.set(-1001,"high_risk_direct",1)
        self.llm.is_configured=True
        self.llm.classify.return_value=SpamVerdict(True,99,"明确广告")
        self.storage.trust_user(-1001,42,"trusted")
        await self.msg(85,"白名单发送者的测试消息")
        self.bot.delete_message.assert_not_awaited()
        self.llm.classify.assert_not_awaited()
        from adkiller.xray import extract_xray
        content="独立纯内容 AI 已确认广告的测试文本足够长"
        msg=_fake_msg(chat_id=-1001,msg_id=86,user_id=43,text=content)
        fp=self.engine.spam_cache.fingerprint_message(-1001,extract_xray(msg),None)
        self.assertIsNotNone(fp)
        self.engine.spam_cache.remember(fp,99,"纯本地规则")
        await self.msg(86,content,uid=43)
        self.bot.delete_message.assert_not_awaited()
        self.engine.spam_cache.remember(fp,99,"纯内容 AI 验证",confirmed_ai=True)
        await self.msg(87,content,uid=44)
        self.bot.delete_message.assert_awaited_once_with(-1001,87)
        self.bot.ban_chat_member.assert_awaited_once_with(-1001,44,revoke_messages=True)

    async def test_high_risk_panel_toggle_and_persistence(self):
        self.store.set(-1001,"escalation",1)
        admin=NS(id=1,is_bot=False)
        q=NS(data="mv22:-1001:high_risk_direct",from_user=admin,
             message=NS(chat=NS(id=-1001,type="supergroup")),answer=AsyncMock(),edit_message_text=AsyncMock())
        self.bot.get_chat_member.return_value=NS(status="administrator",can_delete_messages=True,can_restrict_members=True)
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertEqual(self.store.settings(-1001)["high_risk_direct"],1)
        self.assertIn("已保存：明确高风险广告跳过首次提醒开启",q.edit_message_text.await_args.args[0])
        self.assertIn("明确高风险跳过提醒：开",[b.text for row in q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row])
        from adkiller.moderation_v22 import ModerationV22
        self.assertEqual(ModerationV22(self.storage.conn).settings(-1001)["high_risk_direct"],1)
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertEqual(self.store.settings(-1001)["high_risk_direct"],0)

    async def test_captionless_qr_is_read_only_and_not_fetched(self):
        self.group.first_message_only = True
        self.storage.increment_clean_count(-1001, 42)
        self.storage.save_group(self.group)
        self.store.set(-1001, "qr", 1)
        self.llm.is_configured = True
        self.llm.classify.return_value = SpamVerdict(True, 100, "模型认为可疑")
        with (patch("adkiller.guard.media_support", return_value=(False, True)),
              patch("adkiller.guard.extract_image_data_url", AsyncMock(return_value="dummy")),
              patch("adkiller.guard.extract_image_signals", AsyncMock(return_value=ExtractedImage(qr="https://example.test/")))):
            await self.msg(45, "", photo=(NS(width=200, height=200, file_id="file"),))
        self.bot.delete_message.assert_not_awaited()
        self.bot.restrict_chat_member.assert_not_awaited()
        self.wb.queue_review.assert_called_once()
        self.assertIn("https://example.test/", self.llm.classify.await_args.kwargs["summary_text"])
        self.assertIn("仅人工复核", self.actions()[-1]["reason"])

    async def test_private_sample_panel_rechecks_group_admin_and_records_comparison(self):
        self.llm.is_configured = True
        self.llm.classify.side_effect = [
            SpamVerdict(False, 0, "首轮正常"),
            SpamVerdict(True, 100, "首轮广告"),
            SpamVerdict(True, 100, "第二轮误判"),
            SpamVerdict(True, 100, "第二轮广告"),
        ]
        admin = NS(id=1, is_bot=False)
        dm = NS(chat=NS(id=1, type="private"), reply_text=AsyncMock())
        self.ctx.args = ["mv22_1001"]
        self.bot.get_chat_member.return_value = NS(status="member")
        self.assertTrue(await handle_start(NS(message=dm, effective_user=admin), self.ctx))
        self.assertIn("仅限", dm.reply_text.await_args.args[0])
        self.assertIn("权限", await run_samples(self.engine, self.bot, -1001, admin))
        self.llm.classify.assert_not_awaited()
        self.bot.get_chat_member.return_value = NS(status="administrator", can_restrict_members=True)
        self.assertTrue(await handle_start(NS(message=dm, effective_user=admin), self.ctx))
        for kind, text in (("ok", "正常聊天"), ("spam", "脱敏广告")):
            query = NS(
                data=f"mv22:-1001:sample_{kind}", message=dm, from_user=admin,
                answer=AsyncMock(), edit_message_text=AsyncMock(),
            )
            await handle_panel(NS(callback_query=query), self.ctx)
            dm.text = text
            self.assertTrue(await consume_panel_input(NS(message=dm, effective_user=admin), self.ctx))
        for _ in range(2):
            self.assertIn("已完成", await run_samples(self.engine, self.bot, -1001, admin))
        self.assertEqual(len(self.store.sample_history(-1001)), 2)
        self.assertTrue(await handle_start(NS(message=dm, effective_user=admin), self.ctx))
        self.assertIn("由正确变为误判", dm.reply_text.await_args.args[0])
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    @unittest.skipUnless(media_support()[0], "host has no tesseract")
    async def test_real_local_ocr_on_generated_image(self):
        picture = Image.new("RGB", (700, 200), "white")
        font = ImageFont.load_default(size=48)
        ImageDraw.Draw(picture).text((20, 70), "COMMUNITY GUIDE", font=font, fill="black")
        data = io.BytesIO()
        picture.save(data, format="JPEG")
        payload = "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode()
        result = await extract_image_signals(payload, ocr=True, qr=False)
        self.assertIn("COMMUNITY GUIDE", result.text)
        self.assertEqual(result.qr, "")


    @unittest.skipUnless(media_support()[1], "host has no zbarimg")
    async def test_real_local_qr_on_generated_fixture(self):
        jpeg = (Path(__file__).parent / "fixtures" / "moderation-qr.jpg").read_bytes()
        payload = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
        result = await extract_image_signals(payload, ocr=False, qr=True)
        self.assertEqual(result.qr, "https://example.test/adkiller-local-qr-check")
        self.assertEqual(result.text, "")


if __name__ == "__main__":
    unittest.main()
