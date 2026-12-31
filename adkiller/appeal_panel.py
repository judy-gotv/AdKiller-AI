"""Group-scoped, private appeal routing settings, separate from routine log routing."""

from dataclasses import replace
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .module_roles import module_allowed
from .appeals import (MAX_AGE, MIN_REMINDER_MINUTES, MAX_REMINDER_MINUTES,
                      MIN_COOLDOWN_MINUTES, MAX_COOLDOWN_MINUTES,
                      find_admin, live_admin, delivery_label)


_FIELDS = {"appeal_primary", "appeal_backup", "appeal_delay", "appeal_cooldown"}
_ACTIONS = _FIELDS | {"appeal_menu", "appeal_switch", "appeal_clear_primary", "appeal_clear_backup",
                      "appeal_default"}


def _button(label, action, cid):
    return InlineKeyboardButton(label, callback_data=f"cfg:{action}:{cid}")


def build_view(engine, cid, notice=""):
    store = engine.storage.moderation
    gs = engine.get_group_settings(cid)
    route = store.route(cid)
    enabled = store.enabled(cid, "appeal")
    pending = store.conn.execute("""SELECT COUNT(*),SUM(notified), SUM(reminder_state='sent')
        FROM ban_appeals WHERE chat_id=? AND state='pending' AND created_at>=?""",
        (cid,int(time.time())-MAX_AGE)).fetchone()
    text = (
        f"📝 解封申诉设置 · {gs.chat_title or cid}\n"
        f"申诉功能：{'开启' if enabled else '关闭'}\n"
        f"主接收管理员：{route.primary_id or '未指定'}\n"
        f"备用接收管理员：{route.backup_id or '未指定'}\n"
        f"未处理提醒：{str(route.reminder_minutes) + ' 分钟后' if route.reminder_minutes else '关闭'}\n"
        f"群内提醒间隔：{route.cooldown_minutes} 分钟（每个申请最多一次提醒尝试）\n"
        f"待处理：{pending[0]} 件；已发首通知：{pending[1] or 0}；已发提醒：{pending[2] or 0}\n\n"
        "独立于私聊日志开关和接收人。只向当前有封禁权限的本群真人管理员发送。"
    )
    if route.explicit:
        text += "主接收失败时尝试备用；两者均不可用则保留工作台，不转发给其他人。超时未处理时优先提醒未收到首通知的备用。"
    else:
        text += "未指定专属接收方，沿用当前本群管理员名单的原有通知方式（优先已有日志绑定人）。"
    text += "\n提醒仅针对开启后的新申请，不会重放旧积压；不确定的投递不会盲目重发。发送成功不代表管理员已阅读，解封始终由管理员决定。"
    if notice:
        text += "\n\n" + notice
    rows = [
        [_button("关闭申诉" if enabled else "开启申诉", "appeal_switch", cid)],
        [_button("指定主接收人", "appeal_primary", cid),
         _button("指定备用接收人", "appeal_backup", cid)],
        [_button("清除主接收人", "appeal_clear_primary", cid),
         _button("清除备用接收人", "appeal_clear_backup", cid)],
        [_button("恢复原有通知方式", "appeal_default", cid)],
        [_button("设置提醒时限", "appeal_delay", cid),
         _button("设置提醒间隔", "appeal_cooldown", cid)],
        [_button("📋 待处理申诉", "appeal_pending_0", cid)],
        [_button("⬅️ 日志与申诉", "cat_audit", cid), _button("主面板", "open", cid)],
    ]
    return text, InlineKeyboardMarkup(rows)


def pending_view(engine, cid, offset=0):
    store=engine.storage.moderation
    rows=store.conn.execute("""SELECT * FROM ban_appeals WHERE chat_id=? AND state='pending'
        AND created_at>=? ORDER BY created_at DESC, rowid DESC LIMIT 9 OFFSET ?""",
        (cid,int(time.time())-MAX_AGE,offset)).fetchall() if store.enabled(cid,"appeal") else []
    buttons=[[_button(f"{row['display_name'][:20]} · {'已通知' if row['notified'] or row['reminder_state']=='sent' else '待核实通知'}",
                       f"appeal_case_{row['token']}",cid)] for row in rows[:8]]
    pages=[]
    if offset:
        pages.append(_button("上一页",f"appeal_pending_{max(0,offset-8)}",cid))
    if len(rows)>8 and offset<100000:
        pages.append(_button("下一页",f"appeal_pending_{offset+8}",cid))
    if pages:
        buttons.append(pages)
    buttons.extend([[_button("刷新",f"appeal_pending_{offset}",cid)],
                    [_button("返回申诉设置","appeal_menu",cid)]])
    return ("📝 待处理申诉 · 请选择申请核对详情" if rows else "📝 当前没有可处理的申诉。"), InlineKeyboardMarkup(buttons)


