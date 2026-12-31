"""Opt-in same-group identity lookalike notice. This never changes moderation verdicts.

Telegram user IDs identify accounts, not names. Name similarities are only
candidates for a human to inspect. No role is inferred from a stale cache; a
potential match, the speaking account, and the configured recipient are all
checked with fresh Telegram member queries before any notice.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import sqlite3
import time
import unicodedata

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from .group_migration import group_held
from .module_roles import module_allowed

# Deliberately narrow common Latin/Cyrillic/Greek lookalikes. This is a
# conservative heuristic, NOT complete Unicode spoof detection.
_CONFUSABLES = str.maketrans({
    "а": "a", "α": "a", "е": "e", "ε": "e", "о": "o", "ο": "o",
    "р": "p", "ρ": "p", "с": "c", "ϲ": "c", "х": "x", "χ": "x",
    "у": "y", "і": "i", "ј": "j", "ѕ": "s", "к": "k", "κ": "k",
    "м": "m", "ν": "v", "һ": "h", "ԁ": "d", "ԛ": "q", "ӏ": "l",
})
_ADMIN = (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
_ACTIVE = (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED)
_LOOKUP_TTL = 30
_DEDUP = 24 * 3600
_RETENTION = 7 * 86400
# Preserve all records in the dedup window; if a cap is reached, stop admitting
# new notices instead of deleting a live dedup receipt.
_GROUP_LIMIT = 300
_GLOBAL_LIMIT = 10000
_NOTICE_WINDOW = 300
_NOTICE_MAX = 3
_PROFILE_TTL = 60
_PROFILE_CAP = 4096
_TIMEOUT = 3.0

_LABEL = {"name": "显示昵称相同或视觉近似", "username": "用户名同形或近似",
          "display_username": "显示昵称与管理员用户名同形或近似"}
_STATUS = {
    "trial": "试运行记录（未私聊）", "sent": "已发送（未代表已阅读）",
    "failed": "Telegram 拒绝／未发送", "uncertain": "结果未知（不自动重发）",
    "recipient_unavailable": "接收人资格未核实／已变化（未发送）",
}


def _skeleton(value, *, username=False):
    value = unicodedata.normalize("NFKC", str(value or "")[:256]).casefold()
    # Telegram usernames are unique but look-alikes using underscores,
    # width and punctuation variants remain possible.
    chars = "".join(ch for ch in value if ch.isalnum())
    # Ignore punctuation, space, zero-width and combining marks. Do not compare
    # very short generic names (two-character Chinese names, "admin", etc.).
    chars = chars.translate(_CONFUSABLES)
    if not chars or chars in {"admin", "administrator", "owner", "管理员", "群主"}:
        return ""
    min_len = 5 if username else (3 if any(ord(ch) > 127 for ch in chars) else 4)
    return chars if len(chars) >= min_len else ""


def _profile(user):
    return (int(getattr(user, "id", 0)), str(getattr(user, "full_name", "") or "")[:256],
            str(getattr(user, "username", "") or "")[:64])


def match_profiles(actor, reference):
    """Return the reason of a candidate, or None; never infer malicious intent."""
    uid, name, username = actor
    ref_uid, ref_name, ref_username = reference
    if uid == ref_uid or uid <= 0 or ref_uid <= 0:
        return None
    a_user = _skeleton(username, username=True)
    b_user = _skeleton(ref_username, username=True)
    if a_user and b_user and a_user == b_user:
        return "username"
    a_display = _skeleton(name, username=True)
    if a_display and b_user and a_display == b_user:
        return "display_username"
    a_name, b_name = _skeleton(name), _skeleton(ref_name)
    if a_name and b_name and a_name == b_name:
        return "name"
    return None


def _valid_identity(member, uid):
    user = getattr(member, "user", None)
    return bool(user and user.id == uid and not getattr(user, "is_bot", True))


def _eligible(member, uid, *, restrict=True):
    return (_valid_identity(member, uid) and member.status in _ADMIN
            and (not restrict or member.status == ChatMemberStatus.OWNER
                 or bool(getattr(member, "can_restrict_members", False))))


@dataclass(frozen=True)
class Route:
    enabled: bool = False
    recipient: int = 0
    revision: int = 0


class ImpersonationWatch:
    def __init__(self, engine):
        self.engine = engine
        self.conn = engine.storage.conn
        self._snapshots = OrderedDict()
        self._reviewed = OrderedDict()
        self._slots = asyncio.Semaphore(2)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS impersonation_settings (
                chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                recipient INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0,
                last_scan REAL NOT NULL DEFAULT 0,
                scan_status TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS impersonation_alerts (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                reference_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created REAL NOT NULL,
                trial INTEGER NOT NULL,
                delivery TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS imp_recent ON impersonation_alerts(chat_id,created);
            CREATE INDEX IF NOT EXISTS imp_pair ON impersonation_alerts(chat_id,actor_id,reference_id,trial,created);
        """)

    def route(self, cid):
        row = self.conn.execute("SELECT enabled,recipient,revision FROM impersonation_settings WHERE chat_id=?",
                                (cid,)).fetchone()
        return Route(bool(row[0]), int(row[1]), int(row[2])) if row else Route()

    def set_route(self, cid, *, enabled, recipient=0):
        with self.conn:
            self.conn.execute("""INSERT INTO impersonation_settings(chat_id,enabled,recipient,revision)
                VALUES(?,?,?,1) ON CONFLICT(chat_id) DO UPDATE SET
                enabled=excluded.enabled,recipient=excluded.recipient,
                revision=impersonation_settings.revision+1,last_scan=0,scan_status=''""",
                (cid, int(enabled), int(recipient) if enabled else 0))
        self._snapshots.pop(cid, None)
        for key in list(self._reviewed):
            if key[0] == cid:
                self._reviewed.pop(key, None)

    def _note_scan(self, cid, route, state, now):
        with self.conn:
            self.conn.execute("""UPDATE impersonation_settings SET last_scan=?,scan_status=?
                WHERE chat_id=? AND revision=? AND enabled=1""", (now, state, cid, route.revision))

    def _current(self, cid, uid, route, trial):
        engine = self.engine
        if (not route.enabled or not route.recipient
                or group_held(engine, cid) or not engine.is_group_allowed(cid)
                or not engine.storage.has_group(cid)
                or engine.is_owner(uid) or engine.storage.is_trusted(cid, uid)
                or self.route(cid) != route):
            return False
        gs = engine.get_group_settings(cid)
        return (gs.enabled and bool(gs.dry_run) == trial and engine.review_current())

    def _dupe(self, cid, uid, ref_uid, trial, now):
        return self.conn.execute("""SELECT 1 FROM impersonation_alerts
            WHERE chat_id=? AND actor_id=? AND reference_id=? AND trial=? AND created>=? LIMIT 1""",
            (cid, uid, ref_uid, int(trial), now - _DEDUP)).fetchone() is not None

    def _claim(self, cid, actor, reference, mid, kind, trial, state, now):
        # No names/usernames or chat message contents in the database.
        with self.conn:
            self.conn.execute("DELETE FROM impersonation_alerts WHERE created<?", (now - _RETENTION,))
            if self._dupe(cid, actor, reference, trial, now):
                return None
            group_count = self.conn.execute("SELECT COUNT(*) FROM impersonation_alerts WHERE chat_id=?",
                                            (cid,)).fetchone()[0]
            global_count = self.conn.execute("SELECT COUNT(*) FROM impersonation_alerts").fetchone()[0]
            recent_count = self.conn.execute("""SELECT COUNT(*) FROM impersonation_alerts
                WHERE chat_id=? AND trial=? AND created>=?""",
                (cid, int(trial), now - _NOTICE_WINDOW)).fetchone()[0]
            if group_count >= _GROUP_LIMIT or global_count >= _GLOBAL_LIMIT or recent_count >= _NOTICE_MAX:
                return None
            return self.conn.execute("""INSERT INTO impersonation_alerts
                (chat_id,actor_id,reference_id,message_id,reason,created,trial,delivery)
                VALUES(?,?,?,?,?,?,?,?)""",
                (cid,actor,reference,mid,kind,now,int(trial),state)).lastrowid

    def _finish(self, alert_id, state):
        with self.conn:
            self.conn.execute("UPDATE impersonation_alerts SET delivery=? WHERE id=?", (state, alert_id))

    @staticmethod
    def _bounded_cache(cache, key, value, cap):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > cap:
            cache.popitem(last=False)

    async def _snapshot(self, bot, cid, route, now):
        cached = self._snapshots.get(cid)
        if cached and cached[0] > now and cached[1] == route.revision:
            return cached[2]
        try:
            admins = await asyncio.wait_for(bot.get_chat_administrators(cid), timeout=1.2)
            profiles = tuple(_profile(member.user) for member in admins
                             if getattr(member, "user", None)
                             and _eligible(member, member.user.id, restrict=False))
        except (TelegramError, TimeoutError):
            self._note_scan(cid, route, "failed", now)
            self._bounded_cache(self._snapshots, cid, (now + _LOOKUP_TTL, route.revision, ()), 1024)
            return ()
        self._note_scan(cid, route, "ok", now)
        self._bounded_cache(self._snapshots, cid, (now + _LOOKUP_TTL, route.revision, profiles), 1024)
        return profiles

    async def observe(self, bot, msg, gs):
        """Return without affecting moderation. Call only for ordinary group speakers."""
        user = getattr(msg, "from_user", None)
        if (not user or getattr(user, "is_bot", True) or getattr(msg, "sender_chat", None)
                or getattr(msg, "is_automatic_forward", False)
                or getattr(user, "id", 0) == getattr(bot, "id", None)):
            return
        cid, uid = msg.chat.id, user.id
        route = self.route(cid)
        trial = bool(gs.dry_run)
        if not self._current(cid, uid, route, trial) or self._slots.locked():
            return
        now = time.time()
        signature = _profile(user)
        key = (cid, uid)
        recent = self._reviewed.get(key)
        if recent and recent[0] > now and recent[1:] == (signature, route.revision, trial):
            return
        self._bounded_cache(self._reviewed, key, (now + _PROFILE_TTL, signature, route.revision, trial), _PROFILE_CAP)
        try:
            async with self._slots, asyncio.timeout(_TIMEOUT):
                await self._observe_live(bot, msg, signature, route, trial, now)
        except (TelegramError, TimeoutError, sqlite3.Error):
            # Independent fail-open check: no API/DB outage here may decide or
            # prevent the bot's existing moderation path.
            return

    async def _observe_live(self, bot, msg, signature, route, trial, now):
        cid, uid = msg.chat.id, signature[0]
        admins = await self._snapshot(bot, cid, route, now)
        if not self._current(cid, uid, route, trial) or any(a[0] == uid for a in admins):
            return
        candidate = next((a for a in admins if match_profiles(signature, a)), None)
        if candidate is None:
            return
        reference = candidate[0]
        if self._dupe(cid, uid, reference, trial, now):
            return
        # A stale name match cannot trigger a notice. Check present membership,
        # actual IDs and latest names of *both* accounts. The actor could have
        # become a real admin between the snapshot and this event.
        actor, target = await asyncio.gather(bot.get_chat_member(cid, uid),
                                             bot.get_chat_member(cid, reference))
        if (not _valid_identity(actor, uid) or actor.status not in _ACTIVE
                or (actor.status == ChatMemberStatus.RESTRICTED and not getattr(actor, "is_member", False))
                or not _eligible(target, reference, restrict=False)):
            return
        reason = match_profiles(_profile(actor.user), _profile(target.user))
        if not reason or not self._current(cid, uid, route, trial):
            return
        if trial:
            self._claim(cid,uid,reference,msg.message_id,reason,trial,"trial",now)
            return
        # No fallback to unverified or arbitrary private recipient.
        try:
            receiver = await bot.get_chat_member(cid, route.recipient)
        except TelegramError:
            receiver = None
        if not self._current(cid, uid, route, trial):
            return
        if (receiver is None or not _eligible(receiver, route.recipient)
                or not await module_allowed(self.engine,bot,cid,route.recipient,"review",member=receiver,require_restrict=True)):
            self._claim(cid,uid,reference,msg.message_id,reason,trial,"recipient_unavailable",now)
            return
        # Claim BEFORE a possible network send; interrupted sends stay uncertain
        # and never replay automatically. No await between route check and claim.
        alert_id = self._claim(cid,uid,reference,msg.message_id,reason,trial,"uncertain",now)
        if alert_id is None:
            return
        text = (f"⚠️ 疑似冒充管理员 · 仅供人工核实\n群 ID：{cid}\n"
                f"发言账号 ID：{uid}\n相似管理员 ID：{reference}\n"
                f"原消息编号：{msg.message_id}\n候选原因：{_LABEL[reason]}\n"
                "昵称／用户名可能正常重合，不代表广告或违规。本功能未删除、禁言或封禁，也不影响原审核结论。")
        try:
            await bot.send_message(route.recipient, text)
        except (Forbidden, BadRequest, RetryAfter):
            self._finish(alert_id, "failed")
        except (TelegramError, TimeoutError):
            # Transport timeout may already have reached Telegram.
            self._finish(alert_id, "uncertain")
        else:
            self._finish(alert_id, "sent")


