"""Opt-in, source-bound sample moderation. Telegram forwards are not group message links."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ChatType
from telegram.error import TelegramError

from .xray import analyze_profile_risk, extract_image_data_url, extract_xray

OPTION = "sample_enforcement"
PATTERN = r"^sample:pick:[0-9a-f]{16}$"
TTL = 48 * 3600
CARD_TTL = 15 * 60
INDEX_LIMIT = 30000
GROUPS = (ChatType.GROUP, ChatType.SUPERGROUP)
_LINK = re.compile(r"https://t\.me/(?:c/(\d{1,16})|([A-Za-z][A-Za-z0-9_]{3,31}))/(?:\d{1,10}/)?(\d{1,10})(?:\?single)?\Z")


def _stamp(value):
    return int(value.timestamp()) if value and hasattr(value, "timestamp") else 0


def _digest(msg):
    """Exact supported payload only; unsupported/ambiguous carriers require a group reply.

    No names, text, captions or media are retained in the group index.
    """
    if any(getattr(msg, k, None) for k in (
        "contact", "location", "venue", "poll", "dice", "game", "invoice", "paid_media",
        "story", "media_group_id", "reply_markup", "quote", "external_reply", "giveaway", "via_bot",
    )):
        return None
    media = []
    for kind in ("photo", "animation", "audio", "document", "video", "voice", "video_note", "sticker"):
        obj = getattr(msg, kind, None)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1]
        fid = getattr(obj, "file_unique_id", None)
        if not fid:
            return None
        media.append((kind, fid))
    txt, cap = getattr(msg, "text", None), getattr(msg, "caption", None)
    if not (txt or cap or media):
        return None
    entities = [(e.type, e.offset, e.length, getattr(e, "url", None),
                 getattr(e, "custom_emoji_id", None), getattr(getattr(e, "user", None), "id", None))
                for e in (getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or ())]
    return hashlib.sha256(json.dumps([txt, cap, entities, media], ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _origin(msg):
    origin = getattr(msg, "forward_origin", None)
    user = getattr(origin, "sender_user", None)
    if not user or getattr(user, "is_bot", False):
        return None
    sig = _digest(msg)
    posted = _stamp(getattr(origin, "date", None))
    return (int(user.id), posted, sig) if posted and sig else None


@dataclass
class Pending:
    owner: int
    sample: int
    signature: tuple
    expires: float
    prompt_id: int = 0


class SampleActions:
    def __init__(self, engine):
        self.engine = engine
        self.conn = engine.storage.conn
        self.pending: dict[int, Pending] = {}
        self.choices: dict[str, tuple[Pending, int, int]] = {}
        self._writes = 0
        self.active: set[tuple[int, int]] = set()
        self.versions: OrderedDict[tuple[int, int], tuple[int, int, str | None]] = OrderedDict()
        self._generation = 0
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS sample_sources (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, uid INTEGER NOT NULL,
                posted INTEGER NOT NULL, signature TEXT NOT NULL,
                PRIMARY KEY(chat_id, mid)
            );
            CREATE INDEX IF NOT EXISTS sample_sources_match ON sample_sources(uid, posted, signature);
            CREATE INDEX IF NOT EXISTS sample_sources_age ON sample_sources(posted);
            CREATE TABLE IF NOT EXISTS sample_action_receipts (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, requester INTEGER NOT NULL,
                sample_id INTEGER, score INTEGER NOT NULL, result TEXT NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(chat_id, mid)
            );
        """)

    def enabled(self, cid):
        return self.engine.storage.moderation.enabled(cid, OPTION)

    def set_enabled(self, cid, enabled):
        self.engine.storage.moderation.set_enabled(cid, OPTION, enabled)
        if not enabled:
            with self.conn:
                self.conn.execute("DELETE FROM sample_sources WHERE chat_id=?", (cid,))
            for key in list(self.versions):
                if key[0] == cid:
                    self.versions.pop(key, None)

    def observe(self, msg):
        cid = msg.chat.id
        if not self.engine.is_group_allowed(cid) or not self.enabled(cid):
            return
        user = getattr(msg, "from_user", None)
        posted = _stamp(msg.date)
        sig = _digest(msg)
        key = (cid, msg.message_id)
        self._generation += 1
        self.versions[key] = (self._generation, _stamp(getattr(msg, "edit_date", None)), sig)
        self.versions.move_to_end(key)
        while len(self.versions) > INDEX_LIMIT:
            self.versions.popitem(last=False)
        with self.conn:
            # An edit that makes a source ineligible must invalidate its old signature.
            self.conn.execute("DELETE FROM sample_sources WHERE chat_id=? AND mid=?", (cid, msg.message_id))
            if (not user or user.is_bot or getattr(msg, "sender_chat", None)
                    or getattr(msg, "forward_origin", None) or getattr(msg, "reply_to_message", None)
                    or getattr(msg, "is_automatic_forward", False) or not sig
                    or not 0 <= time.time() - posted < TTL):
                return
            self.conn.execute("INSERT INTO sample_sources VALUES (?,?,?,?,?)",
                              (cid, msg.message_id, user.id, posted, sig))
            self._writes += 1
            if self._writes == 1 or self._writes % 100 == 0:
                self.conn.execute("DELETE FROM sample_sources WHERE posted<?", (int(time.time())-TTL,))
                self.conn.execute("""DELETE FROM sample_sources WHERE rowid IN
                    (SELECT rowid FROM sample_sources ORDER BY posted DESC LIMIT -1 OFFSET ?)""", (INDEX_LIMIT,))

    def _prune(self):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v.expires > now}
        self.choices = {k: v for k, v in self.choices.items() if v[0].expires > now and self.pending.get(v[0].owner) is v[0]}

    async def authorized(self, bot, cid, requester):
        """Both requester and bot must currently have real group delete + restrict rights.

        Global owner bypass of other administrative controls is deliberately not used here.
        """
        if not self.engine.is_group_allowed(cid) or not self.engine.storage.has_group(cid) or not self.enabled(cid):
            return False
        from .guard import _extract_member_rights
        try:
            for uid in (requester, bot.id):
                member = await bot.get_chat_member(cid, uid)
                if not _extract_member_rights(member).satisfies(require_delete=True, require_restrict=True):
                    return False
            return True
        except TelegramError:
            return False

    async def offer(self, bot, msg, sample_id, report):
        uid = msg.from_user.id
        sig = _origin(msg)
        self._prune()
        self.pending.pop(uid, None)
        if not sig:
            await msg.reply_text(report + "\n\n⚠️ 无法验证转发的原发件人/载体。请在原群回复广告发送 /checkspam。仅存档，未处罚。",
                                 disable_web_page_preview=True)
            return
        if not 0 <= time.time() - sig[1] < TTL:
            await msg.reply_text(report + "\n\n⚠️ 原消息已超删除时限或时间无效，未处罚。", disable_web_page_preview=True)
            return
        pending = Pending(uid, sample_id, sig, time.time()+CARD_TTL)
        rows = self.conn.execute("""SELECT chat_id, mid FROM sample_sources
             WHERE uid=? AND posted=? AND signature=? ORDER BY chat_id,mid LIMIT 21""", sig).fetchall()
        buttons = []
        for row in rows[:20]:
            cid, mid = row["chat_id"], row["mid"]
            if not await self.authorized(bot, cid, uid):
                continue
            title = self.engine.get_group_settings(cid).chat_title or str(cid)
            token = secrets.token_hex(8)
            self.choices[token] = (pending, cid, mid)
            row_buttons = [InlineKeyboardButton(f"确认来源：{title[:24]} · #{mid}", callback_data=f"sample:pick:{token}")]
            if str(cid).startswith("-100"):
                row_buttons.append(InlineKeyboardButton("查看原消息", url=f"https://t.me/c/{str(cid)[4:]}/{mid}"))
            buttons.append(row_buttons)
            if len(buttons) == 5:
                break
        self.pending[uid] = pending
        tip = ("已找到可能的群消息，请确认原群与消息编号；确认后重新按该群设置审核并执行。"
               if buttons else "未找到可验证的原群记录。请回复本诊断发送原消息链接；若消息未被开启联动后的索引记录，请在原群回复 /checkspam（先从 /config 开启联动）。")
        sent = await msg.reply_text(report + "\n\n" + tip + "\n（普通转发不携带原群消息 ID；未处置，15 分钟内有效。）",
                                    reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
                                    disable_web_page_preview=True)
        pending.prompt_id = sent.message_id

    async def _fresh_source(self, bot, pending, cid, mid):
        """Re-fetch through Telegram forward into the requesting admin's private chat;
        never follow URLs in the advertisement itself. The returned forward must match
        the original user, date, exact payload. Remove the verifier copy best-effort."""
        if pending.expires <= time.time() or not await self.authorized(bot, cid, pending.owner):
            return None
        # Forwarding a message that was itself forwarded can expose the FIRST
        # author's identity rather than the member who posted it to this group.
        # Only an actual observed, direct group message establishes that actor.
        row = self.conn.execute("SELECT uid,posted,signature FROM sample_sources WHERE chat_id=? AND mid=?",
                                (cid, mid)).fetchone()
        if not row or tuple(row) != pending.signature:
            return None
        copy = None
        try:
            chat = await bot.get_chat(cid)
            if chat.type not in GROUPS or chat.id != cid:
                return None
            copy = await bot.forward_message(pending.owner, cid, mid, disable_notification=True)
            if _origin(copy) != pending.signature:
                return None
            current = self.conn.execute("SELECT uid,posted,signature FROM sample_sources WHERE chat_id=? AND mid=?",
                                        (cid, mid)).fetchone()
            if not current or tuple(current) != pending.signature:
                return None
            orig = copy.forward_origin
            data = copy.to_dict()
            data.update(chat={"id": cid, "type": chat.type, "title": chat.title or str(cid)},
                        message_id=mid, date=pending.signature[1], **{"from": orig.sender_user.to_dict()})
            for key in ("forward_origin", "sender_chat", "is_automatic_forward", "reply_to_message"):
                data.pop(key, None)
            return Message.de_json(data, bot)
        except TelegramError:
            return None
        finally:
            if copy is not None:
                try:
                    await bot.delete_message(pending.owner, copy.message_id)
                except TelegramError:
                    pass

    async def on_link(self, bot, msg):
        self._prune()
        pending = self.pending.get(msg.from_user.id)
        if not pending or not msg.reply_to_message or msg.reply_to_message.message_id != pending.prompt_id:
            return False
        match = _LINK.fullmatch((msg.text or "").strip())
        if not match:
            await msg.reply_text("请只发送原群的 Telegram 消息链接，或在原群回复广告发送 /checkspam。")
            return True
        numeric, username, mid = match.groups()
        try:
            chat = await bot.get_chat(int("-100"+numeric) if numeric else "@"+username)
            if chat.type not in GROUPS:
                raise ValueError("not a group")
        except (TelegramError, ValueError):
            await msg.reply_text("⚠️ 无法定位原群，未处置。")
            return True
        result = await self.execute_forward(bot, pending, chat.id, int(mid))
        await msg.reply_text(result, disable_web_page_preview=True)
        return True

    async def execute_forward(self, bot, pending, cid, mid):
        if self.pending.get(pending.owner) is not pending or pending.expires <= time.time():
            return "⚠️ 样本确认已失效，请重新转发。"
        # Consume before awaiting the API; simultaneous clicks cannot start two reviews.
        self.pending.pop(pending.owner, None)
        target = await self._fresh_source(bot, pending, cid, mid)
        if target is None:
            return "⚠️ 原消息已变化、不可转发、无法匹配或权限不足。未删除、未处罚。请在原群回复 /checkspam。"
        async def revalidate():
            return await self._fresh_source(bot, pending, cid, mid) is not None
        return await self.review(bot, target, pending.owner, sample_id=pending.sample, revalidate=revalidate)

    async def _protect(self, bot, msg, requester):
        cid = msg.chat.id
        if not await self.authorized(bot, cid, requester):
            return "本群样本查杀未开启，或机器人/管理员缺少删除与限制成员权限"
        gs = self.engine.get_group_settings(cid)
        if not gs.enabled:
            return "本群已暂停审核"
        if not 0 <= time.time() - _stamp(msg.date) < TTL or not msg.message_id:
            return "消息已超过 48 小时或时间无效"
        user = msg.from_user
        sender_chat = getattr(msg, "sender_chat", None)
        if getattr(msg, "is_automatic_forward", False) or (sender_chat and sender_chat.id == cid):
            return "关联频道或匿名管理员身份受保护"
        if sender_chat:
            if gs.external_channel_mode == "allow":
                return "本群已放行外部频道身份"
            try:
                chat = await bot.get_chat(cid)
                if getattr(chat, "linked_chat_id", None) == sender_chat.id:
                    return "关联频道身份受保护"
            except TelegramError:
                return "无法实时核实关联频道身份"
            return None
        if not user or user.is_bot:
            return "机器人或未知发送者身份，请人工复核"
        if self.engine.is_owner(user.id) or self.engine.storage.is_trusted(cid, user.id):
            return "目标受主人或白名单保护"
        # Always fresh, independent from the owner's configured bypass or stale admin cache.
        try:
            member = await bot.get_chat_member(cid, user.id)
            if member.status not in ("member", "restricted") or (
                member.status == "restricted" and not getattr(member, "is_member", False)
            ):
                return "目标不是可核实的普通在群成员，未处罚"
        except TelegramError:
            return "无法实时核实目标身份，未处罚"
        return None

    async def review(self, bot, msg, requester, *, sample_id=None, revalidate=None):
        key = (msg.chat.id, msg.message_id)
        if key in self.active:
            return "此原消息正在复查，请等待，不重复执行。"
        self.active.add(key)
        try:
            return await self._review(bot, msg, requester, sample_id=sample_id, revalidate=revalidate)
        finally:
            self.active.discard(key)

    async def _review(self, bot, msg, requester, *, sample_id=None, revalidate=None):
        cid, mid = msg.chat.id, msg.message_id
        err = await self._protect(bot, msg, requester)
        if err:
            return f"⚠️ 样本查杀：{err}。未处置。"
        existing = self.conn.execute("SELECT result FROM sample_action_receipts WHERE chat_id=? AND mid=?", (cid, mid)).fetchone()
        if existing:
            return "已有查杀记录，不重复执行：" + existing["result"]
        gs = self.engine.get_group_settings(cid)
        if not self.engine.llm.is_configured:
            return "⚠️ 未配置 AI，未确认广告，不执行处罚。"
        channel = getattr(msg, "sender_chat", None)
        clean = 0 if channel else self.engine.storage.get_clean_count(cid, msg.from_user.id)
        xray = extract_xray(msg, is_edited=bool(msg.edit_date))
        from .moderation_v22 import pilot_moderation
        mod = pilot_moderation(self.engine, cid)
        if mod and not self.engine.mod_v22.try_ai(time.monotonic()):
            return "⚠️ AI 服务暂时退避，未确认广告，未处罚。"
        try:
            profile = {} if channel else await self.engine.get_profile(bot, msg.from_user)
            image = await extract_image_data_url(bot, msg) if gs.vision_enabled and self.engine.llm.vision_supported else None
            summary = xray.format_for_ai(profile=profile, recent_context=[], user_fragments=[],
                                         clean_count=clean, vision_attached=bool(image))
            self.engine.storage.inc_metric(cid, "ai_checks")
            if image:
                self.engine.storage.inc_metric(cid, "vision_checks")
            verdict = await self.engine.llm.classify(summary_text=summary, group_topic=gs.group_topic,
                                                      image_data_url=image, allow_vision=gs.vision_enabled)
            self.engine.storage.record_token_usage(cid, verdict.prompt_tokens, verdict.completion_tokens, verdict.cached_tokens)
            if mod:
                self.engine.mod_v22.ai_available(cid)
        except asyncio.CancelledError:
            if mod:
                self.engine.mod_v22.release_probe()
            raise
        except Exception:
            if mod:
                self.engine.mod_v22.ai_failure(cid, time.monotonic(), attempted=True)
            self.engine.storage.inc_metric(cid, "ai_errors")
            return "⚠️ AI 审核异常，未确认广告，未处罚。"
        # This additional opt-in path is conservative: inconsistent label/score never auto-punishes.
        flags, boost, _ = analyze_profile_risk(profile, clean_count=clean)
        minimum = 35 if any("隔断混淆" in f or "引流" in f for f in flags) else 45
        score = min(100, verdict.score + boost) if boost > 0 and verdict.score >= minimum else verdict.score
        if revalidate and not await revalidate():
            return "⚠️ 审核期间原消息已变化或不可读取，未处罚。"
        err = await self._protect(bot, msg, requester)
        if err:
            return f"⚠️ 样本查杀：{err}。未处置。"
        current = self.engine.get_group_settings(cid)
        # If scoring context changed during the review, a new review is required.
        if (gs.group_topic, gs.vision_enabled) != (current.group_topic, current.vision_enabled) or (gs.dry_run and not current.dry_run):
            return "⚠️ 群审核配置已变化，请重新查杀。"
        action = ("ban" if score >= current.spam_score else "mute_review"
                  if current.gray_zone_mute and score >= max(60, current.spam_score-15) else None)
        reason = f"样本复查{f' #{sample_id}' if sample_id else ''}：{verdict.reason}"
        if not verdict.is_spam or not action:
            return f"🔎 原群复查 {score}/100，未达到明确广告处置条件，未处罚。"
        # A dry-run does not consume a real-action reservation.
        if not current.dry_run:
            with self.conn:
                self.conn.execute("DELETE FROM sample_action_receipts WHERE created<?", (int(time.time())-TTL,))
                claimed = self.conn.execute("INSERT OR IGNORE INTO sample_action_receipts VALUES (?,?,?,?,?,?,?)",
                                            (cid, mid, requester, sample_id, score, "执行中/待核实", int(time.time()))).rowcount
            if not claimed:
                return "已有执行记录，不重复处置。"
        try:
            result = await self.engine.enforce_action(bot, msg, current, action=action,
                      trigger_type=("ai_vision" if verdict.used_vision else "ai_text") if action=="ban" else "gray_zone",
                      score=score, reason=reason, xray=xray, profile=profile, exact_sample=True)
            result = result or "未完成操作；请人工复核"
        except Exception:
            result = "执行异常，结果不确定；请人工复核，不自动重试"
        if not current.dry_run:
            with self.conn:
                self.conn.execute("UPDATE sample_action_receipts SET result=? WHERE chat_id=? AND mid=?", (result, cid, mid))
        return f"🛡 样本查杀结果\n群：{current.chat_title or cid} · 原消息 #{mid}\n风险分：{score}/100\n{result}"