def case_view(engine,cid,token):
    store=engine.storage.moderation
    row=store.case(token,int(time.time()))
    if (not row or row["chat_id"]!=cid or row["state"]!="pending" or not store.enabled(cid,"appeal")):
        return "申请已处理、已过期或不属于本群。", InlineKeyboardMarkup([
            [_button("返回申诉列表","appeal_pending_0",cid)]])
    text=(f"📝 待处理解封申请\n群组：{row['chat_title']}\n"
          f"申请人：{row['display_name']}（{row['user_id']}）\n原因：{row['reason']}\n"
          f"首通知：{delivery_label(row,admin=True)}")
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton("确认解封", callback_data=f"appeal:allow:{token}"),
         InlineKeyboardButton("维持封禁", callback_data=f"appeal:deny:{token}")],
        [_button("返回申诉列表","appeal_pending_0",cid)]])


async def permitted(engine, bot, cid, uid):
    return (engine.storage.has_group(cid) and engine.is_group_allowed(cid)
            and await live_admin(bot, cid, uid)
            and await module_allowed(engine, bot, cid, uid, "appeal", require_restrict=True))


async def handle_panel(engine, bot, query, action, cid):
    uid = query.from_user.id
    page = re.fullmatch(r"appeal_pending_([0-9]{1,6})",action)
    case = re.fullmatch(r"appeal_case_([0-9a-f]{16})",action)
    if action not in _ACTIONS and not page and not case:
        await query.answer("未知的申诉设置", show_alert=True)
        return
    if not await permitted(engine, bot, cid, uid):
        await query.answer("仅本群有封禁权限的现任管理员可设置。", show_alert=True)
        return
    chat = getattr(query.message, "chat", None)
    private = bool(chat and chat.type == "private" and chat.id == uid)
    if not private:
        if action != "appeal_menu" or not chat or chat.id != cid:
            await query.answer("请先从本群面板打开私聊申诉设置。", show_alert=True)
            return
        text, markup = build_view(engine, cid)
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except TelegramError:
            await query.answer("请先私聊机器人发送 /start，再打开申诉设置。", show_alert=True)
            return
        engine.clear_admin_input_state(uid, uid)
        await query.answer("已在私聊打开申诉设置。", show_alert=True)
        return

    engine.clear_admin_input_state(uid, uid)
    store = engine.storage.moderation
    route = store.route(cid)
    if page or case:
        text,markup=(pending_view(engine,cid,int(page[1])) if page
                     else case_view(engine,cid,case[1]))
        await query.answer("已打开申诉记录")
        try:
            await query.edit_message_text(text,reply_markup=markup)
        except TelegramError:
            await bot.send_message(uid,text,reply_markup=markup)
        return
    if action in _FIELDS:
        prompts = {
            "appeal_primary": "发送本群有封禁权限的主接收管理员 @用户名或数字 ID（对方须先私聊 Bot 发送 /start）。",
            "appeal_backup": "发送本群有封禁权限的备用接收管理员 @用户名或数字 ID（不得与主接收人相同）。",
            "appeal_delay": f"发送提醒时限（纯数字分钟，{MIN_REMINDER_MINUTES}～{MAX_REMINDER_MINUTES}；发送 0 关闭提醒）。",
            "appeal_cooldown": f"发送本群两次提醒的最短间隔（纯数字分钟，{MIN_COOLDOWN_MINUTES}～{MAX_COOLDOWN_MINUTES}）。",
        }
        gs = engine.get_group_settings(cid)
        try:
            sent = await bot.send_message(uid, f"📝 「{gs.chat_title or cid}」\n{prompts[action]}",
                reply_markup=InlineKeyboardMarkup([[_button("取消输入", "appeal_menu", cid)]]))
        except TelegramError:
            await query.answer("未能打开输入框，请重试。", show_alert=True)
            return
        engine.clear_owner_input_state(uid)
        engine.set_admin_input_state(uid, uid, cid, action, sent.message_id)
        await query.answer("已打开输入框")
        return

    notice = ""
    if action == "appeal_switch":
        enabled = not store.enabled(cid, "appeal")
        store.set_enabled(cid, "appeal", enabled)
        notice = "✅ 已开启申诉，由管理员确认是否解封。" if enabled else "✅ 已关闭申诉及申诉通知。"
    elif action == "appeal_clear_primary":
        store.set_route(cid, replace(route, primary_id=None))
        notice = "✅ 已清除主接收人。"
    elif action == "appeal_clear_backup":
        store.set_route(cid, replace(route, backup_id=None))
        notice = "✅ 已清除备用接收人。"
    elif action == "appeal_default":
        store.set_route(cid, replace(route, primary_id=None, backup_id=None))
        notice = "✅ 已恢复原有管理员通知方式。"
    await query.answer(notice or "申诉设置")
    text, markup = build_view(engine, cid, notice)
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except TelegramError:
        await bot.send_message(uid, text, reply_markup=markup)


