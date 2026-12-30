"""Admin-only button and reply workflows for optional community features."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
import time

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from .module_roles import module_allowed
from .addons import NO_PREVIEW, _content, _int, _shop_url
from .shop_panel import _flag, shop_link

PANEL_PATTERN = r"^cp:[0-9a-f]{12}:[a-z][a-z0-9]{0,19}$"
TTL = 20 * 60
RAFFLE_FIELDS = {
    "title": ("活动名称", "请输入活动名称（最多 70 字）。"),
    "prize": ("奖品名称", "请输入奖品名称（最多 120 字）。"),
    "quantity": ("奖品总份数", "请输入奖品总份数（1–9999）。"),
    "winners": ("中奖人数", "请输入中奖人数（1–10，不超过奖品总份数）。每位固定 1 份。"),
    "when": (
        "开奖时间",
        "请输入发布后多少分钟（1–10080，例如 60 表示 1 小时），或指定日期时间：YYYY-MM-DD HH:MM +08:00。",
    ),
}
SHOP_FIELDS = {
    "name": ("商品名称", "请输入商品名称（最多 70 字）。"),
    "price": ("价格", "请输入展示价格，例如 ¥19（最多 32 字）。"),
    "url": ("购买链接", "请输入 https:// 开头的外部店铺链接。"),
    "photo": ("商品图片", "回复一张照片（不是文件），或输入 - 清除图片。"),
}


@dataclass(frozen=True)
class DrawTime:
    minutes: int = 0
    timestamp: int = 0
    offset: int = 0
    label: str = ""

    def at(self, now: int) -> int:
        return now + self.minutes * 60 if self.minutes else self.timestamp


def parse_draw_time(text: str, now: int) -> DrawTime | None:
    minutes = _int(text, 10080)
    if minutes is not None:
        return DrawTime(minutes=minutes, label=f"发布后 {minutes} 分钟")
    # Require an explicit UTC offset; do not interpret a group's time on the host's timezone.
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{2}:\d{2}", text):
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M %z")
    except ValueError:
        return None
    stamp = int(dt.timestamp())
    offset = int(dt.utcoffset().total_seconds() / 60)
    if not now < stamp <= now + 7 * 86400 or not -720 <= offset <= 840:
        return None
    return DrawTime(timestamp=stamp, offset=offset, label=dt.isoformat(sep=" ", timespec="minutes"))


@dataclass
class Draft:
    token: str
    feature: str
    target: int
    target_name: str
    thread: int | None
    author: int
    chat: int
    panel_id: int = 0
    expires: float = field(default_factory=lambda: time.monotonic() + TTL)
    stage: str = "edit"
    data: dict = field(default_factory=dict)
    pending: tuple[int, str] | None = None
    page: int = 0
    remove_id: int | None = None
    raffle_id: int | None = None
    shop_admin_link: str | None = None


def _button(draft: Draft, text: str, action: str):
    return InlineKeyboardButton(text, callback_data=f"cp:{draft.token}:{action}")


class CommunityPanel:
    def __init__(self, engine, service):
        self.engine = engine
        self.service = service
        self.store = engine.storage.addons
        self.drafts: dict[str, Draft] = {}
        self.prompts: dict[tuple[int, int], str] = {}

    def _clear_prompt(self, draft: Draft) -> None:
        if draft.pending:
            self.prompts.pop((draft.chat, draft.pending[0]), None)
            draft.pending = None

    def _discard(self, draft: Draft) -> None:
        self._clear_prompt(draft)
        self.drafts.pop(draft.token, None)

    def _prune(self) -> None:
        now = time.monotonic()
        for draft in list(self.drafts.values()):
            if draft.expires <= now:
                self._discard(draft)

    async def allowed(self, bot, cid: int, uid: int, feature: str) -> bool:
        if not (
            self.engine.is_group_allowed(cid) and self.engine.storage.has_group(cid)
            and self.store.enabled(cid, feature)
        ):
            return False
        return (
            await self.engine.check_admin_perm(bot, cid, uid, require_restrict=True, fresh=True)
            and await module_allowed(self.engine, bot, cid, uid, feature, require_restrict=True)
            and self.store.enabled(cid, feature)
        )

    async def open(self, query, bot, cid: int, feature: str) -> None:
        self._prune()
        msg, uid = query.message, query.from_user.id
        if not msg or (msg.chat.type != "private" and msg.chat.id != cid):
            await query.answer("请从该群或私聊的配置面板打开。", show_alert=True)
            return
        if not await self.allowed(bot, cid, uid, feature):
            await query.answer("请先开启功能，并确认你有本群管理权限。", show_alert=True)
            return
        for previous in list(self.drafts.values()):
            if (previous.target, previous.author, previous.feature) == (cid, uid, feature):
                if previous.stage == "busy":
                    await query.answer("上一项操作正在处理，请稍后再打开。", show_alert=True)
                    return
                self._discard(previous)
        if len(self.drafts) >= 128:
            await query.answer("当前面板较多，请稍后再试。", show_alert=True)
            return
        settings = self.engine.get_group_settings(cid)
        draft = Draft(
            secrets.token_hex(6), feature, cid, settings.chat_title or str(cid),
            getattr(msg, "message_thread_id", None) if msg.chat.id == cid else None,
            uid, msg.chat.id, stage="list" if feature == "shop" else "home",
            shop_admin_link=shop_link(getattr(bot, "username", None), cid, "a")
                if feature == "shop" and (_flag(self.engine, cid) or self.store.shop.orders(cid)) else None,
        )
        await query.answer()
        text, markup = self.render(draft)
        sent = await msg.reply_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
        draft.panel_id = sent.message_id
        self.drafts[draft.token] = draft

    def render(self, draft: Draft, notice: str = ""):
        d = draft.data
        if draft.feature == "raffle" and draft.stage in ("home", "abort", "result"):
            title = f"🎁 抽奖管理 · {draft.target_name}"
            current = self.store.active_raffle(draft.target)
            selected = self.store.raffle(draft.raffle_id) if draft.raffle_id else None
            if (
                draft.stage == "abort" and current and current["closes_at"] > time.time()
                and current["id"] == draft.raffle_id
            ):
                text = f"{title}\n\n确认取消 #{current['id']} {current['title'] or current['prize']}？"
                buttons = [[_button(draft, "确认取消", "abortyes"), _button(draft, "返回", "home")]]
            elif draft.stage == "result" and selected and selected["chat_id"] == draft.target:
                winners = json.loads(selected["winners"])
                heading = f"#{selected['id']} {selected['title'] or selected['prize']}"
                if selected["status"] == "cancelled":
                    result = "已取消。"
                else:
                    result = f"已开奖，{selected['entrant_count']} 人报名。"
                    if winners:
                        result += "\n中奖者（每人 1 份）：" + "、".join(name for _, name in winners)
                    else:
                        result += "\n无人中奖。"
                text = f"{title}\n\n{heading}\n{result}"
                buttons = [[_button(draft, "返回活动列表", "home")]]
            else:
                text = title
                if current and current["closes_at"] > time.time():
                    zone = timezone(timedelta(minutes=current["timezone_minutes"]))
                    deadline = datetime.fromtimestamp(current["closes_at"], zone).isoformat(sep=" ", timespec="seconds")
                    text += f"\n\n当前活动：#{current['id']} {current['title'] or current['prize']}\n截止：{deadline}"
                    buttons = [[_button(draft, "取消当前抽奖", f"a{current['id']}")]]
                else:
                    text += "\n\n当前没有可报名的活动。"
                    buttons = [[_button(draft, "＋ 新建抽奖", "new")]]
                recent = self.store.recent_raffles(draft.target)
                if recent:
                    text += "\n\n最近 5 场可在下方查看。"
                    buttons.extend([[
                        _button(draft, f"结果 #{r['id']} {r['title'] or r['prize']}", f"v{r['id']}")
                    ] for r in recent])
        elif draft.feature == "shop" and draft.stage in ("list", "remove"):
            rows = self.store.products(draft.target, draft.page * 10)
            heading = f"🛒 商城管理 · {draft.target_name}"
            buttons = [[_button(draft, "＋ 新增商品", "new")]]
            if draft.shop_admin_link:
                buttons.append([InlineKeyboardButton("规格、库存与订单 · 私聊", url=draft.shop_admin_link)])
            if draft.stage == "remove":
                product = self.store.product(draft.target, draft.remove_id)
                if product:
                    return (
                        f"{heading}\n\n确认下架 #{product['id']} {product['name']}？\n"
                        "此前发出的商品列表不会自动更新。",
                        InlineKeyboardMarkup([[
                            _button(draft, "确认下架", "drop"), _button(draft, "返回列表", "list"),
                        ]]),
                    )
            visible = rows[:10]
            text = f"{heading}\n\n" + ("\n".join(
                f"#{p['id']} {p['name']}｜{p['price']}" for p in visible
            ) if visible else "这一页暂无商品。")
            buttons.extend([[_button(draft, f"下架 #{p['id']} {p['name'][:20]}", f"r{p['id']}")]
                            for p in visible if not self.store.shop.managed(draft.target, p["id"])])
            nav = []
            if draft.page > 0:
                nav.append(_button(draft, "上一页", f"p{draft.page - 1}"))
            if len(rows) > 10:
                nav.append(_button(draft, "下一页", f"p{draft.page + 1}"))
            if nav:
                buttons.append(nav)
        else:
            raffle = draft.feature == "raffle"
            labels = RAFFLE_FIELDS if raffle else SHOP_FIELDS
            title = "免费抽奖设置" if raffle else "商品上架设置"
            preview = draft.stage == "preview"
            text = f"{'预览 · ' if preview else ''}{title} · {draft.target_name}\n\n"
            for key, (label, _) in labels.items():
                value = d.get(key)
                if key == "when" and value:
                    value = value.label
                elif key == "photo":
                    value = "已附照片" if value else "无（可选）"
                text += f"{label}：{value or '未设置'}\n"
            text += (
                "\n每位中奖者固定 1 份；报名免费，不要求购买。"
                if raffle else "\n购买跳转到外部店铺，Bot 不收款。"
            )
            if preview:
                buttons = [[
                    _button(draft, "确认发布" if raffle else "确认上架", "publish"),
                    _button(draft, "返回修改", "edit"),
                ]]
            else:
                buttons = [[_button(draft, f"设置{label}", key)] for key, (label, _) in labels.items()]
                buttons.append([_button(draft, "预览", "preview")])
            if raffle:
                buttons.append([_button(draft, "返回活动列表", "home")])
            else:
                buttons.append([_button(draft, "返回商品列表", "list")])
        if draft.stage in {"home", "list"}:
            buttons.append([_button(draft, "⬅️ 返回群设置", "backcfg")])
        buttons.append([_button(draft, "关闭面板", "close")])
        return (text + (f"\n\n{notice}" if notice else ""), InlineKeyboardMarkup(buttons))

    async def refresh(self, bot, draft: Draft, notice: str = "") -> None:
        text, markup = self.render(draft, notice)
        try:
            await bot.edit_message_text(
                chat_id=draft.chat, message_id=draft.panel_id, text=text,
                reply_markup=markup, link_preview_options=NO_PREVIEW,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    @staticmethod
    def _validate(draft: Draft, now: int) -> str:
        d = draft.data
        if draft.feature == "shop":
            return "" if all(d.get(k) for k in ("name", "price", "url")) else "请先填商品名称、价格和购买链接。"
        if not all(d.get(k) for k in RAFFLE_FIELDS):
            return "请先填完五项抽奖设置。"
        if d["winners"] > d["quantity"]:
            return "中奖人数不能超过奖品总份数。"
        if not now < d["when"].at(now) <= now + 7 * 86400:
            return "开奖时间已过或超过 7 天，请重新设置。"
        return ""

    async def callback(self, query, bot) -> None:
        self._prune()
        _, token, action = query.data.split(":")
        draft = self.drafts.get(token)
        msg = query.message
        if not draft or not msg or (draft.chat, draft.panel_id) != (msg.chat.id, msg.message_id):
            await query.answer("面板已失效，请从 /config 重新打开。", show_alert=True)
            return
        if draft.author != query.from_user.id:
            await query.answer("这是另一位管理员的面板。请打开自己的面板。", show_alert=True)
            return
        if action == "close":
            if draft.stage=="busy":
                await query.answer("操作处理中，请稍后关闭。",show_alert=True)
                return
            self._discard(draft)
            try: deleted=await msg.delete()
            except TelegramError: deleted=False
            if not deleted:
                try: await query.edit_message_text("面板已关闭。",reply_markup=None)
                except TelegramError: pass
            await query.answer("已关闭面板" if deleted else "已停止面板操作，消息未删除。")
            return
        if not await self.allowed(bot, draft.target, draft.author, draft.feature):
            self._discard(draft)
            await query.answer("功能已关闭或管理权限已变更。", show_alert=True)
            return
        if self.drafts.get(token) is not draft or draft.stage == "busy":
            await query.answer("操作处理中或面板已关闭。", show_alert=True)
            return
        fields = RAFFLE_FIELDS if draft.feature == "raffle" else SHOP_FIELDS
        if action == "publish" and draft.stage == "preview":
            self._clear_prompt(draft)
            await self._publish(query, bot, draft)
            return
        if action == "backcfg" and draft.stage in {"home","list"}:
            from .panel import build_panel_view
            self._discard(draft)
            text, markup=build_panel_view(self.engine,self.engine.get_group_settings(draft.target),private=msg.chat.type=="private")
            await query.answer("已返回群设置")
            await query.edit_message_text(text,reply_markup=markup)
            return
        if action in fields and draft.stage == "edit":
            self._clear_prompt(draft)
            await query.answer()
            prompt = await msg.reply_text(
                f"请直接回复这条消息。{fields[action][1]}",
                reply_markup=ForceReply(input_field_placeholder=fields[action][0]),
            )
            if self.drafts.get(token) is draft and draft.stage == "edit":
                self._clear_prompt(draft)
                draft.pending = (prompt.message_id, action)
                self.prompts[(draft.chat, prompt.message_id)] = draft.token
            return
        self._clear_prompt(draft)
        if action == "preview" and draft.stage == "edit":
            error = self._validate(draft, int(time.time()))
            if error:
                await query.answer(error, show_alert=True)
                return
            draft.stage = "preview"
        elif action == "edit" and draft.stage == "preview":
            draft.stage = "edit"
        elif draft.feature == "raffle" and action == "home":
            draft.data.clear()
            draft.raffle_id, draft.stage = None, "home"
        elif draft.feature == "raffle" and action == "new" and draft.stage == "home":
            draft.data.clear()
            draft.stage = "edit"
        elif draft.feature == "raffle" and draft.stage == "home" and action.startswith(("a", "v")):
            raffle_id = _int(action[1:])
            current = self.store.raffle(raffle_id) if raffle_id else None
            if not current or current["chat_id"] != draft.target:
                await query.answer("未找到本群的这场活动。", show_alert=True)
                return
            now = int(time.time())
            if action[0] == "a" and current["status"] == "open" and current["closes_at"] > now:
                draft.stage = "abort"
            elif action[0] == "v" and current["status"] in ("drawn", "cancelled"):
                draft.stage = "result"
            else:
                await query.answer("活动状态已变化，请刷新面板。", show_alert=True)
                await self.refresh(bot, draft)
                return
            draft.raffle_id = raffle_id
        elif draft.feature == "raffle" and draft.stage == "abort" and action == "abortyes":
            cancelled = self.store.cancel_open(draft.target, int(time.time()), raffle_id=draft.raffle_id)
            draft.raffle_id, draft.stage = None, "home"
            await query.answer("已取消，原卡片会更新。" if cancelled else "这场抽奖已结束。", show_alert=True)
            await self.refresh(bot, draft)
            return
        elif draft.feature == "shop" and action == "new" and draft.stage == "list":
            draft.data.clear()
            draft.stage = "edit"
        elif draft.feature == "shop" and action == "list":
            draft.data.clear()
            draft.stage = "list"
        elif draft.feature == "shop" and draft.stage == "list" and re.fullmatch(r"p[0-4]", action):
            draft.page = int(action[1:])
        elif draft.feature == "shop" and draft.stage == "list" and action.startswith("r"):
            product_id = _int(action[1:])
            if not product_id or not self.store.product(draft.target, product_id):
                await query.answer("未找到本群的这个商品。", show_alert=True)
                return
            if self.store.shop.managed(draft.target, product_id):
                await query.answer("请从私聊规格面板下架兑换商品。", show_alert=True)
                return
            draft.remove_id, draft.stage = product_id, "remove"
        elif draft.feature == "shop" and draft.stage == "remove" and action == "drop":
            removed = self.store.remove_product(draft.target, draft.remove_id)
            draft.remove_id, draft.stage = None, "list"
            await query.answer("已下架。" if removed else "商品已下架。")
            await self.refresh(bot, draft)
            return
        else:
            await query.answer("按钮已失效，请按面板当前提示操作。", show_alert=True)
            return
        await query.answer()
        await self.refresh(bot, draft)

    async def _publish(self, query, bot, draft: Draft) -> None:
        now = int(time.time())
        error = self._validate(draft, now)
        if error:
            draft.stage = "edit"
            await query.answer(error, show_alert=True)
            await self.refresh(bot, draft)
            return
        draft.stage = "busy"
        d = draft.data
        if draft.feature == "shop":
            product_id = self.store.add_product(draft.target, d["name"], d["price"], d["url"], d.get("photo", ""))
            if product_id is None:
                draft.stage = "preview"
                await query.answer("本群最多 50 件商品。", show_alert=True)
                return
            draft.data.clear()
            draft.stage, draft.page = "list", 0
            await query.answer(f"已上架 #{product_id}。", show_alert=True)
            await self.refresh(bot, draft)
            return
        self.store.finish_due(now)
        rid = self.store.create_raffle(
            draft.target, draft.thread, d["prize"], d["when"].at(now), d["winners"],
            title=d["title"], quantity=d["quantity"], timezone_minutes=d["when"].offset,
        )
        if rid is None:
            draft.stage = "preview"
            await query.answer("本群已有一场抽奖，请先等它结束或取消。", show_alert=True)
            return
        try:
            await query.answer("正在发布到目标群。")
        except TelegramError:
            pass  # Expired callback acknowledgements must not leave an orphaned activity.
        try:
            published = await self.service.publish_card(bot, rid) if await self.allowed(bot, draft.target, draft.author, draft.feature) else False
        except TelegramError:
            published = False
        if published:
            self._discard(draft)
            await query.edit_message_text(f"✅ 免费抽奖 #{rid} 已发布到「{draft.target_name}」。", reply_markup=None)
        else:
            self.store.cancel_open(draft.target, int(time.time()), raffle_id=rid)
            draft.stage = "preview"
            await self.refresh(bot, draft, "未确认卡片发出，活动已关闭。请检查群权限，再确认发布。")

    async def receive(self, update, context) -> bool:
        if await self.service.shop_panel.receive(update, context):
            return True
        msg, user = update.message, update.effective_user
        reply = getattr(msg, "reply_to_message", None)
        if not reply or not user:
            return False
        self._prune()
        token = self.prompts.get((msg.chat.id, reply.message_id))
        draft = self.drafts.get(token)
        if not draft or draft.author != user.id or not draft.pending or draft.stage != "edit":
            return False
        pending = draft.pending
        if not await self.allowed(context.bot, draft.target, user.id, draft.feature):
            self._discard(draft)
            return False
        if self.drafts.get(token) is not draft or draft.pending != pending or draft.stage != "edit":
            return False
        key = pending[1]
        raw = (msg.text or "").strip()
        value = self._parse(key, raw, msg)
        if value is None:
            await msg.reply_text("输入格式不对，请按原提示重新回复。")
            return True
        self._clear_prompt(draft)
        draft.data[key] = value
        if msg.chat.id == draft.target:
            self.engine.mark_command_handled(msg.chat.id, msg.message_id)
        if draft.feature == "raffle":
            label = RAFFLE_FIELDS[key][0]
            notice = f"✅ {label}已填入草稿。"
            if key == "when":
                notice += f"开奖：{value.label}。"
            filled = sum(bool(draft.data.get(field)) for field in RAFFLE_FIELDS)
            if filled < len(RAFFLE_FIELDS):
                notice += f"已填 {filled}/{len(RAFFLE_FIELDS)} 项，请回到抽奖面板继续填写。"
            else:
                error = self._validate(draft, int(time.time()))
                notice += f"暂不能发布：{error}" if error else (
                    "抽奖设置已填完，尚未发布。请回到抽奖面板，点击「预览」→「确认发布」。"
                )
            await self.refresh(context.bot, draft, notice)
            await msg.reply_text(notice)
        else:
            label = SHOP_FIELDS[key][0]
            notice = "✅ 已从草稿清除商品图片。" if key == "photo" and not value else f"✅ {label}已填入草稿。"
            if all(draft.data.get(field) for field in ("name", "price", "url")):
                notice += "必填项已齐，商品尚未上架。请回到面板，点击「预览」→「确认上架」。"
            else:
                notice += "请回到商品面板继续填写。"
            await self.refresh(context.bot, draft, notice)
            await msg.reply_text(notice)
        return True

    @staticmethod
    def _parse(key: str, raw: str, msg):
        if key in ("title", "prize", "name", "price"):
            return _content(raw, {"title": 70, "prize": 120, "name": 70, "price": 32}[key]) or None
        if key in ("quantity", "winners"):
            return _int(raw, 9999 if key == "quantity" else 10)
        if key == "when":
            return parse_draw_time(raw, int(time.time()))
        if key == "url":
            return raw if _shop_url(raw) else None
        if key == "photo":
            photos = getattr(msg, "photo", None)
            return photos[-1].file_id if photos else ("" if raw == "-" else None)
        return None


async def handle_community_panel(update, context) -> None:
    await context.application.bot_data["community_panel"].callback(update.callback_query, context.bot)
