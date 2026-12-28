"""Real local image/PDF/TXT fixtures and Telegram entry-point safety."""
import asyncio
import base64
import io
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw, ImageOps

from adkiller.media_evidence import (perceptual_hashes, closest, inspect_document,
    pdf_tools, document_review_reason, scan_message_document, cmd_confirm_ad_image,
    MediaEvidence, MAX_DOCUMENT, MAX_PAGES)
from adkiller.moderation_v22 import handle_panel
from adkiller.review_lifecycle import ReviewToken
import test_moderation_v22 as test_base
from test_adkiller import _fake_msg

AD = "刷单推广预付开工，帮发消息秒结算，私聊我，点我头像进群领：https://t.me/+Fixture"


def photo():
    import random
    rng = random.Random(17)
    im = Image.new("RGB", (400, 300), "white")
    d = ImageDraw.Draw(im)
    for _ in range(40):
        x, y = rng.randrange(20, 350), rng.randrange(20, 250)
        d.rectangle((x, y, x + rng.randrange(5, 44), y + rng.randrange(5, 44)),
                    fill=tuple(rng.randrange(10, 210) for _ in range(3)))
    d.text((40, 30), "example fixture", fill="black")
    return im


def payload(im, quality=80):
    b = io.BytesIO()
    im.save(b, format="JPEG", quality=quality)
    return "data:image/jpeg;base64," + base64.b64encode(b.getvalue()).decode()


# Minimal valid PDF with actual text and xref; no script / external links.
def sample_pdf():
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = b"BT /F1 16 Tf 40 200 Td (Offline fixture PDF text) Tj ET"
    objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Root 1 0 R /Size {len(offsets)} >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


class LocalMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_similarity_transforms_and_flat_rejection(self):
        im = photo()
        hashes = perceptual_hashes(payload(im))
        self.assertTrue(hashes)
        self.assertLessEqual(closest(hashes, perceptual_hashes(payload(im, 20))), 6)
        self.assertLessEqual(closest(hashes, perceptual_hashes(payload(im.crop((40,30,360,270))))), 6)
        self.assertLessEqual(closest(hashes, perceptual_hashes(payload(ImageOps.grayscale(im).convert("RGB")))), 6)
        self.assertFalse(perceptual_hashes(payload(Image.new("RGB", (80,80), "white"))))
        self.assertFalse(perceptual_hashes("invalid"))

    async def test_real_text_and_pdf_and_bounds(self):
        text = await inspect_document(AD.encode(), "txt")
        self.assertTrue(text.available)
        self.assertIn("人工复核", document_review_reason(text, 75))
        self.assertFalse((await inspect_document(b"bad\x00bin", "txt")).available)
        self.assertFalse((await inspect_document(b" "*(MAX_DOCUMENT+1), "txt")).available)
        self.assertFalse((await inspect_document(b"%PDF-broken", "pdf")).available)
        if pdf_tools()[0]:
            pdf = await inspect_document(sample_pdf(), "pdf", qr=False)
            self.assertTrue(pdf.available, pdf)
            self.assertIn("Offline fixture PDF text", pdf.text)

    async def test_actual_download_constraints(self):
        data = AD.encode()
        async def download(out):
            out.write(data)
        msg = NS(document=NS(file_name="test.txt",mime_type="text/plain",file_size=len(data),file_id="f"))
        remote = NS(file_size=len(data),download_to_memory=AsyncMock(side_effect=download))
        bot = NS(get_file=AsyncMock(return_value=remote))
        self.assertTrue((await scan_message_document(bot, msg)).available)
        remote.file_size += 1
        self.assertFalse((await scan_message_document(bot, msg)).available)
        msg.document.file_name = "test.exe"
        self.assertFalse((await scan_message_document(bot, msg)).available)


