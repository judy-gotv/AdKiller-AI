"""Per-group audit delivery preferences and admin-reviewed ban appeals."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

APPEAL_PATTERN = r"^appeal:(?:apply|allow|deny):[0-9a-f]{16}$"
MAX_AGE = 30 * 86400
MIN_REMINDER_MINUTES = 15
MAX_REMINDER_MINUTES = 7 * 1440
MIN_COOLDOWN_MINUTES = 5
MAX_COOLDOWN_MINUTES = 1440
from .module_roles import module_allowed
from .group_migration import unheld_sql

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppealRoute:
    primary_id: int | None = None
    backup_id: int | None = None
    reminder_minutes: int = 0
    cooldown_minutes: int = 10
    reminder_since: int = 0

    @property
    def explicit(self) -> bool:
        return bool(self.primary_id or self.backup_id)


@dataclass(frozen=True)
class Delivery:
    state: str
    recipient: int | None = None

    @property
    def ok(self) -> bool:
        return self.state == "sent"


def can_retry_notice(case) -> bool:
    return (not case["notified"] and case["notice_state"] in {"unattempted", "failed"}
            and case["reminder_state"] in {"unattempted", "failed", "excluded"})


def delivery_label(case, *, admin: bool = False, now: int | None = None) -> str:
    now = int(time.time()) if now is None else now
    status = case["notice_state"]
    if case["notified"]:
        status = "sent"
    elif status == "sending" and case["busy_until"] <= now:
        status = "uncertain"
    labels = {"unattempted": "尚未通知", "failed": "通知未成功", "sent": "已发送（不代表已阅读）",
              "sending": "通知发送中", "uncertain": "投递状态未确认，仍可在工作台处理"}
    text = labels.get(status, "投递状态未确认")
    if admin and case["notified_to"] and status == "sent":
        text += f" · 管理员 ID {case['notified_to']}"
    if admin:
        rem = case["reminder_state"]
        if rem != "unattempted":
            text += "\n提醒：" + {
                "sending": "投递中或中断待核对（不自动重复发送）",
                "sent": "已发送（不代表已阅读）",
                "failed": "未送达，不自动重复发送",
                "uncertain": "投递状态未确认，不自动重复发送",
                "excluded": "开启提醒前已提交，不自动补发",
            }.get(rem, "状态待核对")
            if rem == "sent" and case["reminded_to"]:
                text += f" · 管理员 ID {case['reminded_to']}"
    elif case["reminder_state"] == "sent":
        text += "；未处理提醒已发送"
    elif case["reminder_state"] in {"sending", "uncertain"}:
        text += "；未处理提醒投递中或状态待核实"
    return text


class ModerationStore:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS moderation_options (
                chat_id INTEGER NOT NULL, option TEXT NOT NULL, enabled INTEGER NOT NULL,
                PRIMARY KEY (chat_id, option)
            );
            CREATE TABLE IF NOT EXISTS ban_appeals (
                token TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL, display_name TEXT NOT NULL, reason TEXT NOT NULL,
                created_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'new',
                notified INTEGER NOT NULL DEFAULT 0, busy_until INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS appeal_routes (
                chat_id INTEGER PRIMARY KEY, primary_id INTEGER, backup_id INTEGER,
                reminder_minutes INTEGER NOT NULL DEFAULT 0, cooldown_minutes INTEGER NOT NULL DEFAULT 10,
                reminder_since INTEGER NOT NULL DEFAULT 0, last_reminder_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS ban_appeals_actor
                ON ban_appeals (chat_id, user_id, created_at);
            CREATE INDEX IF NOT EXISTS ban_appeals_user
                ON ban_appeals (user_id, created_at);
        """)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(ban_appeals)")}
        with conn:
            for name, spec in {
                "applied_at": "INTEGER NOT NULL DEFAULT 0",
                "notice_state": "TEXT NOT NULL DEFAULT 'unattempted'",
                "notified_to": "INTEGER",
                "notified_at": "INTEGER NOT NULL DEFAULT 0",
                "reminder_state": "TEXT NOT NULL DEFAULT 'unattempted'",
                "reminded_at": "INTEGER NOT NULL DEFAULT 0",
                "reminded_to": "INTEGER",
            }.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE ban_appeals ADD COLUMN {name} {spec}")
            conn.execute("UPDATE ban_appeals SET notice_state='sent' WHERE notified<>0 AND notice_state='unattempted'")
            # A crashed in-flight send cannot safely be repeated as though it never happened.
            conn.execute("UPDATE ban_appeals SET notice_state='uncertain',busy_until=0 WHERE notice_state='sending'")
            conn.execute("UPDATE ban_appeals SET reminder_state='uncertain' WHERE reminder_state='sending'")

    def route(self, cid: int) -> AppealRoute:
        row = self.conn.execute("SELECT * FROM appeal_routes WHERE chat_id=?", (cid,)).fetchone()
        return AppealRoute(*(row[k] for k in ("primary_id", "backup_id", "reminder_minutes", "cooldown_minutes",
                                              "reminder_since"))) if row else AppealRoute()

    def set_route(self, cid: int, route: AppealRoute) -> None:
        if route.primary_id is not None and (route.primary_id <= 0 or route.primary_id == route.backup_id):
            raise ValueError("invalid primary")
        if route.backup_id is not None and route.backup_id <= 0:
            raise ValueError("invalid backup")
        if route.reminder_minutes and not MIN_REMINDER_MINUTES <= route.reminder_minutes <= MAX_REMINDER_MINUTES:
            raise ValueError("invalid reminder")
        if not MIN_COOLDOWN_MINUTES <= route.cooldown_minutes <= MAX_COOLDOWN_MINUTES:
            raise ValueError("invalid cooldown")
        previous = self.route(cid)
        with self.conn:
            if route.reminder_minutes and not previous.reminder_minutes:
                self._exclude_old_reminders(cid)
            self.conn.execute("""INSERT INTO appeal_routes
                (chat_id,primary_id,backup_id,reminder_minutes,cooldown_minutes,reminder_since)
                VALUES (?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                primary_id=excluded.primary_id,backup_id=excluded.backup_id,
                reminder_minutes=excluded.reminder_minutes,cooldown_minutes=excluded.cooldown_minutes,
                reminder_since=excluded.reminder_since""",
                (cid, route.primary_id, route.backup_id, route.reminder_minutes,
                 route.cooldown_minutes, route.reminder_since))

    def _exclude_old_reminders(self, cid: int) -> None:
        # Existing pending cases remain available for manual review, but never replay
        # them when enabling reminders, including cases submitted in this same second.
        self.conn.execute("""UPDATE ban_appeals SET reminder_state='excluded'
            WHERE chat_id=? AND state='pending' AND reminder_state='unattempted'""", (cid,))

    def pending_reminders(self, now: int, allowed_groups=()):
        allowed_groups = tuple(allowed_groups)
        allow_sql = " AND a.chat_id IN (" + ",".join("?" for _ in allowed_groups) + ")" if allowed_groups else ""
        return self.conn.execute("""SELECT a.* FROM ban_appeals a
            JOIN group_settings g ON g.chat_id=a.chat_id
            JOIN appeal_routes r ON r.chat_id=a.chat_id
            JOIN moderation_options o ON o.chat_id=a.chat_id AND o.option='appeal' AND o.enabled=1
            WHERE a.state='pending' AND a.created_at>=? AND a.applied_at>0
            AND a.applied_at>=r.reminder_since AND a.reminder_state='unattempted'
            AND a.busy_until<=? AND r.reminder_minutes>0
            AND a.applied_at+r.reminder_minutes*60<=?
            AND r.last_reminder_at+r.cooldown_minutes*60<=?
            """ + allow_sql + unheld_sql(self.conn, "a.chat_id") + " ORDER BY a.applied_at,a.token LIMIT 50",
            (now-MAX_AGE, now, now, now,*allowed_groups)).fetchall()

    def claim_reminder(self, token: str, cid: int, now: int) -> bool:
        with self.conn:
            result = self.conn.execute("""UPDATE ban_appeals SET reminder_state='sending',reminded_at=?
                WHERE token=? AND chat_id=? AND state='pending' AND created_at>=? AND applied_at>0
                AND reminder_state='unattempted' AND busy_until<=?
                AND EXISTS (SELECT 1 FROM appeal_routes r JOIN moderation_options o ON
                    o.chat_id=r.chat_id AND o.option='appeal' AND o.enabled=1 WHERE r.chat_id=?
                    AND r.reminder_minutes>0 AND ban_appeals.applied_at>=r.reminder_since
                    AND ban_appeals.applied_at+r.reminder_minutes*60<=?
                    AND r.last_reminder_at+r.cooldown_minutes*60<=?)""",
                (now, token, cid, now-MAX_AGE, now, cid, now, now))
            if result.rowcount != 1:
                return False
            self.conn.execute("UPDATE appeal_routes SET last_reminder_at=? WHERE chat_id=?", (now, cid))
            return True

    def finish_reminder(self, token: str, delivery: Delivery) -> None:
        with self.conn:
            self.conn.execute("""UPDATE ban_appeals SET reminder_state=?,reminded_to=?
                WHERE token=? AND reminder_state='sending'""",
                (delivery.state, delivery.recipient, token))

    def enabled(self, chat_id: int, option: str) -> bool:
        row = self.conn.execute(
            "SELECT enabled FROM moderation_options WHERE chat_id=? AND option=?", (chat_id, option)
        ).fetchone()
        return bool(row["enabled"]) if row else option == "dm_log"

    def set_enabled(self, chat_id: int, option: str, enabled: bool) -> None:
        was_enabled = self.enabled(chat_id, option)
        with self.conn:
            self.conn.execute(
                """INSERT INTO moderation_options (chat_id, option, enabled) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, option) DO UPDATE SET enabled=excluded.enabled""",
                (chat_id, option, int(enabled)),
            )
            if option == "appeal" and enabled and not was_enabled and self.route(chat_id).reminder_minutes:
                self._exclude_old_reminders(chat_id)
                self.conn.execute("UPDATE appeal_routes SET reminder_since=? WHERE chat_id=? AND reminder_minutes>0",
                                  (int(time.time()),chat_id))

    def invalidate(self, chat_id: int, uid: int) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE ban_appeals SET state='closed', busy_until=0
                   WHERE chat_id=? AND user_id=? AND state IN ('new', 'pending')""", (chat_id, uid),
            )

    def record(self, chat_id: int, uid: int, title: str, name: str, reason: str, now: int) -> str:
        token = secrets.token_hex(8)
        with self.conn:
            self.conn.execute(
                """UPDATE ban_appeals SET state='closed', busy_until=0
                   WHERE chat_id=? AND user_id=? AND state IN ('new', 'pending')""", (chat_id, uid),
            )
            self.conn.execute(
                """INSERT INTO ban_appeals
                   (token, chat_id, user_id, chat_title, display_name, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""", (token, chat_id, uid, title[:100], name[:100], reason[:300], now),
            )
            self.conn.execute("DELETE FROM ban_appeals WHERE created_at < ?", (now - MAX_AGE,))
        return token

    def case(self, token: str, now: int):
        return self.conn.execute(
            "SELECT * FROM ban_appeals WHERE token=? AND created_at>=?", (token, now - MAX_AGE)
        ).fetchone()

    def for_user(self, uid: int, now: int):
        return self.conn.execute(
            """SELECT * FROM ban_appeals WHERE user_id=? AND created_at>=? AND state<>'closed'
               ORDER BY created_at DESC, rowid DESC LIMIT 10""", (uid, now - MAX_AGE),
        ).fetchall()

    def acquire(self, token: str, state: str, now: int, *, notify: bool = False) -> bool:
        clause = """ AND notified=0 AND notice_state IN ('unattempted','failed')
            AND reminder_state IN ('unattempted','failed','excluded')
            AND (notice_state<>'failed' OR notified_at<=? OR NOT EXISTS
                (SELECT 1 FROM appeal_routes r WHERE r.chat_id=ban_appeals.chat_id
                 AND (r.primary_id IS NOT NULL OR r.backup_id IS NOT NULL)))""" if notify else ""
        assignment = ", notice_state='sending'" if notify else ""
        parameters = (now + 90, token, state, now, now-60) if notify else (now + 90, token, state, now)
        with self.conn:
            result = self.conn.execute(
                f"UPDATE ban_appeals SET busy_until=?{assignment} WHERE token=? AND state=? AND busy_until<=?" + clause,
                parameters,
            )
            return result.rowcount == 1

    def queue(self, token: str, now: int | None = None) -> None:
        with self.conn:
            self.conn.execute("""UPDATE ban_appeals SET state='pending',applied_at=?
                WHERE token=? AND state='new'""", (int(time.time()) if now is None else now, token))

    def end_notify(self, token: str, delivery: Delivery, now: int) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE ban_appeals SET notified=?,notice_state=?,notified_to=?,notified_at=?,busy_until=0
                WHERE token=? AND state='pending' AND notice_state='sending'""",
                (delivery.ok,delivery.state,delivery.recipient,now,token)
            )

    def decide(self, token: str, status: str | None) -> bool:
        with self.conn:
            result = self.conn.execute(
                """UPDATE ban_appeals SET state=COALESCE(?, state), busy_until=0
                   WHERE token=? AND state='pending'""", (status, token),
            )
            return result.rowcount == 1


