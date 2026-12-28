"""Optional free raffles and a shop with external links or free fulfillment."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from html import escape
import json
import logging
import time
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError

from .module_roles import message_allowed
from .job_panel import RaffleJobs
from .shop_panel import ShopPanel, _flag, shop_link, tick_shop

from .group_migration import group_held, migration_io

logger = logging.getLogger("adkiller")
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
MAX_ID = 2**63 - 1


def _int(value: str, maximum: int = MAX_ID) -> int | None:
    if not (value.isascii() and value.isdecimal() and len(value) <= 19):
        return None
    number = int(value)
    return number if 1 <= number <= maximum else None


def _content(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if value and len(value) <= limit else ""


def _shop_url(value: str) -> bool:
    if not 1 <= len(value) <= 512 or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value):
        return False
    try:
        url = urlsplit(value)
        return (
            url.scheme == "https" and bool(url.hostname and "." in url.hostname)
            and url.username is None and url.password is None and url.port in (None, 443)
        )
    except ValueError:
        return False


def _group(update, context):
    msg = update.effective_message
    engine = context.application.bot_data["engine"]
    if (
        not msg or update.edited_message or msg.chat.type not in ("group", "supergroup")
        or not engine.is_group_allowed(msg.chat.id) or not engine.storage.has_group(msg.chat.id)
    ):
        return None, engine
    return msg, engine


def _accept(engine, msg) -> None:
    engine.mark_command_handled(msg.chat.id, msg.message_id)


def _catalog(store, chat_id: int, page: int, *, username=None, expanded=False):
    products = store.shop.public_products(chat_id, int(time.time()), (page - 1) * 10)
    if not expanded:
        # Keep old catalogs independent of pilot enrollment, but never expose an internal-only draft.
        products = store.legacy_products(chat_id, (page - 1) * 10)
    if not products:
        return "🛒 暂无商品。" if page == 1 else "🛒 这一页没有商品。", None
    lines = [f"🛒 群商城 · 第 {page} 页",
             ("可在 Bot 私聊免费兑换，外部商品仍由店铺销售。" if expanded
              else "仅展示商品，购买在外部店铺完成。"), ""]
    buttons = []
    for item in products[:10]:
        lines.append(f"#{item['id']} {item['name']}｜{item['price']}")
        row = []
        if item["url"]:
            row.append(InlineKeyboardButton(f"购买 · {item['name'][:26]}", url=item["url"]))
        detail_url = shop_link(username, chat_id, item["id"]) if expanded else None
        if detail_url and store.shop.skus(chat_id, item["id"]):
            row.append(InlineKeyboardButton(f"兑换 · {item['name'][:22]}", url=detail_url))
        if row:
            buttons.append(row)
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("上一页", callback_data=f"shop:page:{page-1}"))
    if len(products) > 10:
        nav.append(InlineKeyboardButton("下一页", callback_data=f"shop:page:{page+1}"))
    if nav:
        buttons.append(nav)
    order_url = shop_link(username, chat_id, "o") if expanded else None
    if order_url:
        buttons.append([InlineKeyboardButton("我的订单 · 私聊", url=order_url)])
    lines.extend(["", "用 /shop 商品编号 查看详情和图片。"])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def cmd_shop(update, context) -> None:
    msg, engine = _group(update, context)
    if not msg:
        return
    store = engine.storage.addons
    if not store.enabled(msg.chat.id, "shop"):
        return
    args = context.args or []
    product_id = _int(args[0]) if len(args) == 1 else None
    if args and product_id is None:
        return  # arbitrary text after the command must not bypass moderation
    _accept(engine, msg)
    service = context.application.bot_data["community"]
    if not service.allow_shop_post(msg.chat.id, detail=product_id is not None):
        return
    expanded = _flag(engine, msg.chat.id)
    username = getattr(context.bot, "username", None)
    if product_id is None:
        text, keyboard = _catalog(store, msg.chat.id, 1, username=username, expanded=expanded)
        await msg.reply_text(text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
        return
    item = store.shop.product(msg.chat.id, product_id)
    if not item or not store.shop.visible(item, int(time.time())) or (not expanded and not item["url"]):
        await msg.reply_text("该商品不存在或已下架。")
        return
    text = f"🛒 {item['name']}\n价格：{item['price']}"
    buttons = []
    if item["url"]:
        text += "\n购买在外部店铺完成。"
        buttons.append([InlineKeyboardButton("前往外部店铺", url=item["url"])])
    detail_url = shop_link(username, msg.chat.id, item["id"]) if expanded else None
    if detail_url and store.shop.skus(msg.chat.id, item["id"]):
        buttons.append([InlineKeyboardButton("私聊查看规格和兑换", url=detail_url)])
    if not buttons:
        await msg.reply_text("该商品正在准备中。")
        return
    keyboard = InlineKeyboardMarkup(buttons)
    if item["photo"]:
        try:
            await msg.reply_photo(item["photo"], caption=text, reply_markup=keyboard)
            return
        except BadRequest:
            pass  # A stale photo file ID should not hide the item.
    await msg.reply_text(text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)


async def cmd_shopadmin(update, context) -> None:
    msg, engine = _group(update, context)
    if not msg or not await engine.check_message_admin_perm(context.bot, msg, require_restrict=True):
        return
    if not await message_allowed(engine, context.bot, msg, "shop", require_restrict=True):
        return
    _accept(engine, msg)
    store = engine.storage.addons
    args = context.args or []
    if not store.enabled(msg.chat.id, "shop"):
        await msg.reply_text("群商城未开启。请先在 /config 开启。")
        return
    if len(args) == 2 and args[0] == "remove":
        product_id = _int(args[1])
        if product_id and store.shop.managed(msg.chat.id, product_id):
            await msg.reply_text("兑换商品请在 /config 商城管理的私聊规格面板下架。")
            return
        removed = product_id and store.remove_product(msg.chat.id, product_id)
        await msg.reply_text("已下架（已发出的旧商城消息不会自动更新）。" if removed else "没有找到本群的该商品。")
        return
    if args[:1] == ["add"]:
        fields = [part.strip() for part in " ".join(args[1:]).split("|")]
        if len(fields) == 3:
            name, price, url = fields
            name, price = _content(name, 70), _content(price, 32)
            if name and price and _shop_url(url):
                images = getattr(getattr(msg, "reply_to_message", None), "photo", None)
                product_id = store.add_product(msg.chat.id, name, price, url, images[-1].file_id if images else "")
                await msg.reply_text(f"商品 #{product_id} 已上架。" if product_id else "本群最多上架 50 件商品。")
                return
    await msg.reply_text(
        "用法：/shopadmin add 名称 | 价格 | https://店铺链接\n"
        "可回复一张商品照片再发送上架指令。下架：/shopadmin remove 商品编号。"
    )


def _result_text(row) -> str:
    title = f"🎁 {escape(row['title'] or '免费抽奖')} #{row['id']} · {escape(row['prize'])}"
    winners = json.loads(row["winners"])
    if row["status"] == "cancelled":
        return f"{title}\n本次活动已取消。"
    elif winners:
        mentions = "\n".join(
            f'{n}. <a href="tg://user?id={int(uid)}">{escape(name)}</a>'
            for n, (uid, name) in enumerate(winners, 1)
        )
        return (
            f"{title}\n已开奖（{row['entrant_count']} 人报名）\n{mentions}\n"
            "每位中奖者 1 份，请联系群管理员领取。"
        )
    else:
        return f"{title}\n已结束，无人报名。"


class CommunityService:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.storage.addons
        self.store.can_finish_raffle = lambda cid: not group_held(self.engine, cid)
        self.jobs = RaffleJobs(engine)
        self.shop_panel = ShopPanel(engine)
        self.store.shop.can_notify = lambda chat_id: self.engine.is_group_allowed(chat_id) and _flag(self.engine, chat_id)
        self._workers: list[asyncio.Task] = []
        self._publishing = asyncio.Lock()
        self._shop_posts: dict[tuple[int, bool], float] = {}

    def allow_shop_post(self, chat_id: int, *, detail: bool = False) -> bool:
        now = time.monotonic()
        key = (chat_id, detail)
        if self._shop_posts.get(key, float("-inf")) + (6 if detail else 20) > now:
            return False
        if len(self._shop_posts) >= 2048:
            oldest = min(self._shop_posts, key=self._shop_posts.__getitem__)
            self._shop_posts.pop(oldest)
        self._shop_posts[key] = now
        return True

    def start(self, bot) -> None:
        if self._workers:
            return
        self._workers = [
            asyncio.create_task(self._run(bot, self._raffle_tick, "抽奖")),
            asyncio.create_task(self._run(bot, self._shop_tick, "商城")),
        ]

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _run(self, bot, tick, label) -> None:
        while True:
            try:
                await tick(bot)
            except Exception:
                logger.exception("%s后台任务出现错误", label)
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,0,"worker",resource=2 if label=="抽奖" else 3)
            else:
                from .ops_alerts import recover as recover_incident
                recover_incident(self.engine,0,"worker",resource=2 if label=="抽奖" else 3)
            await asyncio.sleep(10)

    async def _shop_tick(self, bot) -> None:
        await tick_shop(self.engine, bot, int(time.time()))

    async def publish_card(self, bot, raffle_id: int) -> bool:
        async with self._publishing:
            row = self.store.raffle(raffle_id)
            if (not row or row["status"] != "open" or row["closes_at"] <= int(time.time())
                    or group_held(self.engine, row["chat_id"])):
                return False
            if row["message_id"]:
                return True
            zone = timezone(timedelta(minutes=row["timezone_minutes"]))
            closes = datetime.fromtimestamp(row["closes_at"], zone).isoformat(sep=" ", timespec="seconds")
            title = row["title"] or "免费抽奖"
            quantity = row["prize_quantity"] or row["winner_count"]
            text = (
                f"🎁 {title} #{row['id']}\n奖品：{row['prize']}（共 {quantity} 份）\n"
                f"中奖名额：{row['winner_count']}，每人 1 份\n截止：{closes}\n"
                "点按钮报名，每人一次。不用付款或购买。到期后本卡公布结果，奖品由群管理员发放。"
            )
            if self.jobs.track_card(row["chat_id"], raffle_id):
                text += "\n中奖后 Bot 会尝试私聊通知，仍以群内结果为准。"
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("免费报名", callback_data=f"raffle:join:{raffle_id}")]]
            )
            try:
                sent = await bot.send_message(
                    row["chat_id"], text, reply_markup=keyboard, message_thread_id=row["thread_id"],
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramError as exc:
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,row["chat_id"],"raffle_card",
                    resource=raffle_id,reason="failed" if isinstance(exc,(BadRequest,Forbidden)) else "unknown")
                raise
            self.store.attach_card(raffle_id, sent.message_id)
            from .ops_alerts import recover as recover_incident
            recover_incident(self.engine,row["chat_id"],"raffle_card",resource=raffle_id)
            return True

    async def tick(self, bot, now: int | None = None) -> None:
        """Run both queues once with a shared clock (manual check or integration tests)."""
        now = int(time.time()) if now is None else now
        await asyncio.gather(self._raffle_tick(bot, now), tick_shop(self.engine, bot, now))

    async def _raffle_tick(self, bot, now: int | None = None) -> None:
        now = int(time.time()) if now is None else now
        self.store.finish_due(now)
        for row in self.store.unpublished(now):
            if group_held(self.engine, row["chat_id"]):
                continue
            if not row["message_id"] or not self.engine.is_group_allowed(row["chat_id"]):
                self.jobs.public_result(row["id"], "failed")
                self.store.mark_announced(row["id"])
                continue
            with migration_io(self.engine, row["chat_id"]):
                text = _result_text(row)
                status = "sent"
                try:
                    await bot.edit_message_text(
                        text=text, chat_id=row["chat_id"], message_id=row["message_id"],
                        parse_mode=ParseMode.HTML, reply_markup=None, link_preview_options=NO_PREVIEW,
                    )
                except Forbidden:
                    from .ops_alerts import report as report_incident
                    await report_incident(self.engine,bot,row["chat_id"],"raffle_result",resource=row["id"],reason="permission")
                    self.jobs.public_result(row["id"], "failed")
                    self.store.mark_announced(row["id"])
                    continue
                except BadRequest as exc:
                    error = str(exc).lower()
                    if "message is not modified" in error:
                        pass  # Retry after a restart; the result is already visible.
                    elif "message to edit not found" in error or "message can't be edited" in error:
                        # Do not repeatedly send fresh messages if the group deleted its card.
                        logger.warning("抽奖 %s 的原卡片不可编辑，结果仍保存在数据库", row["id"])
                        status = "failed"
                        from .ops_alerts import report as report_incident
                        await report_incident(self.engine,bot,row["chat_id"],"raffle_result",resource=row["id"])
                    else:
                        from .ops_alerts import report as report_incident
                        await report_incident(self.engine,bot,row["chat_id"],"raffle_result",resource=row["id"],reason="retry")
                        logger.warning("抽奖 %s 公布失败（%s）", row["id"], type(exc).__name__)
                        continue
                except TelegramError:
                    from .ops_alerts import report as report_incident
                    await report_incident(self.engine,bot,row["chat_id"],"raffle_result",resource=row["id"],reason="retry")
                    continue
                if status=="sent":
                    from .ops_alerts import recover as recover_incident
                    recover_incident(self.engine,row["chat_id"],"raffle_result",resource=row["id"])
                self.jobs.public_result(row["id"], status)
                self.store.mark_announced(row["id"])
        await self.jobs.tick(bot, now)


async def cmd_raffle(update, context) -> None:
    msg, engine = _group(update, context)
    if not msg:
        return
    store = engine.storage.addons
    args = context.args or []
    enabled = store.enabled(msg.chat.id, "raffle")
    if not args:
        if not enabled:
            return
        _accept(engine, msg)
        active = store.active_raffle(msg.chat.id)
        if active and active["message_id"] and active["closes_at"] > time.time():
            await msg.reply_text("请在本群正在进行的抽奖卡片上点击「免费报名」。")
        elif await engine.check_message_admin_perm(context.bot, msg, require_restrict=True):
            await msg.reply_text("创建：/raffle create 奖品 | 分钟 | 中奖人数\n取消：/raffle cancel\n查结果：/raffle result 编号")
        return
    if not await engine.check_message_admin_perm(context.bot, msg, require_restrict=True):
        return
    if not await message_allowed(engine, context.bot, msg, "raffle", require_restrict=True):
        return
    _accept(engine, msg)
    if len(args) == 2 and args[0] == "result":
        raffle_id = _int(args[1])
        row = store.raffle(raffle_id) if raffle_id else None
        if row and row["chat_id"] == msg.chat.id and row["status"] != "open":
            await msg.reply_text(_result_text(row), parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
        else:
            await msg.reply_text("未找到本群已结束的该场抽奖。")
        return
    if not enabled:
        await msg.reply_text("免费抽奖未开启。请先在 /config 开启。")
        return
    now = int(time.time())
    store.finish_due(now)
    if args == ["cancel"]:
        cancelled = store.cancel_open(msg.chat.id, now)
        await msg.reply_text("已取消，原卡片会更新。" if cancelled else "没有可以取消的抽奖。")
        return
    if args[:1] != ["create"]:
        return
    fields = [part.strip() for part in " ".join(args[1:]).split("|")]
    if len(fields) == 3:
        prize = _content(fields[0], 120)
        minutes, count = _int(fields[1], 10080), _int(fields[2], 10)
        if prize and minutes and count:
            raffle_id = store.create_raffle(
                msg.chat.id, getattr(msg, "message_thread_id", None), prize,
                ((now + 59) // 60 + minutes) * 60, count,
            )
            if raffle_id is None:
                await msg.reply_text("本群已有一场抽奖。请先等它开奖或取消。")
                return
            service = context.application.bot_data["community"]
            try:
                published = await service.publish_card(context.bot, raffle_id)
            except TelegramError:
                published = False
            if not published:
                store.cancel_open(msg.chat.id, int(time.time()), raffle_id=raffle_id)
                await msg.reply_text("未确认抽奖卡片发出，活动已关闭。请检查群权限后重试。")
            return
    await msg.reply_text("用法：/raffle create 奖品 | 分钟（1–10080） | 中奖人数（1–10）")


async def handle_community_callback(update, context) -> None:
    query = update.callback_query
    msg = query.message
    engine = context.application.bot_data["engine"]
    if (
        not msg or msg.chat.type not in ("group", "supergroup")
        or not engine.is_group_allowed(msg.chat.id) or not engine.storage.has_group(msg.chat.id)
    ):
        await query.answer("此活动不可用。", show_alert=True)
        return
    store = engine.storage.addons
    prefix, _, sid = query.data.split(":")
    if prefix == "shop":
        page = _int(sid, 5)
        if not page or not store.enabled(msg.chat.id, "shop"):
            await query.answer("商城未开启或页面不可用。", show_alert=True)
            return
        text, markup = _catalog(store, msg.chat.id, page, username=getattr(context.bot, "username", None),
                                expanded=_flag(engine, msg.chat.id))
        await query.answer()
        try:
            await query.edit_message_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        return
    raffle_id = _int(sid)
    if not raffle_id or not store.enabled(msg.chat.id, "raffle") or query.from_user.is_bot:
        await query.answer("这场抽奖已关闭。", show_alert=True)
        return
    row = store.raffle(raffle_id)
    if not row or row["chat_id"] != msg.chat.id or row["message_id"] != msg.message_id or row["status"] != "open":
        await query.answer("这场抽奖已关闭。", show_alert=True)
        return
    try:
        member = await context.bot.get_chat_member(msg.chat.id, query.from_user.id)
    except TelegramError:
        await query.answer("暂时无法核验群成员身份，请稍后重试。", show_alert=True)
        return
    if member.status not in ("creator", "administrator", "member") and not (
        member.status == "restricted" and getattr(member, "is_member", False)
    ):
        await query.answer("仅本群成员可报名。", show_alert=True)
        return
    result = store.enter(
        raffle_id, msg.chat.id, msg.message_id, query.from_user.id,
        _content(query.from_user.full_name, 80) or "群成员", int(time.time()),
    )
    await query.answer(
        {"joined": "报名成功！", "duplicate": "你已经报名过了。", "closed": "这场抽奖已关闭。"}[result],
        show_alert=(result == "closed"),
    )
