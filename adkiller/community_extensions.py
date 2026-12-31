"""Optional group tools: resources, welcoming, RSVP, announcements, badges and transparency."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO

from PIL import Image, ImageDraw
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, LinkPreviewOptions
from telegram.constants import ChatMemberStatus, ChatType, MessageEntityType
from telegram.error import BadRequest, TelegramError

from .module_roles import module_allowed
from .community_extensions_store import ExtensionStore
from .community_points import CommunityPoints, TITLE as POINTS_TITLE

from .group_migration import migration_io

logger = logging.getLogger(__name__)
COMMUNITY_EXTENSION_PATTERN = r"^ce:[a-z0-9:_-]{1,58}$"
GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
FEATURES = {
    "resources": "📚 资料库／自动回复",
    "onboarding": "👋 新人引导",
    "events": "🗓 活动日历",
    "announcements": "📣 定时公告",
    "badges": "🏅 贡献徽章",
    "transparency": "🛡 审核规则说明",
    "welcome": "🎨 欢迎卡编辑器",
}
CAPACITY_HELP = "人数（1–100）｜候补确认时限（5–1440 分钟）｜开场前私聊提醒（0–10080 分钟；0=关）"
DATE_HELP = "YYYY-MM-DD HH:MM +08:00（也可填其他明确的 UTC 时区偏移）"
FORMS = {
    "resource": "请回复 2–3 行：\n分类｜标题\n正文\n关键词｜冷却秒数（可选；15–3600 秒）\n留空关键词表示仅显示在资料库。正文可用 \\n 表示换行。",
    "event": f"请回复 4 行：\n标题\n开始时间：{DATE_HELP}\n{CAPACITY_HELP}\n简短简介（可选）。",
    "attendance_setup": "请回复核销窗口：开始前分钟数（0–120）｜开始后分钟数（1–1440）。例如 30｜120。到达窗口后才可领取核销码，原活动报名不变。",
    "attendance_redeem": "请现场核对持码人 Telegram 账号 ID（应与本人 Bot 私聊显示的 ID 一致），在此私聊回复：成员数字 ID｜24 位核销码。每人仅核销一次。仅确认真实到场，禁止代签或公开核销码。",
    "attendance_revoke": "请回复要撤销当前未使用核销码的成员数字 ID。已核销记录不会修改；该成员仍可在窗口内重新领取。",
    "announcement": f"请回复 3 行：\n发送时间：{DATE_HELP}\n置顶时长（0–10080 分钟；0=不置顶）\n公告正文（可多行）。",
    "badge": "请回复 2–3 行：\n群成员数字 ID\n徽章名称\n简短理由（可选）。",
    "title": "请回复欢迎卡标题（最多 70 字）；输入 - 恢复默认。",
    "body": "请回复欢迎卡正文（最多 550 字），可用 {name} 和 {group}；输入 - 恢复默认。",
    "photo": "请直接回复一张照片保存为封面；输入 - 使用主题纯色封面。",
    "rules": "请回复本群的具体群规（最多 1000 字）。输入 - 恢复默认。",
    "contact": "请回复管理员联系入口（仅 https://t.me/用户名），或输入 - 清除。",
    "points_daily": "请回复每日签到固定奖励积分（1–100）。保存后切换到固定模式。",
    "points_random": "请回复每日签到随机积分范围，例如 1-10（两个 1–100 的整数，含上下限）。保存后切换到随机模式。",
    "points_zone": "请回复群签到时区的 UTC 偏移，例如 +08:00（-12:00 至 +14:00，固定偏移）。",
    "points_task": "请回复至少三行：\n任务名称（60 字内）\n奖励积分（1–1000）\n完成要求及如何提供凭据（最多 500 字）。积分仅供社区荣誉，不得兑换或下注。",
}
PALETTES = {
    "blue": ("#19355d", "#3262a7", "蓝色"),
    "green": ("#164131", "#28865a", "绿色"),
    "rose": ("#703739", "#c15d6b", "玫红"),
    "purple": ("#413760", "#7861ac", "紫色"),
}
ANNOUNCEMENT_STATES = {
    "queued": "待发", "sending": "发送中", "posted": "已发送", "failed": "发送失败",
    "expired": "超时跳过", "unknown": "发送结果不明，未自动重发", "cancelled": "已取消",
}


def _text(raw: str, length: int, *, empty=False) -> str:
    value = raw.strip()
    if not (0 if empty else 1) <= len(value) <= length:
        raise ValueError(f"字数需为 {'0' if empty else '1'}–{length}。")
    return value


def _number(raw: str, low: int, high: int) -> int:
    value = raw.strip()
    if not re.fullmatch(r"[0-9]{1,16}", value) or not low <= int(value) <= high:
        raise ValueError(f"请输入 {low}–{high} 之间的整数。")
    return int(value)


def _columns(raw: str, count: int):
    result = re.split(r"[|｜]", raw)
    if len(result) != count:
        raise ValueError("请按提示使用「｜」分隔字段。")
    return [s.strip() for s in result]


def _timestamp(raw: str, now: int) -> tuple[int, str]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{2}:\d{2}", raw):
        raise ValueError("请使用明确日期、分钟和时区，例如 2027-01-01 20:00 +08:00。")
    zone = raw[-6:]
    minutes = int(zone[1:3]) * 60 + int(zone[4:])
    if int(zone[4:]) > 59 or not -720 <= minutes * (1 if zone[0] == "+" else -1) <= 840:
        raise ValueError("不支持这个时区偏移。")
    try:
        date = datetime.strptime(raw, "%Y-%m-%d %H:%M %z")
        stamp = int(date.timestamp())
    except (ValueError, OverflowError) as exc:
        raise ValueError("日期或时间无效。") from exc
    if not now < stamp <= now + 366 * 86400:
        raise ValueError("请安排在当前时间之后、一年之内。")
    return stamp, zone


def _when(stamp: int, zone: str) -> str:
    delta = (int(zone[1:3]) * 60 + int(zone[4:])) * (1 if zone[0] == "+" else -1)
    return datetime.fromtimestamp(stamp, timezone(timedelta(minutes=delta))).strftime("%Y-%m-%d %H:%M") + f" {zone}"


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _button(label, payload):
    # Telegram limits callback data to 64 bytes; callers use short ASCII IDs and tokens only.
    return InlineKeyboardButton(label, callback_data=payload)


def _markup(rows):
    return InlineKeyboardMarkup(rows)


def _is_active(member) -> bool:
    return member.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER) or (
        member.status == ChatMemberStatus.RESTRICTED and bool(getattr(member, "is_member", False))
    )


@dataclass(frozen=True)
class InputDraft:
    token: str
    feature: str
    field: str
    chat: int
    actor: int
    origin: int
    thread: int | None
    prompt: int
    expires: float
    row: int = 0


class CommunityExtensions:
    def __init__(self, engine):
        self.engine = engine
        self.store = ExtensionStore(engine.storage.conn)
        self.points = CommunityPoints(self)
        self.pending: dict[tuple[int, int], InputDraft] = {}
        self.origins: dict[tuple[int, int], tuple[int | None, float]] = {}
        self.last_posts: dict[tuple[int, str], float] = {}
        self._worker = None

    def _known(self, chat):
        return self.engine.is_group_allowed(chat) and self.engine.storage.has_group(chat)

    def _pilot(self, chat):
        from .ops_v22 import pilot_enabled
        return self._known(chat) and pilot_enabled(self.engine, chat, "community")

    def enabled(self, chat, name):
        return self._pilot(chat) and self.store.settings(chat)[name]

    async def _allowed(self, bot, chat, actor, *, pin=False):
        # Global Bot owners manage the installation, not groups where they have no live Telegram rights.
        if not self._known(chat):
            return False
        member = await self._member(bot, chat, actor)
        if (member is None or not self._known(chat)
                or not await module_allowed(self.engine, bot, chat, actor, "community", member=member, require_restrict=True)):
            return False
        if member.status == ChatMemberStatus.OWNER:
            return True
        return (
            member.status == ChatMemberStatus.ADMINISTRATOR
            and bool(getattr(member, "can_restrict_members", False))
            and (not pin or bool(getattr(member, "can_pin_messages", False)))
        )

    @staticmethod
    async def _member(bot, chat, actor):
        try:
            member = await bot.get_chat_member(chat, actor)
        except TelegramError:
            return None
        return member if _is_active(member) else None

    def start(self, bot):
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(bot))

    async def stop(self):
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    async def _run(self, bot):
        while True:
            try:
                await self.tick(bot)
            except Exception:
                logger.exception("Community extension worker failed")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,0,"worker",resource=1)
            else:
                from .ops_alerts import recover as recover_incident
                recover_incident(self.engine,0,"worker",resource=1)
            await asyncio.sleep(10)

    def _rate(self, chat, key, window):
        now = time.monotonic()
        state = (chat, key)
        if self.last_posts.get(state, float("-inf")) + window > now:
            return False
        if len(self.last_posts) >= 2048:
            self.last_posts.pop(min(self.last_posts, key=self.last_posts.__getitem__))
        self.last_posts[state] = now
        return True

    def onboarding_pending(self, chat, user):
        values = self.store.settings(chat)
        return bool(values["ack"] and values["links"] and self.enabled(chat, "onboarding")
                    and not self.store.accepts(chat, user))

    async def check_onboarding(self, bot, msg):
        user = getattr(msg, "from_user", None)
        if user is None or getattr(user, "is_bot", False) or getattr(msg, "sender_chat", None):
            return False
        chat = msg.chat.id
        if not self.onboarding_pending(chat, user.id) or self.engine.get_group_settings(chat).dry_run:
            return False
        entities = tuple(getattr(msg, "entities", None) or ()) + tuple(getattr(msg, "caption_entities", None) or ())
        body = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
        if not (any(e.type in (MessageEntityType.URL, MessageEntityType.TEXT_LINK) for e in entities)
                or re.search(r"https?://|www\.|(?:^|\s)t\.me/", body, re.I)):
            return False
        member = await self._member(bot, chat, user.id)
        if member is None or member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return False
        # Re-check after yielding; an acknowledgement in parallel must take effect.
        if not self.onboarding_pending(chat, user.id) or not getattr(self.engine,"review_current",lambda: True)():
            return False
        try:
            await bot.delete_message(chat, msg.message_id)
        except TelegramError:
            return False
        if self._rate(chat, f"ack:{user.id}", 120):
            try:
                await bot.send_message(
                    chat, "请先确认已读群规，再重新发送链接。",
                    reply_markup=_markup([[_button("阅读群规", "ce:rules"), _button("确认已读", "ce:ack")]]),
                    message_thread_id=getattr(msg, "message_thread_id", None),
                )
            except TelegramError:
                pass
        return True

    def on_leave(self, chat, user):
        if self._known(chat):
            self.store.leave(chat, user)
            self.points.store.leave(chat, user, int(time.time()))

    async def on_join(self, bot, chat, user):
        cid = chat.id
        if getattr(user, "is_bot", False) or not self._pilot(cid):
            return
        values = self.store.settings(cid)
        if not (values["onboarding"] or values["welcome"]):
            return
        if not self.store.joined(cid, user.id, int(time.time()), needs_ack=values["onboarding"] and values["ack"]):
            return
        # Use one welcome line per burst; everyone can still reach the same menu via /community.
        if not self._rate(cid, "welcome", 3):
            return
        try:
            await self._send_welcome(bot, cid, chat.title or str(cid), user.full_name, values)
        except TelegramError:
            logger.info("Welcome delivery failed for group %s", cid)

    async def _send_welcome(self, bot, target, group_name, person, values, *, preview=False, thread=None):
        title = values["welcome_title"] if values["welcome"] or preview else ""
        body = values["welcome_body"] if values["welcome"] or preview else ""
        title = title or "👋 欢迎入群"
        body = body or "{name}，欢迎来到 {group}！"
        interpolate = lambda value: re.sub(
            r"\{(name|group)\}", lambda m: (person if m[1] == "name" else group_name)[:80], value,
        )
        caption = ("🔎 仅预览 · 不会发到群内其他位置\n\n" if preview else "") + interpolate(title) + "\n" + interpolate(body)
        if values["onboarding"] and values["ack"]:
            caption += "\n请先阅读并确认群规" + ("，确认前不能发送链接。" if values["links"] else "。")
        buttons = []
        if values["welcome_buttons"] or not values["welcome"]:
            shortcuts = []
            if values["welcome_rules"]:
                shortcuts.append(_button("阅读群规", "ce:rules"))
            if values["welcome_faq"] and values["resources"]:
                shortcuts.append(_button("常见问题", "ce:resources:0"))
            if shortcuts:
                buttons.append(shortcuts)
            if values["welcome_contact"] and values["transparency_contact"]:
                buttons.append([InlineKeyboardButton("联系管理员", url=values["transparency_contact"])])
        if values["onboarding"] and values["ack"]:
            row = []
            if not any(b.callback_data == "ce:rules" for group in buttons for b in group):
                row.append(_button("阅读群规", "ce:rules"))
            row.append(_button("确认已读", "ce:ack"))
            buttons.append(row)
        if preview:
            # Keep labels/positions identical without authorizing state-changing actions on a preview.
            buttons = [[_button(b.text, "ce:previewonly") for b in row] for row in buttons]
            buttons.append([_button("关闭预览，返回原设置", "ce:previewclose")])
        kwargs = dict(chat_id=target, message_thread_id=thread, reply_markup=_markup(buttons) if buttons else None)
        if values["welcome"] or preview:
            photo = values["welcome_photo"] or self._palette_cover(values["welcome_palette"])
            try:
                await bot.send_photo(photo=photo, caption=caption[:1000], **kwargs)
                return
            except BadRequest:
                if not values["welcome_photo"] or preview:
                    raise
        await bot.send_message(text=caption[:1000], link_preview_options=NO_PREVIEW, **kwargs)

    @staticmethod
    def _palette_cover(palette):
        background, accent, _ = PALETTES[palette]
        image = Image.new("RGB", (720, 350), color=background)
        draw = ImageDraw.Draw(image)
        draw.ellipse((438, -130, 865, 290), fill=accent)
        draw.rounded_rectangle((52, 102, 385, 248), radius=23, fill="#f8f8fa")
        draw.rounded_rectangle((82, 144, 349, 160), radius=8, fill=accent)
        draw.rounded_rectangle((82, 184, 272, 200), radius=8, fill=background)
        buffer = BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        return InputFile(buffer.getvalue(), filename="welcome-cover.png")

    async def maybe_keyword(self, bot, msg):
        chat = msg.chat.id
        if not self.enabled(chat, "resources") or self.engine.get_group_settings(chat).dry_run:
            return False
        user = getattr(msg, "from_user", None)
        raw = getattr(msg, "text", None) or ""
        if not raw or raw.startswith("/") or not user or getattr(user, "is_bot", False) or getattr(msg, "sender_chat", None):
            return False
        normalized = _normalized(raw)
        now = int(time.time())
        for row in self.store.resources(chat):
            keyword = row["keyword"]
            if not keyword:
                continue
            # Avoid matching ASCII words inside longer words, but allow natural Chinese sentences.
            found = bool(re.search(r"(?<!\w)" + re.escape(keyword) + r"(?!\w)", normalized)) if keyword.isascii() else keyword in normalized
            if found and self.store.claim_keyword(chat, row["id"], now):
                try:
                    await bot.send_message(
                        chat, f"📚 {row['label']}\n{row['content']}",
                        message_thread_id=getattr(msg, "message_thread_id", None),
                        link_preview_options=NO_PREVIEW,
                    )
                except TelegramError:
                    return False
                return True
        return False

    def member_menu(self, chat):
        values = self.store.settings(chat)
        live = self._pilot(chat)
        rows = []
        for feature, title, action in (
            ("resources", FEATURES["resources"], "ce:resources:0"),
            ("events", FEATURES["events"], "ce:events:0"),
            ("badges", FEATURES["badges"], "ce:mine"),
            ("transparency", FEATURES["transparency"], "ce:rules"),
        ):
            if live and values[feature]:
                rows.append([_button(title, action)])
        if live and values["events"] and self.store.attendance_events(chat, int(time.time())):
            rows.append([_button("🎟 活动签到／领取核销码", "ce:attendance:0")])
        if self.points.enabled(chat):
            rows.append([_button(POINTS_TITLE, "ce:pm:home")])
        if live and values["onboarding"]:
            if not values["transparency"]:
                rows.append([_button("📋 阅读群规", "ce:rules")])
            if values["ack"]:
                rows.append([_button("确认已读", "ce:ack")])
        return (
            "👥 群运营服务\n选择一个项目。徽章、报名和个人积分状态仅向本人显示。"
            if rows else "本群暂未开放群运营服务。",
            _markup(rows) if rows else None,
        )

    def _transparency(self, cid, values):
        gs = self.engine.get_group_settings(cid)
        ai = bool(getattr(self.engine.llm, "is_configured", False))
        if gs.enabled and ai:
            mode = "按本群审核范围对聊天消息进行判断；新人消息、带链接或可疑推广的消息可能进入 AI 审核。"
            if getattr(gs, "vision_enabled", False):
                mode += "遇到需要识图判断的消息时，也可能处理图片。"
            if not getattr(gs, "check_edited", True):
                mode += "本群没有开启对编辑后消息的常规复查。"
            ai_line = "Bot 会" + mode + "需要 AI 协助时，会将相关内容发送给管理员配置的 AI 服务。"
        else:
            ai_line = "当前未使用 AI 进行本群常规审核；本地规则仍可能生效。"
        return (
            "🛡 本群审核规则说明\n"
            f"{values['onboarding_rules'] or '请勿发送广告、刷屏或传播可疑附件。'}\n"
            f"{ai_line}\n"
            "被封禁后可私聊 Bot 用 /appeal 查看能否申请复核，是否解封由群管理员决定。\n"
            + ("如需协助，可点下方「联系管理员」。" if values["transparency_contact"] else "如需协助，请联系本群管理员。")
        )

    async def command(self, update, context):
        msg, user = update.message, update.effective_user
        if not msg or not user or not self._known(msg.chat.id):
            return
        self.engine.mark_command_handled(msg.chat.id, msg.message_id)
        if self._rate(msg.chat.id, "menu", 7):
            text, markup = self.member_menu(msg.chat.id)
            await msg.reply_text(text, reply_markup=markup)

    def _admin_render(self, chat, page="home", offset=0):
        if page == "points":
            return self.points.admin_view(chat)
        values = self.store.settings(chat)
        live = self._pilot(chat)
        rows = []
        prefix = f"ce:f:{chat}"
        if page == "home":
            text = "👥 群运营管理\n" + ("选择要管理的模块。" if live else "运营模块当前未开放试点；可预先配置，群内不会执行。")
            for feature, label in FEATURES.items():
                rows.append([_button(f"{label} · {'开' if values[feature] else '关'}", f"{prefix}:{feature}:0")])
            points = self.points.store.settings(chat)
            rows.append([_button(f"{POINTS_TITLE} · {'开' if points['enabled'] else '关'}", f"ce:pa:{chat}:home")])
            rows.append([_button("⬅️ 返回群设置", f"ce:back:{chat}")])
            return text, _markup(rows)
        text = f"{FEATURES[page]} · {'已开启' if values[page] else '已关闭'}"
        if not live:
            text += "\n运营模块当前未开放试点，仅保存配置。"
        rows.append([_button("关闭此功能" if values[page] else "开启此功能", f"ce:t:{chat}:{page}")])
        if page == "resources":
            rows.append([_button("新增资料／关键词", f"ce:in:{chat}:resource:0")])
            options = [(r["id"], f"{r['category']} · {r['label']}") for r in self.store.resources(chat)]
        elif page == "events":
            text += "\n报名人数不含待确认的候补。候补名额限时预留，确认后计入报名。"
            rows.append([_button("安排活动", f"ce:in:{chat}:event:0")])
            rows.append([_button("活动核销管理／历史", f"ce:attl:{chat}:events:0")])
            options = [(r["id"], f"{r['title']} · {_when(r['starts_at'], r['timezone'])}") for r in self.store.events(chat, int(time.time()))]
        elif page == "announcements":
            text += "\n在目标话题内打开面板可安排话题公告；在私聊配置则发送到群的默认话题。超过计划后两分钟不补发。"
            rows.append([_button("安排公告", f"ce:in:{chat}:announcement:0")])
            options = [(r["id"], f"{ANNOUNCEMENT_STATES[r['state']]} · {r['content'].splitlines()[0][:40]}") for r in self.store.announcements(chat)]
        elif page == "badges":
            text += "\n徽章由管理员颁发，不根据发言数计算。"
            rows.append([_button("给成员颁发徽章", f"ce:in:{chat}:badge:0")])
            options = [(r["id"], f"{r['label']} · 给 {r['user_id']}") for r in self.store.badges(chat)]
        elif page == "onboarding":
            text += "\n只管新入群成员；确认前可保留普通聊天。不会解除验证码、禁言或其他管理限制。"
            rows.append([_button(f"确认群规：{'开启' if values['ack'] else '关闭'}", f"ce:t:{chat}:ack")])
            rows.append([_button(f"确认前拦链接：{'开启' if values['links'] else '关闭'}", f"ce:t:{chat}:links")])
            rows.append([_button("编辑新人群规", f"ce:in:{chat}:rules:0")])
            options = []
        elif page == "transparency":
            text += "\n\n" + self._transparency(chat, values)
            if values["transparency_contact"]:
                text += "\n联系链接：" + values["transparency_contact"]
            rows.append([_button("修改联系链接", f"ce:in:{chat}:contact:0")])
            options = []
        else:
            _, _, palette = PALETTES[values["welcome_palette"]]
            text += f"\n当前主题：{palette} · {'自定义封面' if values['welcome_photo'] else '主题纯色封面'}"
            rows.extend([
                [_button("设置标题", f"ce:in:{chat}:title:0"), _button("设置正文", f"ce:in:{chat}:body:0")],
                [_button("设置图片", f"ce:in:{chat}:photo:0"), _button("切换配色", f"ce:pal:{chat}")],
                [_button(f"入口按钮：{'显示' if values['welcome_buttons'] else '隐藏'}", f"ce:t:{chat}:welcome_buttons"),
                 _button("查看实际预览", f"ce:preview:{chat}")],
                [_button(f"群规：{'显示' if values['welcome_rules'] else '隐藏'}", f"ce:t:{chat}:welcome_rules"),
                 _button(f"常见问题：{'显示' if values['welcome_faq'] else '隐藏'}", f"ce:t:{chat}:welcome_faq")],
                [_button(f"联系管理：{'显示' if values['welcome_contact'] else '隐藏'}", f"ce:t:{chat}:welcome_contact")],
            ])
            options = []
        for id_, label in options[offset:offset+6]:
            rows.append([_button(label[:70], f"ce:item:{chat}:{page}:{id_}")])
        navigation = []
        if offset:
            navigation.append(_button("上一页", f"{prefix}:{page}:{offset-6}"))
        if offset+6 < len(options):
            navigation.append(_button("下一页", f"{prefix}:{page}:{offset+6}"))
        if navigation:
            rows.append(navigation)
        rows.append([_button("返回群运营管理", f"ce:admin:{chat}")])
        return text, _markup(rows)

    def _admin_item(self, chat, page, id_):
        if page == "resources":
            row = next((r for r in self.store.resources(chat) if r["id"] == id_), None)
            if row is None:
                return None
            text = f"{row['category']} · {row['label']}\n\n{row['content']}"
            if row["keyword"]:
                text += f"\n关键词：{row['keyword']} · 冷却 {row['cooldown']} 秒"
            rows = [[_button("编辑", f"ce:in:{chat}:resource:{id_}"), _button("删除", f"ce:ask:{chat}:{page}:{id_}")]]
        elif page == "events":
            row = self.store.event(chat, id_)
            if row is None:
                return None
            counts = self.store.counts(id_)
            text = (
                f"🗓 {row['title']}\n{_when(row['starts_at'], row['timezone'])}\n{row['details']}\n"
                f"报名 {counts.get('going', 0)}/{row['capacity']} · 候补 {counts.get('waiting', 0)} · 待确认 {counts.get('offered', 0)}"
            )
            now = int(time.time())
            rows = [] if row["cancelled"] or row["starts_at"] <= now else [[_button("取消活动", f"ce:ask:{chat}:{page}:{id_}")]]
            cfg = self.store.attendance(chat, id_)
            if cfg:
                stats = self.store.attendance_counts(id_)
                window = self.store.attendance_open(chat, id_, now) and self.enabled(chat, "events")
                text += (
                    f"\n\n🎟 到场核销：{'进行中' if window else '未开放／已关闭'}"
                    f"\n窗口：{_when(cfg['opens_at'], cfg['timezone'])} — {_when(cfg['closes_at'], cfg['timezone'])}"
                    f"\n已核销 {stats.get('checked', 0)} 人"
                    + (f" · 待核销码 {stats.get('issued', 0)} 个" if window else "")
                    + "\n核销记录独立于报名，关闭或取消后仍保留已核销的记录。未核销码不代表已到场。"
                )
                if window:
                    rows.append([_button("核对并核销", f"ce:in:{chat}:attendance_redeem:{id_}"),
                                 _button("撤销未使用码", f"ce:in:{chat}:attendance_revoke:{id_}")])
                if cfg["enabled"]:
                    rows.append([_button("关闭活动核销", f"ce:attask:{chat}:events:{id_}")])
                rows.append([_button("查看核销记录（私聊）", f"ce:attlog:{chat}:events:{id_}:0")])
            else:
                text += "\n\n🎟 活动到场核销：未设置（默认关闭）。"
            if not row["cancelled"] and row["starts_at"] > now and (not cfg or cfg["opens_at"] > now):
                rows.append([_button("设置／开启到场核销", f"ce:in:{chat}:attendance_setup:{id_}")])
            if cfg:
                rows.append([_button("返回核销管理／历史", f"ce:attl:{chat}:events:0")])
        elif page == "announcements":
            row = next((r for r in self.store.announcements(chat) if r["id"] == id_), None)
            if row is None:
                return None
            unpin = _when(row["unpin_at"], row["timezone"]) if row["unpin_at"] else "无"
            pin_note = {1: "已置顶", -1: "置顶失败", -2: "取消置顶失败，请手动处理", 2: "已取消置顶"}.get(row["pinned"], "")
            text = (
                f"📣 {ANNOUNCEMENT_STATES[row['state']]}\n{_when(row['send_at'], row['timezone'])}\n"
                f"取消置顶：{unpin} {pin_note}\n\n{row['content']}"
            )
            rows = [[_button("取消公告", f"ce:ask:{chat}:{page}:{id_}")]] if row["state"] == "queued" else []
        elif page == "badges":
            row = next((r for r in self.store.badges(chat) if r["id"] == id_), None)
            if row is None:
                return None
            text = f"🏅 {row['label']}\n成员：{row['user_id']}\n理由：{row['reason'] or '无'}"
            rows = [[_button("撤销徽章", f"ce:ask:{chat}:{page}:{id_}")]]
        else:
            return None
        rows.append([_button("返回", f"ce:f:{chat}:{page}:0")])
        return text, _markup(rows)

    @staticmethod
    async def _edit(query, text, markup):
        if getattr(query.message, "photo", None):
            await query.message.reply_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
            return
        try:
            await query.edit_message_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

    async def _prompt(self, query, bot, target, actor, field, row):
        self._prune()
        identity = (query.message.chat.id, actor)
        if len(self.pending) >= 128 and identity not in self.pending:
            await query.answer("当前待填写操作过多，请稍后再试。", show_alert=True)
            return
        sent = await query.message.reply_text(
            FORMS[field], reply_markup=ForceReply(selective=True),
            link_preview_options=NO_PREVIEW,
        )
        source = self.origins.get((target, actor), (None, 0))
        thread = source[0] if source[1] > time.monotonic() else None
        feature = {
            "resource": "resources", "event": "events", "announcement": "announcements",
            "badge": "badges", "contact": "transparency", "rules": "onboarding",
            "attendance_setup": "events", "attendance_redeem": "events", "attendance_revoke": "events",
        }.get(field, "points" if field.startswith("points_") else "welcome")
        self.pending[identity] = InputDraft(
            secrets.token_hex(6), feature, field, target, actor, query.message.chat.id,
            thread, sent.message_id, time.monotonic() + 900, row,
        )
        await query.answer("请回复 Bot 发出的输入提示。")

    def cancel_input(self, origin, actor, target):
        key=(origin,actor)
        draft=self.pending.get(key)
        if draft and draft.chat==target:
            self.pending.pop(key,None)

    def _prune(self):
        now = time.monotonic()
        for key, draft in list(self.pending.items()):
            if draft.expires <= now:
                self.pending.pop(key, None)
        for key, state in list(self.origins.items()):
            if state[1] <= now:
                self.origins.pop(key, None)

    async def receive(self, update, context) -> bool:
        self._prune()
        msg, user = update.message, update.effective_user
        if not msg or not user or msg.chat.type != ChatType.PRIVATE or not getattr(msg, "reply_to_message", None):
            return False
        identity = (msg.chat.id, user.id)
        draft = self.pending.get(identity)
        if draft is None or draft.origin != msg.chat.id or msg.reply_to_message.message_id != draft.prompt:
            # A stale reply to an exact attendance prompt must not become a
            # different owner's pending setting or forwarded-sample diagnostic.
            quoted = msg.reply_to_message
            bot_id = getattr(context.bot, "id", None)
            if (bot_id is not None and getattr(getattr(quoted, "from_user", None), "id", None) == bot_id
                    and getattr(quoted, "text", None) in (
                        FORMS["attendance_setup"], FORMS["attendance_redeem"], FORMS["attendance_revoke"])):
                await msg.reply_text("活动核销输入已过期或被替换，请从活动详情重新打开。")
                return True
            return False
        if not await self._allowed(context.bot, draft.chat, user.id):
            self.pending.pop(identity, None)
            await msg.reply_text("权限已改变，请重新打开群配置。")
            return True
        # Compare-and-pop after live authorization. Concurrent replies must not publish twice.
        if self.pending.get(identity) != draft:
            return True
        self.pending.pop(identity, None)
        raw = getattr(msg, "text", None) or ""
        try:
            notice = await self._save_input(context.bot, draft, raw, msg)
        except ValueError as exc:
            if identity not in self.pending:
                self.pending[identity] = draft
            await msg.reply_text(f"未能保存：{exc}\n请继续回复原输入提示重试。")
            return True
        detail = self._admin_item(draft.chat, "events", draft.row) if draft.field.startswith("attendance_") else None
        text, markup = detail or self._admin_render(draft.chat, draft.feature)
        await msg.reply_text(f"{notice}\n\n{text}", reply_markup=markup, link_preview_options=NO_PREVIEW)
        return True

    async def _save_input(self, bot, draft, raw, msg):
        chat, author = draft.chat, draft.actor
        now = int(time.time())
        lines = raw.strip().splitlines()
        field = draft.field
        if field.startswith("points_"):
            return await self.points.save_input(draft, raw)
        if field == "resource":
            if len(lines) not in (2, 3):
                raise ValueError("资料应填写两至三行。")
            cat, name = _columns(lines[0], 2)
            content = _text(lines[1].replace("\\n", "\n"), 850)
            keyword, delay = ("", 60) if len(lines) == 2 else _columns(lines[2], 2)
            parsed = _normalized(_text(keyword, 45, empty=True))
            interval = _number(str(delay), 15, 3600)
            if draft.row:
                if not self.store.save_resource(chat, draft.row, _text(cat, 24), _text(name, 60), content, parsed, interval):
                    raise ValueError("这条资料已删除。")
            else:
                self.store.add_resource(chat, _text(cat, 24), _text(name, 60), content, parsed, interval)
            return "已保存资料。"
        if field == "event":
            if not 3 <= len(lines) <= 4:
                raise ValueError("活动应填写三至四行。")
            starts, zone = _timestamp(lines[1], now)
            count, wait, remind = _columns(lines[2], 3)
            self.store.add_event(
                chat, _text(lines[0], 65), _text(lines[3] if len(lines) == 4 else "", 500, empty=True),
                starts, zone, _number(count, 1, 100), _number(wait, 5, 1440)*60,
                _number(remind, 0, 10080)*60, author, now,
            )
            return "活动已保存，可在群内 /community 的活动日历报名。"
        if field == "attendance_setup":
            before, after = _columns(raw.strip(), 2)
            self.store.setup_attendance(chat, draft.row, _number(before, 0, 120), _number(after, 1, 1440), now)
            return "✅ 已保存此活动核销窗口。仅在本群活动功能及运营试点开启且窗口有效时使用。"
        if field == "attendance_revoke":
            uid = _number(raw.strip(), 1, 2**52-1)
            if not self.store.revoke_attendance(chat, draft.row, uid):
                raise ValueError("没有该成员可撤销的未使用码；已核销记录不会修改。")
            return "✅ 当前未使用核销码已撤销。该成员仍可在窗口内重新领取。"
        if field == "attendance_redeem":
            uid_raw, code = _columns(raw.strip(), 2)
            uid = _number(uid_raw, 1, 2**52-1)
            if not re.fullmatch(r"[A-Fa-f0-9]{24}", code):
                raise ValueError("核销码应为 24 位十六进制字符。")
            if not self.enabled(chat, "events") or not self.store.attendance_open(chat, draft.row, now):
                raise ValueError("本群活动核销当前未开放、已暂停或已超过窗口。")
            member = await self._member(bot, chat, uid)
            if member is None or getattr(getattr(member, "user", None), "is_bot", False):
                raise ValueError("该成员身份或当前群成员资格无法验证，请核对并重试。")
            # Admin authority and group/pilot can change while awaiting the live lookup.
            if not await self._allowed(bot, chat, author) or not self.enabled(chat, "events"):
                raise ValueError("你的管理员权限或群运营设置已改变。")
            result = self.store.redeem_attendance(chat, draft.row, uid, code, author, int(time.time()))
            if result == "ok":
                return f"✅ 成员 {uid} 到场核销成功；已永久记录本次签到，不会重复计入。"
            if result == "checked":
                return "该成员已核销；未重复计入。"
            if result == "closed":
                raise ValueError("核销窗口已关闭。")
            if result == "busy":
                raise ValueError("数据库操作忙，请稍后重试。")
            raise ValueError("核销码无效、已撤销，或与该成员的有效报名不匹配。请让成员从私聊查看或重新领取。")
        if field == "announcement":
            if len(lines) < 3:
                raise ValueError("请填写发送时间、置顶时长和公告正文。")
            send, zone = _timestamp(lines[0], now)
            pin = _number(lines[1], 0, 10080)
            if pin and not await self._allowed(bot, chat, author, pin=True):
                raise ValueError("安排置顶公告需要本群的置顶权限。")
            deadline = send + 120
            unpin = send + pin * 60 if pin else 0
            if unpin:
                deadline = min(deadline, unpin)
            self.store.add_announcement(
                chat, draft.thread, _text("\n".join(lines[2:]), 1800),
                send, deadline, unpin, zone, author,
            )
            return "公告已安排。" if self.enabled(chat, "announcements") else "已保存；请在发布前开启本群定时公告及运营试点。"
        if field == "badge":
            if not 2 <= len(lines) <= 3:
                raise ValueError("徽章应填写两至三行。")
            user = _number(lines[0], 1, 2**52-1)
            member = await self._member(bot, chat, user)
            if member is None or getattr(getattr(member, "user", None), "is_bot", False):
                raise ValueError("目标需是本群的真实成员。")
            # Permission can change while awaiting member lookup.
            if not await self._allowed(bot, chat, author):
                raise ValueError("你的管理权限已改变。")
            added = self.store.award(
                chat, user, _text(lines[1], 32), _text(lines[2] if len(lines) == 3 else "", 140, empty=True),
                author, now,
            )
            return "徽章已颁发。" if added else "该成员已经获颁同名徽章。"
        if field == "photo":
            photos = getattr(msg, "photo", None) or ()
            if photos:
                value = photos[-1].file_id
            elif raw.strip() == "-":
                value = ""
            else:
                raise ValueError("请回复照片，或输入 - 清除。")
            self.store.set(chat, "welcome_photo", value)
            return "已保存欢迎卡封面。"
        if field == "contact":
            value = "" if raw.strip() == "-" else raw.strip()
            if value and not re.fullmatch(r"https://t\.me/[A-Za-z0-9_]{5,32}", value):
                raise ValueError("联系入口需为 https://t.me/用户名。")
            self.store.set(chat, "transparency_contact", value)
            return "联系入口已保存。"
        if field == "rules":
            self.store.set(chat, "onboarding_rules", "" if raw.strip() == "-" else _text(raw, 1000))
            return "新版群规已保存。"
        if field in ("title", "body"):
            value = "" if raw.strip() == "-" else _text(raw, 70 if field == "title" else 550)
            self.store.set(chat, "welcome_" + field, value)
            return "欢迎卡已保存，可点「查看实际预览」。"
        raise ValueError("未知字段。")

    def _attendance_list(self, chat, *, admin, offset=0):
        records = self.store.attendance_events(chat, int(time.time()), admin=admin, offset=offset)
        rows = []
        for row in records[:6]:
            label = f"{row['title']} · {_when(row['starts_at'], row['timezone'])}"
            callback = f"ce:item:{chat}:events:{row['id']}" if admin else f"ce:acard:{row['id']}"
            rows.append([_button(label[:70], callback)])
        prefix = f"ce:attl:{chat}:events" if admin else "ce:attendance"
        pages = []
        if offset:
            pages.append(_button("上一页", f"{prefix}:{max(0, offset-6)}"))
        if len(records) > 6:
            pages.append(_button("下一页", f"{prefix}:{offset+6}"))
        if pages:
            rows.append(pages)
        rows.append([_button("返回", f"ce:f:{chat}:events:0" if admin else "ce:home")])
        title = "🎟 活动核销管理／历史" if admin else "🎟 活动签到"
        return title + ("\n选择活动查看核销窗口及记录。" if records else "\n暂无可用活动。"), _markup(rows)

    def _attendance_log(self, chat, item, offset):
        cfg = self.store.attendance(chat, item)
        if cfg is None:
            return None
        records = self.store.attendance_history(chat, item, offset)
        lines = [
            f"🎟 {cfg['title']} · 已核销记录（私聊）",
            f"累计核销 {self.store.attendance_counts(item).get('checked', 0)} 人。"
        ]
        lines.extend(
            f"成员 {row['user_id']} · {_when(row['checked_at'], cfg['timezone'])} · 管理员 {row['checked_by']}"
            for row in records[:6]
        )
        if not records:
            lines.append("暂无记录。")
        rows = []
        pages = []
        if offset:
            pages.append(_button("上一页", f"ce:attlog:{chat}:events:{item}:{max(0, offset-6)}"))
        if len(records) > 6:
            pages.append(_button("下一页", f"ce:attlog:{chat}:events:{item}:{offset+6}"))
        if pages:
            rows.append(pages)
        rows.append([_button("返回活动", f"ce:item:{chat}:events:{item}")])
        return "\n".join(lines), _markup(rows)

    def _attendance_card(self, chat, item):
        cfg = self.store.attendance(chat, item)
        if cfg is None or cfg["cancelled"] or not cfg["enabled"]:
            return None
        now = int(time.time())
        text = (
            f"🎟 {cfg['title']} · 到场签到\n"
            f"{_when(cfg['opens_at'], cfg['timezone'])} — {_when(cfg['closes_at'], cfg['timezone'])}\n\n"
            "只有已确认报名并仍在群内的真实成员，才能在窗口内私聊领取一次性核销码。"
            "请现场向管理员展示本人账号 ID 和核销码，不要发到群里；只有管理核销成功才算到场。"
        )
        rows = []
        if self.store.attendance_open(chat, item, now):
            rows.append([_button("向本人私聊领取／重领核销码", f"ce:claimcode:{item}")])
        rows.append([_button("查看我的核销状态", f"ce:astatus:{item}")])
        rows.append([_button("返回签到活动列表", "ce:attendance:0")])
        return text, _markup(rows)

    async def _claim_attendance(self, query, bot, chat, actor, item):
        if not self._rate(chat, f"event-code:{actor}", 5):
            await query.answer("请稍等后重试。", show_alert=True)
            return
        member = await self._member(bot, chat, actor)
        now = int(time.time())
        if (member is None or getattr(getattr(member, "user", None), "is_bot", False)
                or not self.enabled(chat, "events")):
            await query.answer("成员资格无法核实，或活动功能已暂停。", show_alert=True)
            return
        cfg = self.store.attendance_open(chat, item, now)
        status, code = self.store.issue_attendance(chat, item, actor, now)
        if not cfg or status != "issued":
            labels = {
                "closed": "当前不在核销窗口，或活动已取消／暂停。",
                "checked": "你已核销；无需再次领取。",
                "ineligible": "仅已确认报名的成员可以领取，候补不计入。",
                "cooldown": "已领取过核销码；请查阅私聊，30 秒后可重新领取。",
                "busy": "系统繁忙，请稍后再试。",
            }
            await query.answer(labels.get(status, labels["closed"]), show_alert=True)
            return
        entry = self.store.attendance_entry(item, actor)
        # Migration may freeze the group while the DM is in flight. Track
        # this operation so migration confirmation cannot race delivery.
        with migration_io(self.engine, chat):
            try:
                await bot.send_message(
                    actor, f"🎟 活动：{cfg['title']}\n成员 ID：{actor}\n一次性核销码：{code}\n"
                    f"截止：{_when(cfg['closes_at'], cfg['timezone'])}\n"
                    "现场向管理员展示，并确认是你本人。请勿公开、转发或代签；重新领取会使旧码失效。"
                    "只有管理员实际核销才算到场。",
                    protect_content=True, link_preview_options=NO_PREVIEW,
                )
            except TelegramError:
                # Even an ambiguous transport failure cannot leave a usable
                # code in a possibly delivered, unacknowledged DM.
                self.store.revoke_attendance(chat, item, actor, expected_digest=entry["code_digest"])
                await query.answer("私聊发送未确认，生成的码已失效。请先私聊 Bot 发送 /start，再重新领取。", show_alert=True)
                return
        await query.answer("已发到你的 Bot 私聊；群里不会显示核销码。", show_alert=True)

    async def _admin_callback(self, query, bot, parts):
        action, parsed = parts[1], parts[2:]
        actor = query.from_user.id
        if not parsed or not re.fullmatch(r"-\d{1,16}", parsed[0]):
            await query.answer("此面板已失效。")
            return
        target = int(parsed[0])
        private = query.message.chat.type == ChatType.PRIVATE
        if ((private and query.message.chat.id != actor)
                or (not private and query.message.chat.id != target)
                or not await self._allowed(bot, target, actor)):
            await query.answer("需要本群管理员权限。", show_alert=True)
            return
        if not private:
            if action != "admin":
                await query.answer("请从私聊运营面板操作。", show_alert=True)
                return
            self._prune()
            if len(self.origins) >= 256:
                self.origins.pop(min(self.origins, key=lambda key: self.origins[key][1]))
            self.origins[(target, actor)] = (getattr(query.message, "message_thread_id", None), time.monotonic()+900)
            text, markup = self._admin_render(target)
            try:
                await bot.send_message(actor, text, reply_markup=markup, link_preview_options=NO_PREVIEW)
            except TelegramError:
                await query.answer("请先私聊机器人发送 /start，再回来打开管理面板。", show_alert=True)
                return
            await query.answer("管理面板已发到你的 Bot 私聊。", show_alert=True)
            return
        if action in {"back", "admin", "f", "item", "attl", "attlog"}:
            self.cancel_input(query.message.chat.id, actor, target)
        if action == "back":
            from .panel import build_panel_view
            await query.answer("已返回群设置")
            await self._edit(query,*build_panel_view(self.engine,self.engine.get_group_settings(target),private=True))
            return
        if action == "admin":
            await query.answer()
            await self._edit(query, *self._admin_render(target))
            return
        if action == "preview":
            gs = self.engine.get_group_settings(target)
            await query.answer()
            await self._send_welcome(
                bot, actor, gs.chat_title or str(target), query.from_user.full_name,
                self.store.settings(target), preview=True,
            )
            return
        if action == "pal":
            choices = tuple(PALETTES)
            old = self.store.settings(target)["welcome_palette"]
            self.store.set(target, "welcome_palette", choices[(choices.index(old)+1) % len(choices)])
            await query.answer("主题已切换。")
            await self._edit(query, *self._admin_render(target, "welcome"))
            return
        if len(parsed) < 2:
            await query.answer("此面板已失效。")
            return
        field = parsed[1]
        try:
            row = 0 if len(parsed) < 3 else _number(parsed[2], 0, 2**53-1)
        except ValueError:
            await query.answer("此面板已失效。")
            return
        if action == "in" and field in FORMS:
            if field.startswith("attendance_") and not self.store.event(target, row):
                await query.answer("活动不存在。", show_alert=True)
                return
            await self._prompt(query, bot, target, actor, field, row)
            return
        if action == "t":
            destination = {"ack": "onboarding", "links": "onboarding"}.get(field, "welcome" if field.startswith("welcome_") else field)
            if destination not in FEATURES or field not in FEATURES.keys() | {"ack", "links", "welcome_buttons",
                    "welcome_rules", "welcome_faq", "welcome_contact"}:
                await query.answer("此面板已失效。")
                return
            before = self.store.settings(target)
            if field == "links" and not before["links"] and not before["ack"]:
                await query.answer("请先开启「确认群规」。", show_alert=True)
                return
            self.store.set(target, field, not before[field])
            await query.answer("已保存。")
            await self._edit(query, *self._admin_render(target, destination))
            return
        if field not in FEATURES:
            await query.answer("此面板已失效。")
            return
        if action == "attl" and field == "events":
            await query.answer()
            await self._edit(query, *self._attendance_list(target, admin=True, offset=min(row, 100000)))
        elif action == "attlog" and field == "events":
            try:
                offset = _number(parsed[3], 0, 100000)
            except (ValueError, IndexError):
                await query.answer("记录入口已失效。", show_alert=True)
                return
            view = self._attendance_log(target, row, offset)
            if view is None:
                await query.answer("活动不存在或未设置核销。", show_alert=True)
                return
            await query.answer()
            await self._edit(query, *view)
        elif action == "attask" and field == "events":
            if not self.store.attendance(target, row):
                await query.answer("活动不存在或未设置核销。", show_alert=True)
                return
            await query.answer()
            await self._edit(
                query, "确认关闭此活动核销？全部未使用码将失效；已核销记录保留。窗口开始后无法重新开启。",
                _markup([[_button("确认关闭", f"ce:attoff:{target}:events:{row}"),
                          _button("返回", f"ce:item:{target}:events:{row}")]]),
            )
        elif action == "attoff" and field == "events":
            done = self.store.disable_attendance(target, row)
            await query.answer("已关闭核销，未使用码已失效。" if done else "活动核销已改变或不存在。", show_alert=True)
            view = self._admin_item(target, "events", row) or self._admin_render(target, "events")
            await self._edit(query, *view)
        elif action == "f":
            await query.answer()
            await self._edit(query, *self._admin_render(target, field, min(96, row)))
        elif action == "item":
            view = self._admin_item(target, field, row)
            if view is None:
                await query.answer("条目不存在。", show_alert=True)
                return
            await query.answer()
            await self._edit(query, *view)
        elif action == "ask" and field in ("resources", "badges", "events", "announcements"):
            await query.answer()
            await self._edit(
                query, "确认删除、撤销或取消这一条？",
                _markup([[_button("确认", f"ce:rm:{target}:{field}:{row}"),
                          _button("返回", f"ce:item:{target}:{field}:{row}")]]),
            )
        elif action == "rm" and field in ("resources", "badges", "events", "announcements"):
            if field == "events":
                done = self.store.cancel_event(target, row, int(time.time()))
            elif field == "announcements":
                done = self.store.cancel_announcement(target, row)
            else:
                done = self.store.remove(target, field, row)
            await query.answer("已取消／删除。" if done else "条目已变化。", show_alert=not done)
            await self._edit(query, *self._admin_render(target, field))
        else:
            await query.answer("此面板已失效。")

    def _member_list(self, chat, feature, offset):
        if feature == "resources":
            by_category = {}
            for r in self.store.resources(chat):
                by_category.setdefault(r["category"], r["id"])
            items = [(item, label) for label, item in by_category.items()]
            dest, empty = "category", "暂时还没有资料分类。"
        else:
            items = [
                (r["id"], f"{r['title']} · {_when(r['starts_at'], r['timezone'])}")
                for r in self.store.events(chat, int(time.time()))
            ]
            dest, empty = "event", "暂时没有即将开始的活动。"
        text = f"{FEATURES[feature]}\n" + ("选择下方一项查看详情。" if items else empty)
        rows = [[_button(label[:70], f"ce:{dest}:{item}")] for item, label in items[offset:offset+6]]
        pagination = []
        if offset:
            pagination.append(_button("上一页", f"ce:{feature}:{offset-6}"))
        if offset+6 < len(items):
            pagination.append(_button("下一页", f"ce:{feature}:{offset+6}"))
        if pagination:
            rows.append(pagination)
        rows.append([_button("返回功能菜单", "ce:home")])
        return text, _markup(rows)

    def _category_view(self, chat, anchor, offset):
        records = self.store.resources(chat)
        source = next((r for r in records if r["id"] == anchor), None)
        if source is None:
            return None
        matches = [r for r in records if r["category"] == source["category"]]
        rows = [[_button(r["label"], f"ce:resource:{r['id']}")] for r in matches[offset:offset+6]]
        pages = []
        if offset:
            pages.append(_button("上一页", f"ce:category:{anchor}:{offset-6}"))
        if offset+6 < len(matches):
            pages.append(_button("下一页", f"ce:category:{anchor}:{offset+6}"))
        if pages:
            rows.append(pages)
        rows.append([_button("返回资料分类", "ce:resources:0")])
        return f"📚 {source['category']}\n请选择资料。", _markup(rows)

    def _event_card(self, row):
        counts = self.store.counts(row["id"])
        text = (
            f"🗓 {row['title']}\n{_when(row['starts_at'], row['timezone'])}\n"
            f"{row['details']}\n\n"
            f"报名 {counts.get('going',0)}/{row['capacity']} · 候补 {counts.get('waiting',0)} "
            f"· 待确认 {counts.get('offered', 0)}\n"
            "请先私聊 Bot 发送 /start，以接收报名提醒和候补邀请。候补有空位后需手动确认。"
        )
        buttons = [[_button("报名／加入候补", f"ce:join:{row['id']}"), _button("取消报名", f"ce:cancel:{row['id']}")],
                   [_button("查看我的状态", f"ce:status:{row['id']}"), _button("确认候补名额", f"ce:accept:{row['id']}")],
                   [_button("返回活动列表", "ce:events:0")]]
        cfg = self.store.attendance(row["chat_id"], row["id"])
        if cfg and cfg["enabled"] and not cfg["cancelled"]:
            buttons.insert(-1, [_button("🎟 到场签到窗口", f"ce:acard:{row['id']}")])
        return text, _markup(buttons)

    async def callback(self, query, bot):
        if not query or not query.message or not query.from_user:
            return
        parts = query.data.split(":")
        action = parts[1]
        msg, actor = query.message, query.from_user.id
        if action == "pa":
            await self.points.admin_callback(query, bot, parts)
            return
        if action == "pm":
            await self.points.member_callback(query, bot, parts)
            return
        if action == "previewonly":
            await query.answer("这是私聊预览；不会执行任何群操作。", show_alert=True)
            return
        if action == "previewclose":
            if msg.chat.type != ChatType.PRIVATE or msg.chat.id != actor:
                await query.answer("仅本人可关闭私聊预览。",show_alert=True)
                return
            try: deleted=await msg.delete()
            except TelegramError: deleted=False
            await query.answer("预览已关闭" if deleted else "无法删除预览，请手动删除。",show_alert=not deleted)
            return
        if action in ("admin", "back", "preview", "pal", "in", "t", "f", "item", "ask", "rm",
                       "attl", "attlog", "attask", "attoff"):
            await self._admin_callback(query, bot, parts)
            return
        from_dm = msg.chat.type == ChatType.PRIVATE
        if from_dm:
            if action != "offer" or len(parts) != 4 or not re.fullmatch(r"-\d{1,16}", parts[2]):
                await query.answer("请回到对应群使用此功能。", show_alert=True)
                return
            target = int(parts[2])
        elif msg.chat.type in GROUP_TYPES:
            target = msg.chat.id
        else:
            await query.answer("仅群聊可用。", show_alert=True)
            return
        if not self._pilot(target) or not await self._member(bot, target, actor) or not self._pilot(target):
            await query.answer("本群未开放此功能，或你已不在该群。", show_alert=True)
            return
        values = self.store.settings(target)
        if action == "home":
            await query.answer()
            await self._edit(query, *self.member_menu(target))
        elif action == "rules" and (values["onboarding"] or values["transparency"] or values["welcome"]):
            buttons = []
            if values["onboarding"] and values["ack"]:
                buttons.append([_button("确认已读", "ce:ack")])
            if values["transparency_contact"]:
                buttons.append([InlineKeyboardButton("联系管理员", url=values["transparency_contact"])])
            buttons.append([_button("返回功能菜单", "ce:home")])
            await query.answer()
            await self._edit(query, self._transparency(target, values), _markup(buttons))
        elif action == "ack" and values["onboarding"] and values["ack"]:
            changed = self.store.accept(target, actor, int(time.time()))
            await query.answer("你已确认群规，现在可按本群规则发言。" if changed else "你无需再次确认。", show_alert=True)
        elif action in ("resources", "events") and values[action]:
            try:
                offset = _number(parts[2], 0, 36)
            except (ValueError, IndexError):
                offset = 0
            await query.answer()
            await self._edit(query, *self._member_list(target, action, offset))
        elif action == "category" and values["resources"]:
            try:
                anchor = _number(parts[2], 1, 2**53-1)
                offset = _number(parts[3], 0, 36) if len(parts) == 4 else 0
            except (ValueError, IndexError):
                await query.answer("分类不存在。", show_alert=True)
                return
            category = self._category_view(target, anchor, offset)
            if category is None:
                await query.answer("分类已改变，请返回后重试。", show_alert=True)
                return
            await query.answer()
            await self._edit(query, *category)
        elif action == "resource" and values["resources"]:
            try:
                item = _number(parts[2], 1, 2**53-1)
            except (ValueError, IndexError):
                await query.answer("资料不存在。", show_alert=True)
                return
            res = next((r for r in self.store.resources(target) if r["id"] == item), None)
            if res is None:
                await query.answer("资料已删除。", show_alert=True)
                return
            await query.answer()
            await self._edit(
                query, f"📚 {res['category']} · {res['label']}\n\n{res['content']}",
                _markup([[_button("返回所在分类", f"ce:category:{item}")]]),
            )
        elif action == "mine" and values["badges"]:
            badges = self.store.badges(target, actor)
            labels = "、".join(row["label"] for row in badges)
            await query.answer(("🏅 你的徽章：" + labels)[:195] if badges else "你还没有群贡献徽章。", show_alert=True)
        elif action == "attendance" and values["events"]:
            try:
                offset = _number(parts[2], 0, 100000)
            except (ValueError, IndexError):
                offset = 0
            await query.answer()
            await self._edit(query, *self._attendance_list(target, admin=False, offset=offset))
        elif action in ("acard", "claimcode", "astatus") and values["events"]:
            try:
                item = _number(parts[2], 1, 2**53-1)
            except (ValueError, IndexError):
                await query.answer("活动不存在。", show_alert=True)
                return
            if not self.store.attendance(target, item):
                await query.answer("活动不存在或未设置核销。", show_alert=True)
                return
            if action == "claimcode":
                await self._claim_attendance(query, bot, target, actor, item)
            elif action == "astatus":
                entry = self.store.attendance_entry(item, actor)
                if entry and entry["state"] == "checked":
                    notice = "✅ 你已完成活动到场核销，无需再次领取。"
                elif self.store.attendance_open(target, item, int(time.time())):
                    notice = "已领取核销码，请查阅 Bot 私聊。" if entry and entry["state"] == "issued" else "尚未核销；符合资格可领取核销码。"
                else:
                    notice = "尚未核销；核销窗口未开放、已关闭或已暂停。"
                await query.answer(notice, show_alert=True)
            else:
                view = self._attendance_card(target, item)
                if view is None:
                    await query.answer("活动已取消或核销已关闭。", show_alert=True)
                    return
                await query.answer()
                await self._edit(query, *view)
        elif action in ("event", "join", "cancel", "accept", "status", "offer") and values["events"]:
            await self._event_callback(query, target, actor, action, parts)
        else:
            await query.answer("该功能未开启或入口已过期。", show_alert=True)

    async def _event_callback(self, query, chat, actor, action, parts):
        try:
            item = _number(parts[-1], 1, 2**53-1)
        except ValueError:
            await query.answer("活动不存在。", show_alert=True)
            return
        now = int(time.time())
        event = self.store.event(chat, item)
        if not event or event["cancelled"] or event["starts_at"] <= now:
            await query.answer("活动不存在、已取消或已开始。", show_alert=True)
            return
        if action == "event":
            await query.answer()
            await self._edit(query, *self._event_card(event))
            return
        if action == "status":
            row = self.store.event_user(item, actor)
            state = row["state"] if row else ""
            if state == "offered" and row["until_at"] <= now:
                state = "expired"
        else:
            state = self.store.rsvp(chat, item, actor, "accept" if action == "offer" else action, now)
        labels = {
            "": "你还没报名。", "going": "✅ 你已报名。", "waiting": "⏳ 你在候补名单，空出名额后需手动确认。",
            "offered": "有一个候补名额为你保留。请点击「确认候补名额」。",
            "cancelled": "已取消你的报名／候补。", "expired": "候补邀请已过期，可以重新候补。",
            "closed": "当前没有你可确认的空位。", "full": "候补名单已满，稍后再试。",
        }
        await query.answer(labels.get(state, "活动状态已变化。"), show_alert=True)

    async def tick(self, bot, now: int | None = None):
        # Explicit timestamps are a deterministic test/operational seam. Normal runs recheck time
        # after Telegram I/O to avoid sending a message that expired during a slow network request.
        current = (lambda: int(time.time())) if now is None else (lambda: now)
        self.store.expire_attendance(current())
        for event in self.store.active_events(current()):
            if self.enabled(event["chat_id"], "events"):
                self.store.prepare_notices(event, current())
        for n in self.store.notices(current()):
            # Absence or stale membership must never leak event content in a direct message.
            expected = "offered" if n["kind"] == "offer" else "going"
            if (n["cancelled"] or n["user_state"] != expected or not self.enabled(n["chat_id"], "events")
                    or not await self._member(bot, n["chat_id"], n["user_id"])):
                self.store.notice_state(n["id"], "skipped")
                continue
            # re-read after the network call, since the user may have cancelled in the meantime.
            participant = self.store.event_user(n["event_id"], n["user_id"])
            event = self.store.event(n["chat_id"], n["event_id"])
            if (not event or event["cancelled"] or not participant or participant["id"] != n["attendee_id"]
                    or participant["state"] != expected or n["deadline"] <= current()
                    or not self.enabled(n["chat_id"], "events")):
                self.store.notice_state(n["id"], "skipped")
                continue
            if not self.store.notice_state(n["id"], "sending"):
                continue
            if n["kind"] == "offer":
                text = f"活动「{n['title']}」有候补名额了。请在 {_when(n['deadline'], n['timezone'])} 前确认。"
                markup = _markup([[_button("确认候补名额", f"ce:offer:{n['chat_id']}:{n['event_id']}")]])
            else:
                text = f"活动提醒：「{n['title']}」将在 {_when(n['starts_at'], n['timezone'])} 开始。"
                markup = None
            try:
                await bot.send_message(n["user_id"], text, reply_markup=markup, link_preview_options=NO_PREVIEW)
            except TelegramError:
                self.store.notice_state(n["id"], "failed", expected="sending")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,n["chat_id"],"event_notice",resource=n["id"],reason="unknown")
            else:
                self.store.notice_state(n["id"], "sent", expected="sending")

        for item in self.store.due_announcements(current()):
            chat, id_ = item["chat_id"], item["id"]
            if not self.enabled(chat, "announcements"):
                continue
            if not await self._allowed(bot, chat, item["created_by"], pin=bool(item["unpin_at"])):
                self.store.announcement_state(id_, "cancelled", "queued")
                continue
            if item["deadline"] <= current():
                self.store.announcement_state(id_, "expired", "queued")
                continue
            if not self.enabled(chat, "announcements") or not self.store.announcement_state(id_, "sending", "queued"):
                continue
            try:
                sent = await bot.send_message(
                    chat, item["content"], message_thread_id=item["thread_id"], link_preview_options=NO_PREVIEW,
                )
            except BadRequest:
                self.store.announcement_state(id_, "failed", "sending")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,chat,"announcement",resource=id_)
            except TelegramError:
                # An ambiguous transport failure may have already sent it. Never auto-repost.
                self.store.announcement_state(id_, "unknown", "sending")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,chat,"announcement",resource=id_,reason="unknown")
            else:
                self.store.announcement_state(id_, "posted", "sending", sent.message_id)
                from .ops_alerts import recover as recover_incident
                recover_incident(self.engine,chat,"announcement",resource=id_)
                if item["unpin_at"] > current() and self._known(chat):
                    with migration_io(self.engine, chat):
                        # Record responsibility before API I/O so a restart still cleans up any pin.
                        self.store.set_pin_result(id_, 1)
                        try:
                            await bot.pin_chat_message(chat, sent.message_id, disable_notification=True)
                        except BadRequest:
                            self.store.set_pin_result(id_, -1)
                            from .ops_alerts import report as report_incident
                            await report_incident(self.engine,bot,chat,"announcement_pin",resource=id_)
                        except TelegramError:
                            logger.info("Announcement pin unconfirmed, group %s", chat)
                            from .ops_alerts import report as report_incident
                            await report_incident(self.engine,bot,chat,"announcement_pin",resource=id_,reason="unknown")
        # Cleanup is independent of any future pilot/toggle decision.
        for item in self.store.due_unpins(current()):
            if not self._known(item["chat_id"]):
                continue
            with migration_io(self.engine, item["chat_id"]):
                try:
                    await bot.unpin_chat_message(item["chat_id"], item["message_id"])
                except TelegramError:
                    self.store.set_pin_result(item["id"], -2)
                    from .ops_alerts import report as report_incident
                    await report_incident(self.engine,bot,item["chat_id"],"announcement_unpin",resource=item["id"],reason="unknown")
                else:
                    self.store.set_pin_result(item["id"], 2)


async def community_extension_callback(update, context):
    engine = context.application.bot_data["engine"]
    ext = getattr(engine, "community_extensions", None)
    if ext:
        await ext.callback(update.callback_query, context.bot)


async def cmd_community(update, context):
    engine = context.application.bot_data["engine"]
    ext = getattr(engine, "community_extensions", None)
    if ext:
        await ext.command(update, context)