def eligible(admin) -> bool:
    user = getattr(admin, "user", None)
    return bool(user and not getattr(user, "is_bot", False) and (
        admin.status == "creator" or (admin.status == "administrator" and getattr(admin, "can_restrict_members", False))
    ))


async def find_admin(bot, chat_id: int, text: str):
    """Resolve only the current group's admin roster; do not look up arbitrary people."""
    value = text.strip()
    by_id = bool(re.fullmatch(r"[0-9]{1,19}", value))
    if not by_id and not re.fullmatch(r"@?[A-Za-z0-9_]{3,32}", value):
        return None
    for member in await bot.get_chat_administrators(chat_id):
        if not eligible(member):
            continue
        user = member.user
        if ((by_id and user.id == int(value)) or
                (not by_id and (getattr(user, "username", None) or "").casefold() == value.lstrip("@").casefold())):
            return user
    return None


def _apply_button(case):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("申请解封", callback_data=f"appeal:apply:{case['token']}")
    ]])


def link(username: str, token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("向管理员申请解封", url=f"https://t.me/{username}?start=appeal_{token}")
    ]])


async def record_ban(engine, bot, gs, uid: int, name: str, reason: str) -> str | None:
    store = engine.storage.moderation
    if uid <= 0:
        return None
    if not store.enabled(gs.chat_id, "appeal"):
        store.invalidate(gs.chat_id, uid)
        return None
    token = store.record(gs.chat_id, uid, gs.chat_title or str(gs.chat_id), name, reason, int(time.time()))
    case = store.case(token, int(time.time()))
    try:
        await bot.send_message(
            uid, f"你在「{case['chat_title']}」被封禁。若认为有误，可申请管理员复核。",
            reply_markup=_apply_button(case),
        )
    except TelegramError:
        pass  # The member can always open the bot themselves and use /appeal.
    return token


