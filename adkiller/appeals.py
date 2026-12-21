"""Per-group audit delivery preferences and admin-reviewed ban appeals."""

from __future__ import annotations

import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

APPEAL_PATTERN = r"^appeal:(?:apply|allow|deny):[0-9a-f]{16}$"
MAX_AGE = 30 * 86400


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
            CREATE INDEX IF NOT EXISTS ban_appeals_actor
                ON ban_appeals (chat_id, user_id, created_at);
            CREATE INDEX IF NOT EXISTS ban_appeals_user
                ON ban_appeals (user_id, created_at);
        """)

    def enabled(self, chat_id: int, option: str) -> bool:
        row = self.conn.execute(
            "SELECT enabled FROM moderation_options WHERE chat_id=? AND option=?", (chat_id, option)
        ).fetchone()
        return bool(row["enabled"]) if row else option == "dm_log"

    def set_enabled(self, chat_id: int, option: str, enabled: bool) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO moderation_options (chat_id, option, enabled) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, option) DO UPDATE SET enabled=excluded.enabled""",
                (chat_id, option, int(enabled)),
            )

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
        clause = " AND notified=0" if notify else ""
        with self.conn:
            result = self.conn.execute(
                "UPDATE ban_appeals SET busy_until=? WHERE token=? AND state=? AND busy_until<=?" + clause,
                (now + 90, token, state, now),
            )
            return result.rowcount == 1

    def queue(self, token: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE ban_appeals SET state='pending' WHERE token=? AND state='new'", (token,))

    def end_notify(self, token: str, ok: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE ban_appeals SET notified=?, busy_until=0 WHERE token=? AND state='pending'", (ok, token)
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
        await msg.reply_text("未找到你最近可以申诉的封禁。")
        return
    status = {"new": "尚未申请", "pending": "等待管理员处理", "allowed": "已批准解封", "denied": "维持封禁"}
    buttons = [
        [InlineKeyboardButton(f"申请解封 · {r['chat_title'][:24]}", callback_data=f"appeal:apply:{r['token']}")]
        for r in cases if r["state"] == "new" or (r["state"] == "pending" and not r["notified"])
    ]
    text = "\n".join(f"• {r['chat_title']}：{status[r['state']]}" for r in cases)
    await msg.reply_text(f"📝 封禁申诉\n{text}", reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)


async def dispatch_case(engine, bot, case) -> bool:
    try:
        admins = [m.user.id for m in await bot.get_chat_administrators(case["chat_id"]) if eligible(m)]
    except TelegramError:
        return False
    gs = engine.get_group_settings(case["chat_id"])
    if gs.log_chat_id in admins:
        admins.remove(gs.log_chat_id)
        admins.insert(0, gs.log_chat_id)
    text = (
        f"📝 解封申请\n群组：{case['chat_title']}\n"
        f"申请人：{case['display_name']}（ID {case['user_id']}）\n封禁原因：{case['reason']}"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("确认解封", callback_data=f"appeal:allow:{case['token']}"),
        InlineKeyboardButton("维持封禁", callback_data=f"appeal:deny:{case['token']}"),
    ]])
    for uid in admins:
        try:
            await bot.send_message(uid, text, reply_markup=keyboard)
            return True
        except TelegramError:
            continue
    return False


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
        store.queue(token)
        if not store.acquire(token, "pending", now, notify=True):
            await q.answer("申请已提交、正在发送或已处理。", show_alert=True)
            return
        await q.answer("正在把申请发给本群管理员。")
        ok = False
        try:
            ok = await dispatch_case(engine, context.bot, case)
        finally:
            store.end_notify(token, ok)
        if ok:
            await q.edit_message_text("✅ 申请已发送，等待本群管理员确认。")
        else:
            await q.message.reply_text("申请已保存，但暂时没能通知管理员。可稍后用 /appeal 重试。")
        return

    # Unlike ordinary logs, a reviewer must be an actual current admin of this group.
    try:
        member = await context.bot.get_chat_member(case["chat_id"], uid)
    except TelegramError:
        member = None
    if not member or not eligible(member):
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
    await q.edit_message_text(text)
    try:
        await context.bot.send_message(case["user_id"], f"「{case['chat_title']}」申诉结果：{text}")
    except TelegramError:
        pass
