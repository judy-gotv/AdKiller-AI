"""Private catalog, order and inventory workflows routed from /shop and /config."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
import secrets
import time

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, RetryAfter, TelegramError

from .module_roles import module_allowed
from .shop_store import MAX_STOCK, ORDER_LABELS, ShopError

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
from .group_migration import group_held

SHOP_CALLBACK_PATTERN = r"^sx:[0-9a-f]{12}:[a-z]{1,8}[0-9]{0,19}$"
START = re.compile(r"shop_([np][1-9][0-9]{0,18})_(a|o|[0-9]{1,19})")
TTL = 25 * 60
KIND_LABELS = {"stock": "普通库存", "code": "兑换码", "pickup": "自提", "bundle": "礼包"}
INPUTS = {
    "new": ("商品名称", "请输入商品名称（最多 70 字）。添加规格后，该商品才会展示给成员。"),
    "window": ("销售窗口和领取上限",
               "请输入：开始 | 截止 | 每人上限。时间格式为 2027-01-05 20:00 +08:00；立即开始或不限时填 -。"),
    "spec": ("新增规格", "请输入：规格名称 | 类型 | 库存。类型填 普通库存 / 兑换码 / 自提 / 礼包。兑换码、礼包的库存填 0。"),
    "stock": ("设置库存", "请输入实际剩余库存（0–100000，不含已占用数量）。"),
    "codes": ("导入兑换码", "每行一个兑换码（最多 100 行）。仅在这条私聊回复中输入，不会显示在面板或群里。"),
    "bundle": ("设置礼包组成", "请输入：规格ID×数量，规格ID×数量，例如 3×2，9×1。只可用本群其他商品的普通库存规格。"),
    "slot": ("新建自提时段", "请输入：开始 | 结束 | 名额 | 取货说明。时间格式为 2027-01-05 20:00 +08:00。"),
    "pickup": ("核销领取码", "请输入成员出示的 16 位领取码。请只在核对领取时段并准备好货物后核销。"),
}


def _quantity(text, low, high):
    if not re.fullmatch(r"[0-9]{1,19}", text) or not low <= int(text) <= high:
        raise ShopError(f"请输入 {low}–{high} 的整数。")
    return int(text)


def _timestamp(raw, *, optional=False):
    if optional and raw == "-":
        return 0
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} [+-][0-9]{2}:[0-9]{2}", raw):
        raise ShopError("时间请用 YYYY-MM-DD HH:MM +08:00 格式。")
    try:
        dt = datetime.strptime(raw, "%Y-%m-%d %H:%M %z")
        if not 2000 <= dt.year <= 2100 or not -12 * 3600 <= dt.utcoffset().total_seconds() <= 14 * 3600:
            raise ValueError
        return int(dt.timestamp())
    except ValueError:
        raise ShopError("该日期或时区无效。") from None


def _time(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%m-%d %H:%M UTC")


def _flag(engine, cid):
    try:
        from .ops_v22 import pilot_enabled
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.ops_v22":
            raise
        return False
    return pilot_enabled(engine, cid, "commerce")


def shop_link(username, cid, target=0):
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return None
    return f"https://t.me/{username}?start=shop_{'n' if cid < 0 else 'p'}{abs(cid)}_{target}"


def group_ready(engine, cid):
    return engine.is_group_allowed(cid) and engine.storage.has_group(cid)


def _is_member(member):
    return member.status in ("creator", "administrator", "member") or (
        member.status == "restricted" and getattr(member, "is_member", False))


async def shop_member(bot, cid, uid):
    try:
        return _is_member(await bot.get_chat_member(cid, uid))
    except TelegramError:
        return False


@dataclass
class Session:
    token: str
    group: int
    uid: int
    admin: bool
    panel: int = 0
    expires: float = field(default_factory=lambda: time.monotonic() + TTL)
    stage: str = "products"
    page: int = 0
    product: int = 0
    sku: int = 0
    order: int = 0
    slot: int = 0
    nonce: str = ""
    prompt: tuple[int, str] | None = None


class ShopPanel:
    def __init__(self, engine):
        self.engine = engine
        self.addons = engine.storage.addons
        self.store = self.addons.shop
        self.sessions: dict[str, Session] = {}

    def prune(self):
        for token, item in list(self.sessions.items()):
            if item.expires <= time.monotonic():
                self.sessions.pop(token, None)

    async def allowed(self, bot, session, *, catalog=True):
        if not group_ready(self.engine, session.group):
            return False
        if session.admin:
            try:
                member = await bot.get_chat_member(session.group, session.uid)
            except TelegramError:
                return False
            return (member.status == "creator" or (
                member.status == "administrator" and getattr(member, "can_restrict_members", False)
            )) and await module_allowed(self.engine, bot, session.group, session.uid, "shop", member=member, require_restrict=True)
        if not catalog:
            return True   # A previously ordered member can see their OWN records after leaving.
        return await shop_member(bot, session.group, session.uid)

    def active(self, group):
        return self.addons.enabled(group, "shop") and _flag(self.engine, group)

    async def open(self, msg, bot, cid, uid, target):
        self.prune()
        old = [item for item in self.sessions.values() if item.uid == uid and item.group == cid and item.admin == (target == "a")]
        for item in old:
            self.sessions.pop(item.token, None)
        if len(self.sessions) >= 512:
            await msg.reply_text("当前面板较多，请稍后再试。")
            return
        session = Session(secrets.token_hex(6), cid, uid, target == "a")
        if target == "o":
            session.stage = "orders"
        elif target not in ("a", "0"):
            session.product = _quantity(target, 1, (1 << 63)-1)
            session.stage = "product"
        if not await self.allowed(bot, session, catalog=target != "o"):
            await msg.reply_text("无法打开商城，请确认你是该群成员或当前管理员。")
            return
        if not self.active(cid) and target not in ("a", "o"):
            await msg.reply_text("群商城兑换功能未开启。")
            return
        if session.admin and not _flag(self.engine, cid) and not self.store.orders(cid):
            await msg.reply_text("群商城扩展未开启，请从群配置查看试点开关。")
            return
        text, buttons = self.render(session)
        card = await msg.reply_text(text, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True)
        session.panel = card.message_id
        self.sessions[session.token] = session

    @staticmethod
    def btn(s, label, action):
        return InlineKeyboardButton(label, callback_data=f"sx:{s.token}:{action}")

    def render(self, s, notice=""):
        now = int(time.time())
        b = lambda label, action: self.btn(s, label, action)
        buttons = []
        text = "🛒 商城管理" if s.admin else "🛒 群商城 · 免费兑换"
        product = self.store.product(s.group, s.product) if s.product else None
        sku = self.store.sku(s.group, s.sku) if s.sku else None
        order = self.store.order(s.group, s.order, None if s.admin else s.uid) if s.order else None
        if s.stage == "products":
            products = (self.addons.products(s.group, s.page * 10) if s.admin
                        else self.store.public_products(s.group, now, s.page * 10))
            if s.admin:
                if self.active(s.group):
                    buttons += [[b("＋ 新增兑换商品", "new"), b("自提核销", "pickup")]]
                else:
                    text += "\n扩展已暂停，不能新建订单或更改商品。"
                    buttons += [[b("已有订单自提核销", "pickup")]]
            else:
                text += "\n商品不收款。外部店铺购买另行办理。"
            buttons.append([b("商城订单" if s.admin else "我的订单", "orders")])
            for x in products[:10]:
                buttons.append([b(f"#{x['id']} {x['name'][:35]}", f"prod{x['id']}")])
            self.page(s, buttons, len(products) > 10)
        elif s.stage in ("product", "sku", "choose", "confirm", "remove") and product and (s.admin or self.store.visible(product, now)):
            text += f"\n\n#{product['id']} {product['name']}"
            if s.stage == "remove" and s.admin:
                text += "\n确认永久下架商品？历史订单与已预约名额保留；相关礼包会暂停领取。"
                buttons.append([b("确认下架", "drop"), b("返回商品", f"prod{s.product}")])
            elif s.stage == "product":
                if s.admin:
                    text += (f"\n每人上限：{product['member_cap']}（按商品累计）"
                             f"\n开始：{_time(product['starts_at']) if product['starts_at'] else '立即'}"
                             f"\n截止：{_time(product['ends_at']) if product['ends_at'] else '不限'}")
                    if self.active(s.group):
                        buttons.append([b("定时/限领设置", "window"), b("＋ 新增规格", "spec")])
                    buttons.append([b("下架商品", "remove")])
                if product["url"]:
                    buttons.append([InlineKeyboardButton("前往外部店铺", url=product["url"])])
                for r in self.store.skus(s.group, product["id"]):
                    balance = self.store.stock(r, now)
                    buttons.append([b(f"#{r['id']} {r['label'][:28]} · {'余 '+str(balance) if balance else '缺货'}", f"sku{r['id']}")])
                buttons.append([b("返回商品列表", "products")])
            elif sku and sku["product_id"] == product["id"]:
                balance = self.store.stock(sku, now)
                text += f"\n规格：{sku['label']} · {KIND_LABELS[sku['kind']]}\n可领：{balance}"
                if sku["kind"] == "bundle":
                    text += "\n礼包组成：" + (("；".join(
                        f"#{r['id']} {r['name']} / {r['label']} × {r['quantity']}"
                        for r in self.store.components(sku["id"]) if r["name"])) or "未设置")
                if s.admin:
                    if self.active(s.group):
                        if sku["kind"] in ("stock", "pickup"):
                            buttons.append([b("设置库存", "stock")])
                        if sku["kind"] == "code":
                            buttons.append([b("私聊导入兑换码", "codes")])
                        elif sku["kind"] == "bundle":
                            buttons.append([b("设置礼包组成", "bundle")])
                        elif sku["kind"] == "pickup":
                            buttons.append([b("新增自提时段", "slot")])
                            for r in self.store.slots(sku["id"], now):
                                text += f"\n{_time(r['starts_at'])}–{_time(r['ends_at'])} · 名额 {r['available']}/{r['capacity']} · {r['label']}"
                elif s.stage == "confirm":
                    text += "\n\n确认后占用一份库存。此操作免费。"
                    if s.slot:
                        slot = next((r for r in self.store.slots(sku["id"], now) if r["id"] == s.slot), None)
                        if slot:
                            text += f"\n取货：{_time(slot['starts_at'])}–{_time(slot['ends_at'])} · {slot['label']}"
                    buttons.append([b("确认领取", "claim")])
                elif s.stage == "choose":
                    text += "\n请选择一段可用的取货时间："
                    for slot in self.store.slots(sku["id"], now):
                        if slot["available"] > 0:
                            buttons.append([b(f"{_time(slot['starts_at'])} · 剩 {slot['available']} 位", f"slot{slot['id']}")])
                elif self.active(s.group):
                    alert_row = self.store.alert_status(s.group, s.uid, s.sku)
                    if balance:
                        buttons.append([b("预约取货" if sku["kind"] == "pickup" else "免费领取",
                                          "choose" if sku["kind"] == "pickup" else "confirm")])
                    if alert_row:
                        buttons.append([b("关闭到货提醒", "unalert")])
                    elif not balance:
                        buttons.append([b("到货提醒我", "alert")])
                buttons.append([b("返回规格" if s.stage != "sku" else "返回商品",
                                  f"sku{s.sku}" if s.stage != "sku" else f"prod{s.product}")])
        elif s.stage == "orders":
            text += "\n\n按时间倒序。订单不会重复扣除库存。"
            rows = self.store.orders(s.group, offset=s.page * 8, user_id=None if s.admin else s.uid)
            for row in rows[:8]:
                buttons.append([b(f"#{row['id']} · {row['product'][:30]} · {ORDER_LABELS[row['state']]}",
                                  f"order{row['id']}")])
            if not rows:
                text += "\n暂无订单。"
            self.page(s, buttons, len(rows) > 8)
            buttons.append([b("返回商城", "products")])
        elif s.stage in ("order", "cancel", "reslot") and order:
            text += f"\n\n订单 #{order['id']} · {order['product']} / {order['variant']}"
            text += f"\n状态：{ORDER_LABELS[order['state']]}\n创建：{_time(order['created_at'])}"
            if s.admin:
                text += f"\n成员 ID：{order['user_id']}"
            if order["pickup_place"]:
                text += (f"\n自提：{_time(order['starts_at'])}–{_time(order['ends_at'])}"
                         f" · {order['pickup_place']}")
            if order["pickup_token"] and not s.admin:
                text += f"\n领取码：{order['pickup_token']}（请现场出示）"
            parts = json.loads(order["contents"])
            if parts:
                text += "\n商品清单：" + "；".join(f"{name}/{variant} × {qty}" for name, variant, qty in parts)
            events = self.store.events(s.group, order["id"])
            text += "\n\n最近记录：\n" + "\n".join(f"{_time(r['at'])} · {r['action']}" for r in events)
            if s.admin:
                if order["kind"] == "code":
                    buttons.append([b("私聊补发原码", "resend")])
                elif order["kind"] in ("bundle", "stock"):
                    buttons.append([b("标记已发放", "sent"), b("标记待补发", "retry")])
            elif order["state"] == "booked" and order["ends_at"] > now:
                if s.stage == "cancel":
                    text += "\n确认取消预约？旧领取码立即作废。"
                    buttons.append([b("确认取消预约", "cancelok")])
                elif s.stage == "reslot":
                    text += "\n请选择新时段："
                    for slot in self.store.slots(order["sku_id"], now):
                        if slot["available"] > 0 and slot["id"] != order["slot_id"]:
                            buttons.append([b(f"{_time(slot['starts_at'])} · 剩 {slot['available']} 位",
                                              f"move{slot['id']}")])
                else:
                    buttons.append([b("改期", "reslot"), b("取消预约", "cancel")])
            buttons.append([b("返回订单" if s.stage in ("cancel","reslot") else "返回订单列表",
                              f"order{s.order}" if s.stage != "order" else "orders")])
        else:
            text += "\n此页面已不可用。"
            buttons.append([b("返回商品列表", "products"), b("我的订单" if not s.admin else "商城订单", "orders")])
        if notice:
            text += f"\n\n{notice}"
        if s.stage == "products":
            buttons.append([b("⬅️ 返回群设置" if s.admin else "⬅️ 返回机器人主菜单","backcfg" if s.admin else "backhome")])
        buttons.append([b("关闭", "close")])
        return text[:4000], InlineKeyboardMarkup(buttons)

    def page(self, s, rows, more):
        nav = []
        if s.page:
            nav.append(self.btn(s, "上一页", f"p{s.page-1}"))
        if more:
            nav.append(self.btn(s, "下一页", f"p{s.page+1}"))
        if nav:
            rows.append(nav)

    async def edit(self, bot, s, notice=""):
        text, markup = self.render(s, notice)
        try:
            await bot.edit_message_text(text=text, chat_id=s.uid, message_id=s.panel,
                                        reply_markup=markup, link_preview_options=NO_PREVIEW)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def callback(self, query, bot):
        self.prune()
        _, token, action = query.data.split(":")
        msg = query.message
        s = self.sessions.get(token)
        if (not s or not msg or msg.chat.type != "private" or
            (query.from_user.id, msg.chat.id, msg.message_id) != (s.uid, s.uid, s.panel)):
            await query.answer("面板已失效，请重新打开。", show_alert=True)
            return
        if action == "close":
            self.sessions.pop(token,None)
            try: deleted=await msg.delete()
            except TelegramError: deleted=False
            if not deleted:
                try: await query.edit_message_text("已关闭商城面板。",reply_markup=None)
                except TelegramError: pass
            await query.answer("已关闭面板" if deleted else "已停止面板操作，消息未删除。")
            return
        orders = s.stage in ("orders", "order", "reslot", "cancel")
        if not await self.allowed(bot, s, catalog=not (action == "orders" or orders and action != "products")):
            self.sessions.pop(token, None)
            await query.answer("群权限已变化，请重新打开。", show_alert=True)
            return
        if self.sessions.get(token) is not s:
            await query.answer("面板已关闭。", show_alert=True)
            return
        if s.stage=="products" and (action=="backcfg" and s.admin or action=="backhome" and not s.admin):
            from .panel import build_panel_view,build_private_home
            self.sessions.pop(token,None)
            if s.admin:
                text,markup=build_panel_view(self.engine,self.engine.get_group_settings(s.group),private=True)
            else:
                text,markup=build_private_home(self.engine,s.uid,bot_username=getattr(bot,"username","") or "")
            await query.answer("已返回上级菜单")
            await query.edit_message_text(text,reply_markup=markup)
            return
        sku = self.store.sku(s.group, s.sku) if s.sku else None
        product = self.store.product(s.group, s.product) if s.product else None
        now = int(time.time())
        spec_actions = {
            "stock": ("stock", "pickup"), "codes": ("code",),
            "bundle": ("bundle",), "slot": ("pickup",),
        }
        prompts = ((action in ("new", "pickup") and s.stage == "products")
                   or (action in ("window","spec") and s.stage == "product" and product)
                   or (action in spec_actions and s.stage == "sku" and sku and sku["kind"] in spec_actions[action]))
        notice = ""
        try:
            s.prompt = None
            if action in INPUTS and not (action == "slot" and not s.admin):
                if not s.admin or not prompts or (action != "pickup" and not self.active(s.group)):
                    raise ShopError("此按钮不可用。")
                await query.answer()
                title, help_text = INPUTS[action]
                message = await msg.reply_text(help_text, reply_markup=ForceReply(input_field_placeholder=title))
                if self.sessions.get(token) is s:
                    s.prompt = (message.message_id, action)
                return
            if action in ("products", "orders"):
                if action == "products" and not (s.admin or self.active(s.group)):
                    raise ShopError("商城暂未开启。")
                s.stage, s.page = action, 0
            elif re.fullmatch(r"p[0-9]{1,5}", action) and s.stage in ("products", "orders"):
                s.page = int(action[1:])
            elif s.admin and action == "remove" and s.stage == "product" and product:
                s.stage = "remove"
            elif s.admin and action == "drop" and s.stage == "remove":
                removed = self.addons.remove_product(s.group, s.product, managed=True)
                s.stage, s.page = "products", 0
                notice = "已下架，历史订单保留。" if removed else "商品已下架。"
            elif re.fullmatch(r"prod[0-9]{1,19}", action) and s.stage in ("products", "sku", "remove"):
                pid = _quantity(action[4:], 1, (1 << 63)-1)
                row = self.store.product(s.group, pid)
                if not row or (not s.admin and not (self.active(s.group) and self.store.visible(row, now))):
                    raise ShopError("商品未上架。")
                s.stage, s.product, s.sku = "product", pid, 0
            elif re.fullmatch(r"sku[0-9]{1,19}", action) and s.stage in ("product", "choose", "confirm"):
                sid = _quantity(action[3:], 1, (1 << 63)-1)
                row = self.store.sku(s.group, sid)
                if not row or row["product_id"] != s.product or not (s.admin or self.store.visible(product, now)):
                    raise ShopError("规格不存在。")
                s.stage, s.sku, s.slot, s.nonce = "sku", sid, 0, ""
            elif not s.admin and action in ("choose", "confirm", "alert", "unalert") and s.stage == "sku" and sku:
                if not self.active(s.group) or not self.store.visible(product, now):
                    raise ShopError("该商品暂未上架。")
                if action in ("alert", "unalert"):
                    self.store.subscribe(s.group, s.uid, s.sku, action == "alert", now)
                    notice = "已订阅一次性到货提醒。" if action == "alert" else "到货提醒已关闭。"
                elif (action == "choose") != (sku["kind"] == "pickup"):
                    raise ShopError("此规格不支持此操作。")
                else:
                    s.stage, s.slot, s.nonce = action, 0, secrets.token_hex(12)
            elif not s.admin and re.fullmatch(r"slot[0-9]{1,19}", action) and s.stage == "choose" and sku:
                slot = _quantity(action[4:], 1, (1 << 63)-1)
                if not any(r["id"] == slot and r["available"] > 0 for r in self.store.slots(s.sku, now)):
                    raise ShopError("该时段已满或结束。")
                s.stage, s.slot = "confirm", slot
            elif not s.admin and action == "claim" and s.stage == "confirm" and sku and self.active(s.group):
                s.order = self.store.claim(s.group, s.uid, s.sku, s.slot, now, s.nonce)
                s.stage = "order"
                notice = "已领取；兑换码会另行私聊发送。" if sku["kind"] == "code" else "订单已提交。"
            elif re.fullmatch(r"order[0-9]{1,19}", action) and s.stage in ("orders", "cancel", "reslot"):
                oid = _quantity(action[5:], 1, (1 << 63)-1)
                if not self.store.order(s.group, oid, None if s.admin else s.uid):
                    raise ShopError("未找到订单。")
                s.stage, s.order = "order", oid
            elif s.admin and action in ("sent", "retry", "resend") and s.stage == "order":
                self.store.update_order(s.group, s.order, s.uid, action, now)
                notice = "已安排原兑换码补发（可能重复收到同一码）。" if action == "resend" else "订单已更新。"
            elif not s.admin and action in ("cancel", "reslot") and s.stage == "order":
                order = self.store.order(s.group, s.order, s.uid)
                if not order or order["state"] != "booked" or order["ends_at"] <= now:
                    raise ShopError("预约不可修改。")
                s.stage = action
            elif not s.admin and action == "cancelok" and s.stage == "cancel":
                self.store.change_pickup(s.group, s.uid, s.order, 0, now)
                s.stage, notice = "order", "已取消预约，旧领取码作废。"
            elif not s.admin and re.fullmatch(r"move[0-9]{1,19}", action) and s.stage == "reslot":
                if not self.active(s.group):
                    raise ShopError("商城暂停期间不能改期，但可取消。")
                slot = _quantity(action[4:], 1, (1 << 63)-1)
                self.store.change_pickup(s.group, s.uid, s.order, slot, now)
                s.stage, notice = "order", "已更改预约，请使用新的领取码。"
            else:
                raise ShopError("按钮已失效，请按当前面板操作。")
        except ShopError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer()
        await self.edit(bot, s, notice)

    async def receive(self, update, context):
        msg, user = update.message, update.effective_user
        reply = getattr(msg, "reply_to_message", None)
        if not msg or msg.chat.type != "private" or not user or not reply:
            return False
        self.prune()
        s = next((item for item in self.sessions.values() if item.uid == user.id and item.prompt
                  and item.prompt[0] == reply.message_id and item.admin), None)
        if not s:
            return False
        pending = s.prompt
        if not await self.allowed(context.bot, s) or (pending[1] != "pickup" and not self.active(s.group)):
            self.sessions.pop(s.token, None)
            await msg.reply_text("管理权限或功能状态已变更。")
            return True
        if self.sessions.get(s.token) is not s or s.prompt != pending:
            return True
        action, now = pending[1], int(time.time())
        raw = (msg.text or "").strip()
        fields = [x.strip() for x in raw.split("|")]
        notice = {
            "new": "商品已创建，群成员暂时看不到。添加兑换规格且处于上架时段后会显示。",
            "window": "商品时间和限购设置已保存。",
            "spec": "兑换规格已新增。",
            "stock": "库存已更新。",
            "bundle": "礼包组合已保存。",
            "slot": "领取时段已新增。",
        }.get(action, "已保存。")
        try:
            if not raw or len(raw) > 4096:
                raise ShopError("请输入有效文本。")
            if action == "new" and s.stage == "products":
                name = " ".join(raw.split())
                if not 1 <= len(name) <= 70:
                    raise ShopError("请输入 1–70 字的商品名称。")
                pid = self.addons.add_product(s.group, name, "免费兑换", "")
                if not pid:
                    raise ShopError("本群最多 50 件商品。")
                s.product, s.stage = pid, "product"
            elif action == "window" and s.stage == "product" and len(fields) == 3:
                self.store.configure_product(s.group, s.product, _timestamp(fields[0], optional=True),
                                             _timestamp(fields[1], optional=True), _quantity(fields[2], 1, 100))
            elif action == "spec" and s.stage == "product" and len(fields) == 3:
                label, kind, stock = fields
                kind = {v: k for k,v in KIND_LABELS.items()}.get(kind, kind)
                s.sku = self.store.create_sku(s.group, s.product, " ".join(label.split()), kind,
                                              _quantity(stock, 0, MAX_STOCK))
                s.stage = "sku"
            elif action == "stock" and s.stage == "sku":
                self.store.set_stock(s.group, s.sku, _quantity(raw, 0, MAX_STOCK), now)
            elif action == "codes" and s.stage == "sku":
                count = self.store.import_codes(s.group, s.sku, [x.strip() for x in raw.splitlines() if x.strip()], now)
                notice = f"已导入 {count} 个新码，重复项已跳过。"
            elif action == "bundle" and s.stage == "sku":
                parts = {}
                for part in re.split(r"[,，]", raw):
                    match = re.fullmatch(r" *([0-9]{1,19}) *[×xX*] *([0-9]{1,2}) *", part)
                    if not match:
                        raise ShopError("礼包格式示例：3×2，9×1。")
                    sid, qty = _quantity(match[1], 1, (1<<63)-1), _quantity(match[2], 1, 99)
                    if sid in parts:
                        raise ShopError("同一规格只能填写一次。")
                    parts[sid] = qty
                self.store.set_bundle(s.group, s.sku, parts, now)
            elif action == "slot" and s.stage == "sku" and len(fields) == 4:
                self.store.add_slot(s.group, s.sku, _timestamp(fields[0]), _timestamp(fields[1]),
                                     fields[3], _quantity(fields[2], 1, 999), now)
            elif action == "pickup" and s.stage == "products" and re.fullmatch(r"[A-Fa-f0-9]{16}", raw):
                s.order = self.store.verify_pickup(s.group, s.uid, raw, now)
                s.stage, notice = "order", "已核销，旧领取码不能再次使用。"
            else:
                raise ShopError("请按原提示的格式回复。")
        except ShopError as exc:
            await msg.reply_text(str(exc))
            return True
        s.prompt = None
        if action in ("spec", "window"):
            product = self.store.product(s.group, s.product)
            visible = self.store.visible(product, now) and (
                product["url"] or self.store.skus(s.group, s.product)
            )
            notice += "群成员目前可在商城看到此商品。" if visible else "群成员目前还看不到此商品。"
        if action in ("codes", "pickup"):
            try:
                await msg.delete()
            except TelegramError:
                notice += " 原私聊输入未能自动删除，可手动删除。"
        await self.edit(context.bot, s, notice)
        # A receipt must not quote the input, especially after deleting codes.
        await msg.reply_text(f"✅ {notice}", do_quote=False)
        return True


async def shop_start(update, context):
    msg, user = update.message, update.effective_user
    if not msg or msg.chat.type != "private" or not user or user.is_bot:
        return False
    args = context.args or []
    match = START.fullmatch(args[0]) if len(args) == 1 else None
    if not match:
        return False
    raw, target = match.groups()
    try:
        cid = _quantity(raw[1:], 1, (1 << 63)-1) * (-1 if raw.startswith("n") else 1)
        if target not in ("a", "o"):
            target = str(_quantity(target, 0, (1 << 63)-1))
    except ShopError:
        await msg.reply_text("商城链接格式无效。")
        return True
    community = context.application.bot_data["community"]
    await community.shop_panel.open(msg, context.bot, cid, user.id, target)
    return True


async def handle_shop_callback(update, context):
    await context.application.bot_data["community"].shop_panel.callback(update.callback_query, context.bot)


async def tick_shop(engine, bot, now):
    store = engine.storage.addons.shop
    store.recover_jobs(now)
    for job in store.next_jobs(now):
        if group_held(engine, job["chat_id"]):
            continue
        if not store.start_job(job["id"], now):
            continue
        if job["kind"] == "restock":
            if not group_ready(engine, job["chat_id"]) or not store.enabled(job["chat_id"]) or not _flag(engine, job["chat_id"]):
                store.defer_restock(job, now)
                continue
            try:
                member = await bot.get_chat_member(job["chat_id"], job["user_id"])
            except TelegramError as exc:
                store.finish_job(job, "failed", now, type(exc).__name__)
                continue
            if group_held(engine, job["chat_id"]):
                store.defer_restock(job, now)
                continue
            if not _is_member(member):
                store.finish_job(job, "cancelled", now)
                continue
        text = store.content_for_job(job, now)
        if not text:
            store.finish_job(job, "cancelled", now)
            continue
        try:
            await bot.send_message(job["user_id"], text, link_preview_options=NO_PREVIEW, protect_content=True)
        except RetryAfter as exc:
            delay = exc.retry_after
            seconds = int(delay.total_seconds() if hasattr(delay, "total_seconds") else delay)
            store.retry_after(job, now, seconds + 1)
            break
        except TelegramError as exc:
            # Telegram may have accepted a send despite a transient error. Never assign another code.
            store.finish_job(job, "failed", now, type(exc).__name__)
        else:
            store.finish_job(job, "sent", now)