async def show_appeals(update, context, token: str | None = None) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or msg.chat.type != "private":
        return
    engine = context.application.bot_data["engine"]
    store = engine.storage.moderation
    now = int(time.time())
    cases = [store.case(token, now)] if token else store.for_user(user.id, now)
    cases = [r for r in cases if r and r["user_id"] == user.id
             and engine.is_group_allowed(r["chat_id"]) and store.enabled(r["chat_id"], "appeal")
             and r["state"] != "closed"]
    if not cases:
        await msg.reply_text("未找到你最近可以申诉的封禁。",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回机器人主菜单",callback_data="nav:private")]]))
        return
    status = {"new": "尚未申请", "pending": "等待管理员处理", "allowed": "已批准解封", "denied": "维持封禁"}
    buttons = [
        [InlineKeyboardButton(f"申请解封 · {r['chat_title'][:24]}", callback_data=f"appeal:apply:{r['token']}")]
        for r in cases if r["state"] == "new" or (r["state"] == "pending" and can_retry_notice(r))
    ]
    text = "\n".join(f"• {r['chat_title']}：{status[r['state']]}" +
                     (f"；{delivery_label(r)}" if r["state"] == "pending" else "") for r in cases)
    buttons.append([InlineKeyboardButton("⬅️ 返回机器人主菜单",callback_data="nav:private")])
    await msg.reply_text(f"📝 封禁申诉\n{text}", reply_markup=InlineKeyboardMarkup(buttons))


async def live_admin(bot, cid: int, uid: int) -> bool:
    try:
        member = await bot.get_chat_member(cid, uid)
    except TelegramError:
        return False
    return eligible(member) and member.user.id == uid


async def dispatch_case(engine, bot, case, *, reminder=False) -> Delivery:
    store = engine.storage.moderation
    cid = case["chat_id"]
    route = store.route(cid)
    try:
        admins = [m.user.id for m in await bot.get_chat_administrators(cid) if eligible(m)]
    except TelegramError:
        return Delivery("failed")
    if route.explicit:
        # Only the configured primary/backup, never arbitrary owner/admin fallback.
        ordered = [route.primary_id, route.backup_id]
        if reminder and route.backup_id and case["notified_to"] != route.backup_id:
            ordered = [route.backup_id, route.primary_id]
        admins = [uid for uid in ordered if uid is not None and uid in admins]
    else:
        gs = engine.get_group_settings(cid)
        if gs.log_chat_id in admins:
            admins.remove(gs.log_chat_id)
            admins.insert(0, gs.log_chat_id)
    text = (
        f"{'⏰ 未处理申诉提醒' if reminder else '📝 解封申请'}\n群组：{case['chat_title']}\n"
        f"申请人：{case['display_name']}（ID {case['user_id']}）\n封禁原因：{case['reason']}"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("确认解封", callback_data=f"appeal:allow:{case['token']}"),
        InlineKeyboardButton("维持封禁", callback_data=f"appeal:deny:{case['token']}"),
    ]])
    for uid in admins:
        if not await live_admin(bot, cid, uid) or not await module_allowed(engine, bot, cid, uid, "appeal", require_restrict=True):
            continue
        # Recheck route and case immediately before disclosure, after slow Telegram checks.
        current = store.case(case['token'], int(time.time()))
        if (not current or current["state"] != "pending" or not engine.is_group_allowed(cid)
                or not engine.storage.has_group(cid) or not store.enabled(cid, "appeal") or store.route(cid) != route
                or (reminder and current["reminder_state"] != "sending")):
            return Delivery("failed")
        try:
            await bot.send_message(uid, text, reply_markup=keyboard)
            return Delivery("sent", uid)
        except RetryAfter:
            return Delivery("failed")
        except BadRequest:
            continue
        except NetworkError:
            # A network timeout may have delivered the message; don't send another copy.
            return Delivery("uncertain", uid)
        except TelegramError:
            continue
    return Delivery("failed")