async def receive_input(engine, bot, msg, uid, pending):
    cid = pending.target_group_id
    if (getattr(msg.chat, "type", None) != "private" or msg.chat.id != uid
            or not await permitted(engine, bot, cid, uid)):
        await msg.reply_text("⚠️ 本次申诉设置无效：仅现任本群管理员可在本人私聊修改。")
        return
    action = pending.field_name
    replied = getattr(msg, "reply_to_message", None)
    if replied and getattr(replied, "message_id", None) != pending.panel_msg_id:
        # Don't let replies to old/different group prompts change the new active setting.
        if (uid, uid) not in engine.pending_admin_input:
            engine.set_admin_input_state(uid, uid, cid, action, pending.panel_msg_id)
        await msg.reply_text("⚠️ 这不是当前输入框，请回复最新提示或直接发送当前需要填写的内容。")
        return
    raw = (msg.text or "").strip()
    store = engine.storage.moderation
    route = store.route(cid)
    error = ""
    updated = route
    if action in {"appeal_primary", "appeal_backup"}:
        try:
            recipient = await find_admin(bot, cid, raw)
        except TelegramError:
            recipient = None
        if not recipient or not await live_admin(bot, cid, recipient.id) or not await module_allowed(engine, bot, cid, recipient.id, "appeal", require_restrict=True):
            error = "未找到可实时核验且具有封禁权限的本群管理员。请重新发送 @用户名或数字 ID。"
        elif recipient.id == (route.backup_id if action == "appeal_primary" else route.primary_id):
            error = "主接收人与备用接收人不能相同，请重新发送。"
        else:
            prop = "primary_id" if action == "appeal_primary" else "backup_id"
            updated = replace(route, **{prop: recipient.id})
            if updated != route:
                # Verify the target has started this bot before binding. No case data is sent.
                if not await permitted(engine, bot, cid, uid) or store.route(cid) != route:
                    await msg.reply_text("⚠️ 权限或设置已变化，未保存。请重新打开申诉设置。")
                    return
                try:
                    await bot.send_message(recipient.id, f"管理员正在为群「{engine.get_group_settings(cid).chat_title or cid}」"
                                           "设置申诉通知接收人。申诉均由本群有权限的管理员决定。")
                except TelegramError:
                    error = "无法发私聊。请让该管理员先私聊 Bot 发送 /start；原设置未改。"
                if not error and (not await live_admin(bot, cid, recipient.id) or not await module_allowed(engine, bot, cid, recipient.id, "appeal", require_restrict=True)):
                    error = "管理员权限已变化，未保存。"
            notice = f"✅ {'主' if action == 'appeal_primary' else '备用'}接收人已保存：管理员 ID {recipient.id}。"
    elif action in {"appeal_delay", "appeal_cooldown"}:
        val = int(raw) if re.fullmatch(r"[0-9]{1,5}", raw) else -1
        if action == "appeal_delay":
            if val and not MIN_REMINDER_MINUTES <= val <= MAX_REMINDER_MINUTES:
                error = f"提醒时限应为 {MIN_REMINDER_MINUTES}～{MAX_REMINDER_MINUTES} 分钟或 0（关闭）。"
            else:
                updated = replace(route, reminder_minutes=val,
                    reminder_since=route.reminder_since if route.reminder_minutes and val
                    else int(time.time()) if val else 0)
                notice = f"✅ 未处理提醒已设为 {val} 分钟。" if val else "✅ 未处理提醒已关闭。"
        else:
            if not MIN_COOLDOWN_MINUTES <= val <= MAX_COOLDOWN_MINUTES:
                error = f"提醒间隔应为 {MIN_COOLDOWN_MINUTES}～{MAX_COOLDOWN_MINUTES} 分钟。"
            else:
                updated = replace(route, cooldown_minutes=val)
                notice = f"✅ 本群提醒间隔已保存：{val} 分钟。"
    else:
        error = "未知输入。请重新打开申诉设置。"

    if not await permitted(engine, bot, cid, uid) or store.route(cid) != route:
        await msg.reply_text("⚠️ 权限或设置已变化，未保存。请重新打开申诉设置。")
        return
    if error:
        if (uid, uid) not in engine.pending_admin_input:
            engine.set_admin_input_state(uid, uid, cid, action, pending.panel_msg_id)
        await msg.reply_text("⚠️ " + error,
            reply_markup=InlineKeyboardMarkup([[_button("取消输入", "appeal_menu", cid)]]))
        return
    store.set_route(cid, updated)
    # Direct receipt for every field, not just editing an older panel.
    text, markup = build_view(engine, cid)
    await msg.reply_text(f"{notice}\n\n{text}", reply_markup=markup)