def _button(label, action, cid):
    return InlineKeyboardButton(label, callback_data=f"cfg:imp_{action}:{cid}")


def panel_view(engine, cid, notice=""):
    service = engine.impersonation
    route = service.route(cid)
    now = time.time()
    row = service.conn.execute("SELECT last_scan,scan_status FROM impersonation_settings WHERE chat_id=?",
                               (cid,)).fetchone()
    last = "尚未检查"
    if row and row[0]:
        last = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(row[0])) + (
            " · 名单获取成功" if row[1] == "ok" else " · 名单查询失败（未作身份结论）")
    history = service.conn.execute("""SELECT actor_id,reference_id,message_id,reason,delivery
        FROM impersonation_alerts WHERE chat_id=? AND created>=? ORDER BY id DESC LIMIT 5""",
        (cid, now - _RETENTION)).fetchall()
    counts = service.conn.execute("""SELECT COUNT(*),SUM(delivery='sent'),SUM(delivery='trial')
        FROM impersonation_alerts WHERE chat_id=? AND created>=?""",
        (cid, now - _RETENTION)).fetchone()
    gs = engine.get_group_settings(cid)
    effective = ("暂停（本群审核暂停）" if not gs.enabled else "试运行只留记录" if gs.dry_run else
                 "仅发送私聊核实提醒")
    lines = [
        "🪪 冒充管理员预警 · 私聊设置",
        f"状态：{'开启 · ' + effective if route.enabled else '关闭'}",
        f"绑定接收人 ID：{route.recipient or '未绑定'}",
        f"最近名单查询：{last}",
        f"近 7 日候选记录：{counts[0]} · 已发送 {counts[1] or 0} · 试运行 {counts[2] or 0}",
        "",
        "按同群当前真人管理员的昵称、用户名做有限同形比对，例如全角／零宽、常见同形字符及下划线变体。"
        "短昵称、泛用管理员字样和不相似名称不触发。实际账号 ID、当前权限及身份均由 Telegram 重新核实。",
        "仅供人工核实，不认定违规、不影响风险评分，不自动删除、禁言、封禁。"
        "每个账号与相似管理员每 24 小时最多一条；每群 5 分钟最多 3 条，历史有上限。"
        "试运行仅保留记录，不向接收人私聊。接收人不再是本群有封禁权限的真人管理员时不投递、不转发给其他人。",
        "",
        "最近候选（仅本群）：",
    ]
    lines.extend(f"#{r['message_id']} · {r['actor_id']} → {r['reference_id']} · {_LABEL.get(r['reason'],'疑似相似')} · {_STATUS.get(r['delivery'],'结果未知')}"
                 for r in history)
    if not history:
        lines.append("暂无")
    if notice:
        lines.extend(("",notice))
    buttons = [
        [_button("绑定本人并开启" if not route.enabled else "改绑本人并保持开启", "enable", cid)],
        [_button("关闭预警并清除绑定", "disable", cid)] if route.enabled else [],
        [_button("刷新记录", "menu", cid)],
        [InlineKeyboardButton("⬅️ 日志与申诉", callback_data=f"cfg:cat_audit:{cid}"),
         InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup([r for r in buttons if r])


async def handle_panel(engine, bot, query, action, cid):
    uid = query.from_user.id
    if action not in {"imp_menu", "imp_enable", "imp_disable"} or not engine.storage.has_group(cid) or not engine.is_group_allowed(cid) or group_held(engine,cid):
        await query.answer("本群功能不可用。", show_alert=True)
        return
    try:
        member = await bot.get_chat_member(cid, uid)
    except TelegramError:
        member = None
    if (member is None or not _eligible(member, uid)
            or not await module_allowed(engine,bot,cid,uid,"review",member=member,require_restrict=True)):
        await query.answer("仅本群有封禁权限的现任真人管理员可设置。", show_alert=True)
        return
    if group_held(engine,cid) or not engine.storage.has_group(cid) or not engine.is_group_allowed(cid):
        await query.answer("群状态已变化，本次操作已停止。", show_alert=True)
        return
    chat = getattr(getattr(query,"message",None),"chat",None)
    private = bool(chat and chat.type == ChatType.PRIVATE and chat.id == uid)
    if not private:
        if action != "imp_menu" or not chat or chat.id != cid:
            await query.answer("请先从本群管理面板打开私聊。", show_alert=True)
            return
        text, markup = panel_view(engine,cid)
        try:
            await bot.send_message(uid,text,reply_markup=markup)
        except TelegramError:
            await query.answer("请先私聊机器人发送 /start，再打开设置。",show_alert=True)
            return
        await query.answer("设置已发到私聊。")
        return
    notice = ""
    if action == "imp_enable":
        engine.impersonation.set_route(cid,enabled=True,recipient=uid)
        notice = "已保存：开启且仅绑定本人接收。"
    elif action == "imp_disable":
        engine.impersonation.set_route(cid,enabled=False)
        notice = "已保存：关闭预警且清除绑定，保留历史记录。"
    text,markup = panel_view(engine,cid,notice)
    await query.answer(notice or "已刷新")
    try:
        await query.edit_message_text(text,reply_markup=markup)
    except TelegramError:
        pass