def service(context):
    return context.application.bot_data["sample_actions"]


async def cmd_checkspam(update, context):
    msg = update.message
    user = update.effective_user
    if not msg or not user or getattr(msg, "sender_chat", None):
        return
    s = service(context)
    if not await s.authorized(context.bot, msg.chat.id, user.id):
        # No feedback to ordinary unauthorized users, but tell real administrators
        # when their group switch or bot rights prevent this administrative action.
        from .guard import _extract_member_rights
        try:
            rights = _extract_member_rights(await context.bot.get_chat_member(msg.chat.id, user.id))
        except TelegramError:
            return
        if rights.is_admin and s.engine.is_group_allowed(msg.chat.id):
            s.engine.mark_command_handled(msg.chat.id, msg.message_id)
            await msg.reply_text("⚠️ 本群样本查杀未开启或权限不足，请检查 /config 和机器人管理权限。")
        return
    s.engine.mark_command_handled(msg.chat.id, msg.message_id)
    target = msg.reply_to_message
    if not target or target.chat.id != msg.chat.id:
        await msg.reply_text("请回复本群真实广告消息发送 /checkspam。")
        return
    # Revalidate through the observed source index if available. A reply to an
    # unsupported carrier can still be explicitly checked using its actual message.
    sig = _digest(target)
    key = (target.chat.id, target.message_id)
    version = s.versions.get(key)
    if version and (version[1], version[2]) != (_stamp(target.edit_date), sig):
        await msg.reply_text("⚠️ 原消息已编辑，请重新回复最新消息复查。")
        return
    async def revalidate():
        latest = s.versions.get(key)
        return latest == version
    result = await s.review(context.bot, target, user.id, revalidate=revalidate)
    # Keep member details out of the group receipt when possible.
    try:
        await context.bot.send_message(user.id, result, disable_web_page_preview=True)
        await msg.reply_text("🔎 复查结果已发送私聊。")
    except TelegramError:
        await msg.reply_text(result, disable_web_page_preview=True)


async def handle_sample_callback(update, context):
    q = update.callback_query
    s = service(context)
    s._prune()
    if not q or not q.message or q.message.chat.type != ChatType.PRIVATE:
        return
    token = q.data.split(":")[-1]
    choice = s.choices.get(token)
    if not choice or choice[0].owner != q.from_user.id or choice[0].prompt_id != q.message.message_id:
        await q.answer("确认已失效，请重新转发。", show_alert=True)
        return
    await q.answer("正在核验原消息并复查…")
    result = await s.execute_forward(context.bot, *choice)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    await q.message.reply_text(result, disable_web_page_preview=True)