async def remind_pending(engine, bot, now: int | None = None) -> None:
    """One persisted reminder attempt per case, with a durable per-group cooldown."""
    now = int(time.time()) if now is None else now
    store = engine.storage.moderation
    attempted = 0
    migrations = getattr(engine, "group_migrations", None)
    allowed = (migrations.configured_with_aliases(engine.cfg.allowed_group_ids)
               if migrations else engine.cfg.allowed_group_ids)
    for case in store.pending_reminders(now, allowed):
        cid = case["chat_id"]
        if not engine.is_group_allowed(cid) or not engine.storage.has_group(cid):
            continue
        if not store.claim_reminder(case["token"], cid, now):
            continue
        delivery = Delivery("uncertain")
        try:
            delivery = await asyncio.wait_for(dispatch_case(engine, bot, case, reminder=True), timeout=60)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("申诉提醒状态未确认")
        finally:
            store.finish_reminder(case["token"], delivery)
        attempted += 1
        if attempted >= 5:
            break


async def reminder_worker(engine, app) -> None:
    while True:
        await asyncio.sleep(30)
        if not getattr(app, "running", False):
            continue
        try:
            await remind_pending(engine, app.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("申诉提醒巡检失败")


async def handle_appeal_callback(update, context) -> None:
    q = update.callback_query
    engine = context.application.bot_data["engine"]
    store = engine.storage.moderation
    _, action, token = q.data.split(":")
    now = int(time.time())
    case = store.case(token, now)
    uid = q.from_user.id
    if (
        not q.message or q.message.chat.type != "private" or q.message.chat.id != uid
        or not case or case["state"] == "closed" or not engine.is_group_allowed(case["chat_id"])
        or not store.enabled(case["chat_id"], "appeal")
    ):
        await q.answer("这条申诉不可用了。", show_alert=True)
        return
    if action == "apply":
        if case["user_id"] != uid:
            await q.answer("只能提交自己的申诉。", show_alert=True)
            return
        store.queue(token, now)
        if not store.acquire(token, "pending", now, notify=True):
            latest = store.case(token, now)
            if latest and latest["state"] == "pending":
                if latest["notified"] or latest["reminder_state"] == "sent":
                    reason = "通知已发送，等待管理员处理。"
                elif latest["busy_until"] > now or latest["reminder_state"] == "sending":
                    reason = "申请正在通知或审核，请稍等。"
                elif can_retry_notice(latest):
                    reason = "上次通知未成功，请至少间隔 1 分钟再试。"
                else:
                    reason = "申请已保存，投递状态待核实，不会重复发送。"
            else:
                reason = "申请已处理或不再有效。"
            await q.answer(reason, show_alert=True)
            return
        delivery = Delivery("uncertain")
        try:
            try:
                await q.answer("正在把申请发给本群管理员。")
            except TelegramError:
                pass
            delivery = await asyncio.wait_for(dispatch_case(engine, context.bot, case), timeout=60)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("申诉通知状态未确认")
        finally:
            store.end_notify(token, delivery, int(time.time()))
        if delivery.ok:
            await q.edit_message_text("✅ 申请已发送，等待本群管理员确认。",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回机器人主菜单",callback_data="nav:private")]]))
        elif delivery.state == "failed":
            await q.message.reply_text("申请已保存，但暂时没能通知管理员。可稍后用 /appeal 重试。")
        else:
            await q.message.reply_text("申请已保存，通知的投递状态暂未确认（不会盲目重发）。管理员可在工作台处理。")
        return

    # Unlike ordinary logs, a reviewer must be an actual current admin of this group.
    if not await live_admin(context.bot, case["chat_id"], uid) or not await module_allowed(engine, context.bot, case["chat_id"], uid, "appeal", require_restrict=True):
        await q.answer("仅本群有封禁权限的管理员可处理。", show_alert=True)
        return
    if not store.enabled(case["chat_id"], "appeal") or not store.acquire(token, "pending", int(time.time())):
        await q.answer("此申请已处理、失效或正在处理。", show_alert=True)
        return
    if action == "allow":
        try:
            if not await context.bot.unban_chat_member(case["chat_id"], case["user_id"], only_if_banned=True):
                raise TelegramError("unban rejected")
        except TelegramError:
            store.decide(token, None)
            await q.answer("解封未成功，请检查 Bot 权限后重试。", show_alert=True)
            return
    status = "allowed" if action == "allow" else "denied"
    if not store.decide(token, status):
        await q.answer("申请状态已改变，请核对当前群成员状态。", show_alert=True)
        return
    workbench = getattr(engine.storage, "workbench", None)
    if status == "allowed" and workbench:
        workbench.clear_penalty(case["chat_id"], case["user_id"], "ban")
    text = "✅ 已解封，成员可自行重新入群。" if status == "allowed" else "🚫 管理员已维持原封禁。"
    await q.answer("已处理")
    await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回申诉管理",callback_data=f"cfg:appeal_pending_0:{case['chat_id']}")]]))
    try:
        await context.bot.send_message(case["user_id"], f"「{case['chat_title']}」申诉结果：{text}")
    except TelegramError:
        pass
