"""Group-scoped, deny-by-default Bot admin roles (opt-in; never grants Telegram rights)."""

from __future__ import annotations

import re
import time

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

MODULES = {"review": "审核", "appeal": "申诉", "shop": "商城", "raffle": "免费抽奖", "community": "群运营"}
PATTERN = r"^roles:(?:home|add|onask|offask|on|off|page|edit|remove|grant|drop):-[1-9][0-9]{0,18}(?::[0-9]{1,19})?(?::(?:review|appeal|shop|raffle|community))?$"
PAGE = 8
MAX_ASSIGNEES = 200
TTL = 300


class ModuleRoles:
    def __init__(self, conn):
        self.conn = conn
        self.prompts = {}
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS module_role_settings (
                chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS module_role_members (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, module TEXT NOT NULL,
                PRIMARY KEY(chat_id,user_id,module)
            );
        """)

    def enabled(self, cid):
        row = self.conn.execute("SELECT enabled FROM module_role_settings WHERE chat_id=?", (cid,)).fetchone()
        return bool(row and row[0])

    def set_enabled(self, cid, state):
        with self.conn:
            self.conn.execute("INSERT INTO module_role_settings(chat_id,enabled) VALUES (?,?) "
                              "ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled", (cid, bool(state)))

    def modules(self, cid, uid):
        return {r[0] for r in self.conn.execute(
            "SELECT module FROM module_role_members WHERE chat_id=? AND user_id=?", (cid, uid))}

    def users(self, cid):
        return [r[0] for r in self.conn.execute("SELECT DISTINCT user_id FROM module_role_members WHERE chat_id=? ORDER BY user_id", (cid,))]

    def set_role(self, cid, uid, module, state):
        if module not in MODULES or not 0 < uid < 2**63:
            return False
        with self.conn:
            if state:
                if not self.modules(cid, uid) and len(self.users(cid)) >= MAX_ASSIGNEES:
                    return False
                self.conn.execute("INSERT OR IGNORE INTO module_role_members VALUES(?,?,?)", (cid, uid, module))
            else:
                self.conn.execute("DELETE FROM module_role_members WHERE chat_id=? AND user_id=? AND module=?", (cid, uid, module))
            return True

    def revoke(self, cid, uid):
        with self.conn:
            self.conn.execute("DELETE FROM module_role_members WHERE chat_id=? AND user_id=?", (cid, uid))


def roles_store(engine):
    # Old in-memory test doubles without persistent storage keep legacy semantics.
    store = getattr(engine.storage, "module_roles", None)
    return store if isinstance(store, ModuleRoles) else None


async def live_member(bot, cid, uid):
    try:
        member = await bot.get_chat_member(cid, uid)
    except (TelegramError, TimeoutError):
        return None
    user = getattr(member, "user", None)
    if not user or getattr(user, "id", None) != uid or getattr(user, "is_bot", False):
        return None
    return member


def _current_admin(member):
    return member is not None and getattr(member, "status", None) in {"creator", "administrator"}


def _restrict(member):
    return _current_admin(member) and (member.status == "creator" or bool(getattr(member, "can_restrict_members", False)))


def _manager(engine, member, uid):
    return _current_admin(member) and (
        member.status == "creator" or (engine.is_owner(uid) and _restrict(member)))


async def can_manage(engine, bot, cid, uid):
    if not (-(2**63) < cid < 0 and engine.is_group_allowed(cid) and engine.storage.has_group(cid)):
        return False
    return _manager(engine, await live_member(bot, cid, uid), uid)


async def module_allowed(engine, bot, cid, uid, module, *, member=None, require_delete=False, require_restrict=False):
    """Additional gate. Existing caller rights, group and pilot gates must still run."""
    store = roles_store(engine)
    if not store or not store.enabled(cid):
        return True
    if not (engine.is_group_allowed(cid) and engine.storage.has_group(cid)):
        return False
    if member is None:
        member = await live_member(bot, cid, uid)
    # Role read AFTER asynchronous Telegram lookup: a revoked assignment never
    # survives that wait. Even global Bot owners need live Telegram authority.
    if (not engine.is_group_allowed(cid) or not engine.storage.has_group(cid)
            or not _current_admin(member) or getattr(getattr(member, "user", None), "id", None) != uid
            or getattr(member.user, "is_bot", False)):
        return False
    if require_delete and member.status != "creator" and not getattr(member, "can_delete_messages", False):
        return False
    if require_restrict and not _restrict(member):
        return False
    if _manager(engine, member, uid):
        return True
    if module is None:
        return True
    if module == "config":
        return False
    if module not in MODULES:
        return False
    if module == "review":
        rights = _restrict(member) or bool(getattr(member, "can_delete_messages", False))
    else:
        rights = _restrict(member)
    return rights and module in store.modules(cid, uid)


async def message_allowed(engine, bot, msg, module, **rights):
    """Group anonymous mutations cannot attribute a module assignment, so deny in restricted mode."""
    store = roles_store(engine)
    if not store or not store.enabled(msg.chat.id):
        return True
    user = getattr(msg, "from_user", None)
    if getattr(msg, "sender_chat", None) or not user:
        return False
    return await module_allowed(engine, bot, msg.chat.id, user.id, module, **rights)


def cfg_module(action):
    """Unknown/new configuration actions default to general configuration (owner-only)."""
    if action in {"open", "close", "detail", "cat_review", "cat_security", "cat_audit", "cat_community", "cat_ops"}:
        return None
    if action.startswith("appeal_"):
        return "appeal"
    if action in {"shop_panel", "community_shop"}:
        return "shop"
    if action in {"raffle_panel", "community_raffle"}:
        return "raffle"
    if action.startswith("imp_"):
        return "review"
    if action in {"sample_menu", "sample_toggle", "sample_history", "cache_menu", "cache_clear",
                  "rate_menu", "rate_toggle", "budget_reviews", "diagnosis_menu", "diagnosis_toggle"}:
        return "review"
    return "config"


def _btn(label, action, cid, *fields):
    return InlineKeyboardButton(label, callback_data=":".join(map(str, ("roles", action, cid, *fields))))


def _home(store, cid, page=0, notice=""):
    users = store.users(cid)
    page = min(max(0, page), max(0, (len(users) - 1) // PAGE))
    lines = [
        "👥 管理员模块权限",
        f"本群：{cid} · {'限制已启用' if store.enabled(cid) else '未启用，沿用旧版管理员权限'}",
        "启用后仅群主和具有本群管理成员权限的 Bot 主人拥有所有权限。",
        "其他管理员仅能管理明确分配的模块；仍须实际拥有相应 Telegram 权限。",
        "普通 /config 设置、审核阈值、全局试点及模板只允许上述所有权限管理者。",
        "成员正常报名、浏览、申诉不受影响；匿名管理员请实名点击或私聊操作。",
        "关闭限制会恢复旧权限（已保存分配保留）。",
    ]
    if notice:
        lines.extend(["", notice])
    rows = []
    for uid in users[page * PAGE:(page + 1) * PAGE]:
        labels = "、".join(MODULES[m] for m in MODULES if m in store.modules(cid, uid))
        rows.append([_btn(f"{uid} · {labels}", "edit", cid, uid)])
    nav = []
    if page:
        nav.append(_btn("上一页", "page", cid, page-1))
    if (page + 1) * PAGE < len(users):
        nav.append(_btn("下一页", "page", cid, page+1))
    if nav:
        rows.append(nav)
    rows.extend([
        [_btn("添加管理员（ID / @用户名）", "add", cid)],
        [_btn("关闭限制" if store.enabled(cid) else "启用限制",
              "offask" if store.enabled(cid) else "onask", cid)],
        [InlineKeyboardButton("⬅️ 运维与权限", callback_data=f"cfg:cat_ops:{cid}"),
         InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")],
    ])
    lines.append(f"已分配 {len(users)} 位管理员 · 第 {page+1} 页（当前 Telegram 权限每次操作实时核验）")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _edit_view(store, cid, uid, notice=""):
    active = store.modules(cid, uid)
    rows = [[_btn(f"{'✅' if m in active else '⬜'} {title}", "drop" if m in active else "grant", cid, uid, m)]
            for m, title in MODULES.items()]
    rows.extend([[_btn("撤销该人员全部模块", "remove", cid, uid)],
                 [_btn("⬅️ 返回权限管理", "home", cid)]])
    return (f"管理员 ID {uid}\n点击单个模块保存／撤销。没有模块时不能管理该模块。"
            "\n实际 Telegram 权限与现有功能开关仍然有效。"
            + ("\n\n" + notice if notice else ""), InlineKeyboardMarkup(rows))


async def open_roles(engine, bot, query, cid):
    uid = query.from_user.id
    if not await can_manage(engine, bot, cid, uid):
        await query.answer("仅本群群主或具有本群管理成员权限的 Bot 主人可管理模块权限。", show_alert=True)
        return
    store = roles_store(engine)
    if store is None:
        await query.answer("权限存储未加载。", show_alert=True)
        return
    if query.message.chat.type == "private" and query.message.chat.id == uid:
        text, markup = _home(store, cid)
        await query.answer()
        await query.edit_message_text(text, reply_markup=markup)
    elif query.message.chat.id == cid:
        text, markup = _home(store, cid)
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except TelegramError:
            await query.answer("请先私聊机器人 /start。", show_alert=True)
        else:
            await query.answer("权限管理已发送至本人私聊。")
    else:
        await query.answer("请从对应群进入。", show_alert=True)


async def _target(bot, cid, raw):
    by_id = re.fullmatch(r"[0-9]{1,19}", raw)
    if by_id:
        uid = int(raw)
    elif re.fullmatch(r"@?[A-Za-z0-9_]{3,32}", raw):
        try:
            members = await bot.get_chat_administrators(cid)
        except (TelegramError, TimeoutError):
            return None
        matches = [m.user.id for m in members if getattr(m, "user", None) and
                   (getattr(m.user, "username", None) or "").casefold() == raw.lstrip("@").casefold()]
        if len(matches) != 1:
            return None
        uid = matches[0]
    else:
        return None
    if not 0 < uid < 2**63:
        return None
    member = await live_member(bot, cid, uid)
    return member if _current_admin(member) else None


async def handle_role_callback(update, context):
    q = update.callback_query
    if not q or not q.message or not q.from_user or not re.fullmatch(PATTERN, q.data or ""):
        return
    _, action, raw_cid, *args = q.data.split(":")
    cid, uid = int(raw_cid), q.from_user.id
    if not -(2**63) < cid < 0 or q.message.chat.type != "private" or q.message.chat.id != uid:
        await q.answer("请在本人私聊权限面板操作。", show_alert=True)
        return
    engine = context.application.bot_data["engine"]
    bot = context.bot
    store = roles_store(engine)
    if store is None or not await can_manage(engine, bot, cid, uid):
        await q.answer("权限已变化，不能修改。", show_alert=True)
        return
    notice = ""
    if action == "add" and not args:
        sent = await q.message.reply_text("请回复这条消息发送本群现任管理员数字 ID 或 @用户名（5 分钟有效）。",
                                          reply_markup=ForceReply(selective=True))
        if len(store.prompts) >= 200:
            store.prompts.pop(next(iter(store.prompts)))
        store.prompts[uid] = (cid, sent.message_id, time.monotonic() + TTL)
        await q.answer("请选择本群管理员")
        return
    if action in {"onask","offask"} and not args:
        text = "确认启用？未分配模块的普通管理员将失去所有机器人管理入口。" if action == "onask" else "确认关闭？普通管理员将恢复旧版全部相应权限。"
        markup = InlineKeyboardMarkup([[_btn("确认", action[:-3], cid), _btn("取消", "home", cid)]])
    elif action in {"on","off"} and not args:
        store.set_enabled(cid, action == "on")
        text, markup = _home(store, cid, notice="✅ 已保存，立即生效。")
    elif action in {"edit", "remove", "grant", "drop"} and len(args) == (2 if action in {"grant","drop"} else 1):
        target = int(args[0])
        if not 0 < target < 2**63:
            await q.answer("无效管理员 ID。", show_alert=True)
            return
        if action == "remove":
            store.revoke(cid, target)
            text, markup = _home(store, cid, notice=f"✅ 已撤销 {target} 的全部模块。")
        elif action == "edit":
            text, markup = _edit_view(store, cid, target)
        else:
            module = args[1]
            adding = action == "grant"
            if adding:
                member = await live_member(bot, cid, target)
                if not _current_admin(member) or (
                    not _restrict(member) and (module != "review" or not getattr(member, "can_delete_messages", False))
                ):
                    await q.answer("对象不是具备对应权限的现任管理员。", show_alert=True)
                    return
                if not await can_manage(engine, bot, cid, uid):
                    await q.answer("操作权限已变化。", show_alert=True)
                    return
            if not store.set_role(cid, target, module, adding):
                await q.answer("分配人数已达上限或输入无效。", show_alert=True)
                return
            text, markup = _edit_view(store, cid, target, f"✅ {'已分配' if adding else '已撤销'}：{MODULES[module]}，立即生效。")
    elif action == "page" and len(args) == 1:
        text, markup = _home(store, cid, int(args[0]))
    elif action == "home" and not args:
        text, markup = _home(store, cid)
    else:
        await q.answer("无效操作。", show_alert=True)
        return
    await q.answer("已处理")
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except TelegramError:
        pass


async def consume_role_input(update, context):
    msg, user = update.message, update.effective_user
    if not msg or not user or msg.chat.type != "private" or msg.chat.id != user.id or not msg.text:
        return False
    engine = context.application.bot_data["engine"]
    store = roles_store(engine)
    if not store:
        return False
    record = store.prompts.get(user.id)
    reply = getattr(msg, "reply_to_message", None)
    if not record or not reply or reply.message_id != record[1]:
        return False
    store.prompts.pop(user.id, None)
    cid, _, expires = record
    if time.monotonic() >= expires or not await can_manage(engine, context.bot, cid, user.id):
        await msg.reply_text("权限请求失效，请重新打开面板。")
        return True
    member = await _target(context.bot, cid, msg.text.strip())
    if member is None:
        await msg.reply_text("未找到本群现任管理员。请重新选择。", reply_markup=_home(store, cid)[1])
        return True
    if not await can_manage(engine, context.bot, cid, user.id):
        await msg.reply_text("权限已变化，未分配。")
        return True
    text, markup = _edit_view(store, cid, member.user.id, "已核验现任管理员。请选择允许管理的模块。")
    await msg.reply_text(text, reply_markup=markup)
    return True