# Reuse fixture setup only rather than inheriting the entire original test suite.
class MediaEntrypointTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_base.ModerationV22Tests.setUp
    msg = test_base.ModerationV22Tests.msg
    actions = test_base.ModerationV22Tests.actions

    def observation(self, mid, uid=42):
        fake = _fake_msg(chat_id=-1001,msg_id=mid,user_id=uid,text="")
        fake.date = datetime.now(timezone.utc)
        fake.photo = (NS(width=400,height=300,file_id="image"),)
        fake.to_dict = lambda: {"message_id": mid, "photo": "same", "user_id": uid}
        obs = self.storage.review_lifecycle.observe_message(fake, False, mid)
        self.assertTrue(obs.accepted)
        return fake, obs.token

    async def test_panel_confirm_and_similarity_only(self):
        admin = NS(id=1,is_bot=False)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_restrict_members=True)
        q=NS(data="mv22:-1001:image_sim",from_user=admin,
             message=NS(chat=NS(id=-1001,type="supergroup")),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertIn("已保存",q.edit_message_text.await_args.args[0])
        self.assertEqual(self.store.settings(-1001)["image_sim"],1)
        source, token = self.observation(43)
        command = _fake_msg(chat_id=-1001,msg_id=44,user_id=1,text="/adimage")
        command.reply_to_message = source
        command.reply_text = AsyncMock()
        with patch("adkiller.xray.extract_image_data_url",AsyncMock(return_value=payload(photo()))):
            await cmd_confirm_ad_image(NS(message=command,effective_user=admin),self.ctx)
        self.assertIn("已保存",command.reply_text.await_args.args[0])
        revision = self.engine.audit_cache_revision(-1001)
        self.assertTrue(self.engine.media_evidence.match(-1001,44,revision,perceptual_hashes(payload(photo()))))
        self.assertFalse(self.engine.media_evidence.match(-1002,44,revision,perceptual_hashes(payload(photo()))))
        self.bot.get_chat_member.return_value=NS(status="member")
        self.group.first_message_only=True
        self.storage.increment_clean_count(-1001,45)
        self.storage.save_group(self.group)
        # The setting change deliberately invalidates previous features.
        policy = self.engine.audit_cache_revision(-1001)
        self.assertFalse(self.engine.media_evidence.match(-1001,44,policy,perceptual_hashes(payload(photo()))))
        self.assertTrue(self.engine.media_evidence.confirm(token,policy,perceptual_hashes(payload(photo()))))
        # Reload Store to prove persistence.
        reloaded = MediaEvidence(self.storage.conn,self.storage.review_lifecycle)
        self.assertTrue(reloaded.match(-1001,44,policy,perceptual_hashes(payload(photo()))))
        with patch("adkiller.guard.extract_image_data_url",AsyncMock(return_value=payload(photo(),50))):
            await self.msg(45,"",uid=45,photo=(NS(width=400,height=300,file_id="media"),))
        self.wb.queue_review.assert_called_once()
        self.assertIn("image_similarity_review",self.wb.queue_review.call_args.args)
        self.llm.classify.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_non_admin_does_not_seed_and_superseded_source_invalid(self):
        self.store.set(-1001,"image_sim",1)
        source,token=self.observation(52)
        self.bot.get_chat_member.return_value=NS(status="member")
        command=_fake_msg(chat_id=-1001,msg_id=53,user_id=42,text="/adimage")
        command.reply_to_message=source
        command.reply_text=AsyncMock()
        await cmd_confirm_ad_image(NS(message=command,effective_user=NS(id=42,is_bot=False)),self.ctx)
        command.reply_text.assert_not_awaited()
        policy=self.engine.audit_cache_revision(-1001)
        self.assertTrue(self.engine.media_evidence.confirm(token,policy,perceptual_hashes(payload(photo()))))
        with self.storage.conn:
            self.storage.conn.execute("UPDATE review_message_revision SET invalidated=1 WHERE message_id=52")
        self.assertFalse(self.engine.media_evidence.match(-1001,53,policy,perceptual_hashes(payload(photo()))))

    async def test_real_document_handler_review_only_and_panel(self):
        admin=NS(id=1,is_bot=False)
        self.bot.get_chat_member.return_value=NS(status="administrator",can_restrict_members=True)
        q=NS(data="mv22:-1001:document_scan",from_user=admin,
             message=NS(chat=NS(id=-1001,type="supergroup")),answer=AsyncMock(),edit_message_text=AsyncMock())
        await handle_panel(NS(callback_query=q),self.ctx)
        self.assertIn("已保存",q.edit_message_text.await_args.args[0])
        self.bot.get_chat_member.return_value=NS(status="member")
        data=AD.encode()
        async def download(out):
            out.write(data)
        self.bot.get_file=AsyncMock(return_value=NS(file_size=len(data),download_to_memory=AsyncMock(side_effect=download)))
        await self.msg(60,"",document=NS(file_name="fixture.txt",mime_type="text/plain",file_size=len(data),file_id="t",thumbnail=None))
        self.assertIn("document_evidence_review",self.wb.queue_review.call_args.args)
        self.assertEqual(self.engine.media_evidence.status(-1001,self.engine.audit_cache_revision(-1001))[2:4],(1,1))
        self.assertNotIn(AD,str(self.actions()))
        self.llm.classify.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
