"""Optional local media evidence. Results are never automatic sanction inputs."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, ImageStat
from telegram.constants import ChatType
from telegram.error import TelegramError

from .review_lifecycle import ReviewToken
from .rules import evaluate_basic_rules
from .xray import MessageXRay, normalize_and_detect_obfuscation

MAX_DOCUMENT = 2 * 1024 * 1024
MAX_TEXT = 12_000
MAX_PAGES = 3
MAX_SOURCES = 64
MAX_GLOBAL = 2048
TTL = 7 * 86400


def photo_supported(msg) -> bool:
    # Do not learn from thumbnails of videos/documents, stickers, or albums.
    return bool(getattr(msg, "photo", None) and not getattr(msg, "media_group_id", None))


def perceptual_hashes(data_url: str) -> tuple[str, ...]:
    """Grayscale difference hashes of full image and overlapping crops."""
    if not data_url.startswith("data:image/jpeg;base64,") or len(data_url) > 2_000_000:
        return ()
    try:
        data = base64.b64decode(data_url.split(",", 1)[1], validate=True)
        with Image.open(io.BytesIO(data)) as src:
            if src.format != "JPEG" or src.width * src.height > 768 * 768 or min(src.size) < 32:
                return ()
            im = ImageOps.autocontrast(src.convert("L"))
            w, h = im.size
            boxes = [(0, 0, w, h)]
            # Overlapping 80% crops allow moderate trimming; not arbitrary edits.
            for x, y in ((0, 0), (.1, .1), (.2, .2), (0, .2), (.2, 0)):
                boxes.append((int(w*x), int(h*y), int(w*(x+.8)), int(h*(y+.8))))
            hashes = set()
            for box in boxes:
                patch = im.crop(box).resize((9, 8), Image.Resampling.LANCZOS)
                if ImageStat.Stat(patch).stddev[0] < 14:
                    continue
                px = list(patch.tobytes())
                bits = 0
                for y in range(8):
                    for x in range(8):
                        bits = (bits << 1) | (px[y*9+x] < px[y*9+x+1])
                # A flat or repetitive directional gradient is not useful evidence.
                if 10 <= bits.bit_count() <= 54:
                    hashes.add(f"{bits:016x}")
            return tuple(sorted(hashes))
    except (OSError, ValueError, TypeError):
        return ()


def closest(a, b) -> int:
    return min(((int(x, 16) ^ int(y, 16)).bit_count() for x in a for y in b), default=65)


class MediaEvidence:
    def __init__(self, conn, lifecycle):
        self.conn, self.lifecycle = conn, lifecycle
        conn.executescript("""
          CREATE TABLE IF NOT EXISTS media_ad_images(
            chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, actor INTEGER NOT NULL,
            revision TEXT NOT NULL, generation INTEGER NOT NULL,
            global_policy INTEGER NOT NULL, group_policy INTEGER NOT NULL,
            hashes TEXT NOT NULL, created INTEGER NOT NULL,
            PRIMARY KEY(chat_id,mid)
          );
          CREATE INDEX IF NOT EXISTS media_ad_images_created ON media_ad_images(created);
          CREATE TABLE IF NOT EXISTS media_evidence_hits(
            chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, kind TEXT NOT NULL,
            created INTEGER NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY(chat_id,mid,kind)
          );
          CREATE INDEX IF NOT EXISTS media_evidence_hits_created ON media_evidence_hits(created);
          CREATE TABLE IF NOT EXISTS media_evidence_totals(
            chat_id INTEGER PRIMARY KEY, matches INTEGER NOT NULL DEFAULT 0,
            documents INTEGER NOT NULL DEFAULT 0, findings INTEGER NOT NULL DEFAULT 0,
            unavailable INTEGER NOT NULL DEFAULT 0
          );
        """)
        conn.commit()

    def prune(self, cid, policy):
        cutoff = int(time.time()) - TTL
        with self.conn:
            self.conn.execute("DELETE FROM media_ad_images WHERE created<?", (cutoff,))
            self.conn.execute("DELETE FROM media_ad_images WHERE chat_id=? AND (global_policy<>? OR group_policy<>?)",
                              (cid, *policy))
            self.conn.execute("DELETE FROM media_ad_images WHERE chat_id=? AND mid NOT IN "
                              "(SELECT mid FROM media_ad_images WHERE chat_id=? ORDER BY created DESC,mid DESC LIMIT ?)",
                              (cid, cid, MAX_SOURCES))
            self.conn.execute("DELETE FROM media_ad_images WHERE rowid NOT IN "
                              "(SELECT rowid FROM media_ad_images ORDER BY created DESC,rowid DESC LIMIT ?)", (MAX_GLOBAL,))

    def rows(self, cid, policy):
        self.prune(cid, policy)
        rows = self.conn.execute("SELECT * FROM media_ad_images WHERE chat_id=?", (cid,)).fetchall()
        valid, invalid = [], []
        for row in rows:
            token = ReviewToken(cid, row["mid"], row["actor"], row["revision"], row["generation"])
            if self.lifecycle.current(token):
                valid.append(row)
            else:
                invalid.append((cid, row["mid"]))
        if invalid:
            with self.conn:
                self.conn.executemany("DELETE FROM media_ad_images WHERE chat_id=? AND mid=?", invalid)
        return valid

    def confirm(self, token, policy, hashes):
        if not hashes or not self.lifecycle.current(token):
            return False
        with self.conn:
            self.conn.execute("""INSERT OR REPLACE INTO media_ad_images
              VALUES(?,?,?,?,?,?,?,?,?)""", (token.chat_id, token.message_id, token.actor_id,
              token.revision, token.session_generation, *policy, json.dumps(hashes), int(time.time())))
        self.prune(token.chat_id, policy)
        return True

    def match(self, cid, mid, policy, hashes):
        if not hashes:
            return None
        best = None
        for row in self.rows(cid, policy):
            if row["mid"] == mid:
                continue
            try:
                distance = closest(hashes, json.loads(row["hashes"]))
            except (TypeError, ValueError):
                continue
            if distance <= 6 and (best is None or distance < best[1]):
                best = row["mid"], distance
        return best

    def clear(self, cid):
        with self.conn:
            return self.conn.execute("DELETE FROM media_ad_images WHERE chat_id=?", (cid,)).rowcount

    def count(self, cid, key):
        if key not in ("matches", "documents", "findings", "unavailable"):
            raise ValueError("unknown counter")
        with self.conn:
            self.conn.execute(f"""INSERT INTO media_evidence_totals(chat_id,{key}) VALUES(?,1)
              ON CONFLICT(chat_id) DO UPDATE SET {key}={key}+1""", (cid,))

    def record_hit(self, cid, mid, kind, reason):
        if kind not in ("image", "document"):
            raise ValueError("unknown evidence")
        now = int(time.time())
        with self.conn:
            self.conn.execute("""INSERT OR REPLACE INTO media_evidence_hits
              VALUES(?,?,?,?,?)""", (cid, mid, kind, now, reason[:160]))
            self.conn.execute("DELETE FROM media_evidence_hits WHERE created<?", (now-2*86400,))
            self.conn.execute("DELETE FROM media_evidence_hits WHERE chat_id=? AND rowid NOT IN "
                              "(SELECT rowid FROM media_evidence_hits WHERE chat_id=? ORDER BY created DESC,rowid DESC LIMIT 50)",
                              (cid,cid))
            self.conn.execute("DELETE FROM media_evidence_hits WHERE rowid NOT IN "
                              "(SELECT rowid FROM media_evidence_hits ORDER BY created DESC,rowid DESC LIMIT 4000)")

    def recent(self, cid):
        return self.conn.execute("""SELECT mid,kind,reason FROM media_evidence_hits
             WHERE chat_id=? AND created>=? ORDER BY created DESC,rowid DESC LIMIT 4""",
             (cid, int(time.time())-2*86400)).fetchall()

    def status(self, cid, policy):
        row = self.conn.execute("SELECT matches,documents,findings,unavailable FROM media_evidence_totals "
                                "WHERE chat_id=?", (cid,)).fetchone()
        return (len(self.rows(cid, policy)), *(tuple(row) if row else (0, 0, 0, 0)))


def document_kind(msg):
    doc = getattr(msg, "document", None)
    if not doc:
        return None
    suffix = Path(getattr(doc, "file_name", "") or "").suffix.lower()
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if suffix == ".txt" and mime in ("", "text/plain", "application/octet-stream"):
        return "txt"
    if suffix == ".pdf" and mime in ("", "application/pdf", "application/octet-stream"):
        return "pdf"
    return None


def pdf_tools() -> tuple[bool, bool]:
    pdf = all(shutil.which(x) for x in ("pdfinfo", "pdftotext", "prlimit"))
    return pdf, bool(pdf and shutil.which("pdftoppm") and shutil.which("zbarimg"))


@dataclass(frozen=True)
class DocumentInspection:
    available: bool
    text: str = ""
    has_qr: bool = False
    limited: bool = False


async def _bounded_command(*args: str, cap: int = 64_000, timeout: float = 3,
                           allowed_rc: tuple[int, ...] = (0,)) -> bytes | None:
    """No shell; Linux resource limits, time limit, and output cap. Never fetch URLs."""
    proc = None
    try:
        limiter, executable = shutil.which("prlimit"), shutil.which(args[0])
        if not limiter or not executable:
            return None
        # No runtime secrets/API tokens or arbitrary caller environment in
        # offline recognizers; fixed locale for machine-readable PDF metadata.
        strict = args[0] in ("pdfinfo", "pdftotext", "pdftoppm")
        proc = await asyncio.create_subprocess_exec(
            limiter, "--as=402653184", "--cpu=3", "--fsize=8388608", "--nofile=48", "--",
            executable, *args[1:], stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if strict else asyncio.subprocess.DEVNULL,
            env={"PATH": os.defpath, "LC_ALL": "C", "HOME": "/nonexistent"},
        )
        async with asyncio.timeout(timeout):
            # Read both streams concurrently, bounded. Any stderr from
            # Poppler indicates a malformed/unsupported file or renderer issue.
            async def read_output(stream, limit):
                output = bytearray()
                while chunk := await stream.read(4096):
                    output.extend(chunk)
                    if len(output) > limit:
                        raise ValueError("recognizer output too large")
                return bytes(output)
            if strict:
                reads = [asyncio.create_task(read_output(proc.stdout, cap)),
                         asyncio.create_task(read_output(proc.stderr, 4096))]
                try:
                    output, errors = await asyncio.gather(*reads)
                finally:
                    for task in reads:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*reads, return_exceptions=True)
                if errors:
                    return None
            else:
                output = await read_output(proc.stdout, cap)
            if await proc.wait() not in allowed_rc:
                return None
        return output
    except (OSError, TimeoutError, ValueError):
        return None
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()


async def inspect_document(data: bytes, kind: str, *, qr: bool = True) -> DocumentInspection:
    if not data or len(data) > MAX_DOCUMENT:
        return DocumentInspection(False)
    if kind == "txt":
        if b"\0" in data:
            return DocumentInspection(False)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return DocumentInspection(False)
        return DocumentInspection(True, text[:MAX_TEXT], limited=len(text) > MAX_TEXT)
    if kind != "pdf" or not data.startswith(b"%PDF-") or not pdf_tools()[0]:
        return DocumentInspection(False)
    # Temporary local regular file only. Poppler interprets PDF page content,
    # not scripts, attachments, forms, or link targets. Limit page count and resources.
    try:
        async with asyncio.timeout(12):
            with tempfile.TemporaryDirectory(prefix="adkiller-doc-") as folder:
                path = Path(folder) / "input.pdf"
                path.write_bytes(data)
                info = await _bounded_command("pdfinfo", str(path), cap=16000)
                if not info or not re.search(rb"^Encrypted:\s+no\b", info, re.M):
                    return DocumentInspection(False)
                pages = re.search(rb"^Pages:\s+(\d+)\s*$", info, re.M)
                if not pages or int(pages[1]) < 1:
                    return DocumentInspection(False)
                page_count = min(MAX_PAGES, int(pages[1]))
                out = await _bounded_command("pdftotext", "-f", "1", "-l", str(page_count),
                                             "-enc", "UTF-8", str(path), "-")
                if out is None:
                    return DocumentInspection(False)
                text = out.decode("utf-8", errors="replace").replace("\0", "")
                found_qr = False
                qr_ready = qr and pdf_tools()[1]
                if qr_ready:
                    prefix = str(Path(folder) / "page")
                    rendered = await _bounded_command("pdftoppm", "-f", "1", "-l", str(page_count),
                                                      "-scale-to", "768", "-png", str(path), prefix)
                    if rendered is None:
                        qr_ready = False
                    else:
                        rendered_pages = sorted(Path(folder).glob("page-*.png"))[:MAX_PAGES]
                        if len(rendered_pages) != page_count:
                            qr_ready = False
                        for page in rendered_pages:
                            if page.stat().st_size > 3_000_000:
                                qr_ready = False
                                continue
                            found = await _bounded_command("zbarimg", "--quiet", "--raw", "-Sdisable",
                                                           "-Sqrcode.enable", str(page), cap=4096, allowed_rc=(0,4))
                            if found is None:
                                qr_ready = False
                            elif found.strip():
                                found_qr = True
                return DocumentInspection(True, text[:MAX_TEXT], found_qr,
                                          int(pages[1]) > MAX_PAGES or len(text) > MAX_TEXT or (qr and not qr_ready))
    except (OSError, TimeoutError):
        return DocumentInspection(False)


class _LimitedBuffer(io.BytesIO):
    def write(self, value):
        if self.tell() + len(value) > MAX_DOCUMENT:
            raise ValueError("document download exceeded size")
        return super().write(value)


async def scan_message_document(bot, msg):
    kind = document_kind(msg)
    doc = getattr(msg, "document", None)
    size = getattr(doc, "file_size", None)
    if kind is None or not isinstance(size, int) or not 0 < size <= MAX_DOCUMENT:
        return DocumentInspection(False)
    try:
        async with asyncio.timeout(8):
            remote = await bot.get_file(doc.file_id)
            remote_size = getattr(remote, "file_size", None)
            if not isinstance(remote_size, int) or not 0 < remote_size <= MAX_DOCUMENT or remote_size != size:
                return DocumentInspection(False)
            buf = _LimitedBuffer()
            await remote.download_to_memory(out=buf)
            data = buf.getvalue()
            if len(data) != size:
                return DocumentInspection(False)
    except (TelegramError, ValueError, OSError, TimeoutError):
        return DocumentInspection(False)
    return await inspect_document(data, kind)


def document_review_reason(result: DocumentInspection, cutoff: int) -> str:
    if not result.available:
        return ""
    if result.has_qr:
        return "文档含二维码；仅本地识别，未访问链接，待人工核实"
    n, flags = normalize_and_detect_obfuscation(result.text)
    urls = re.findall(r"(?:https?://|tg://|t\.me/)\S+", n, re.I)[:20]
    verdict = evaluate_basic_rules(MessageXRay(text=result.text, normalized_text=n,
                                               plain_urls=urls, obfuscation_flags=flags),
                                   {}, pure_content_only=True)
    if verdict.score >= max(60, cutoff - 15):
        return "文档文字命中本地广告特征；仅人工复核（不发送文档文字给 AI）"
    return ""


async def cmd_confirm_ad_image(update, context):
    """A genuine group administrator explicitly labels the exact replied photo."""
    from .moderation_v22 import _authorized, pilot_moderation
    from .xray import extract_image_data_url
    msg, sender = update.message, update.effective_user
    if not msg or not sender or getattr(msg, "sender_chat", None) or msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    engine = context.application.bot_data["engine"]
    cid = msg.chat.id
    if not await _authorized(engine, context.bot, cid, sender):
        return
    engine.mark_command_handled(cid, msg.message_id)
    def enabled():
        gs = engine.get_group_settings(cid)
        return gs.enabled and not gs.dry_run and pilot_moderation(engine, cid) and engine.mod_v22.settings(cid)["image_sim"]
    target = getattr(msg, "reply_to_message", None)
    if not enabled():
        return await msg.reply_text("图片相似度未开启、处于试运行或本群审核暂停，未保存。")
    if (not target or target.chat.id != cid or not photo_supported(target)
            or getattr(target, "forward_origin", None) or getattr(target, "is_automatic_forward", False)):
        return await msg.reply_text("请直接回复本群已人工确认的单张广告原图发送 /adimage；不要回复转发或相册。")
    token = engine.capture_review_token(target)
    if not token:
        return await msg.reply_text("无法核实此原图当前消息版本，请回复机器人已接收的最新原图。未保存。")
    policy = engine.audit_cache_revision(cid)
    try:
        async with asyncio.timeout(10):
            async with engine._image_readers:
                data = await extract_image_data_url(context.bot, target)
            hashes = await asyncio.to_thread(perceptual_hashes, data) if data else ()
    except (TimeoutError, OSError):
        hashes = ()
    if (not await _authorized(engine, context.bot, cid, sender) or not enabled()
            or engine.audit_cache_revision(cid) != policy or not engine.review_token_current(token)):
        return await msg.reply_text("权限、原图版本或审核设置已经变化，未保存。")
    if not engine.media_evidence.confirm(token, policy, hashes):
        return await msg.reply_text("原图无法提取有效特征（例如纯色、过小或下载失败），未保存。")
    await msg.reply_text("已保存此原图的本群相似图片特征（7 天内有效）；只供人工复核，不自动封禁。")
