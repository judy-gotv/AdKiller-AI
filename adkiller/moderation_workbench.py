"""Private per-group moderation queue, reports, reviewed cleanup and member status."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from .module_roles import module_allowed
from .appeals import MAX_AGE, can_retry_notice, delivery_label
from .workbench_store import MAX_BATCH, PAGE, WorkbenchStore, _target, _ts, now

WORKBENCH_PATTERN = r"^wb:(?:mine|[a-z]{2,12}:-?[0-9]{1,19}(?::[0-9a-f]{1,19})?)$"
GROUPS = {"group", "supergroup"}
ACTIONS = {
    "clean": "删除相同广告副本（不封禁）",
    "ban": "确认并批量封禁下列举报对象",
    "allow": "确认并批量解封下列申诉对象",
    "reset": "重置群主题、AI 分数阈值和本地关键词规则（不改白名单）",
}
logger = logging.getLogger(__name__)


def available(engine, cid: int) -> bool:
    from .ops_v22 import pilot_enabled

    return engine.is_group_allowed(cid) and pilot_enabled(engine, cid, "workbench")


def _cb(action: str, cid: int, arg=None) -> str:
    return f"wb:{action}:{cid}" + (f":{arg}" if arg is not None else "")


def _btn(label, action, cid, arg=None):
    return InlineKeyboardButton(label, callback_data=_cb(action, cid, arg))


def _kb(rows):
    return InlineKeyboardMarkup(rows)


def _back(cid: int):
    return [_btn("↩ 审核工作台", "home", cid)]


def _msg_link(cid: int, mid: int) -> str | None:
    cid_str = str(cid)
    return f"https://t.me/c/{cid_str[4:]}/{mid}" if cid_str.startswith("-100") else None


def _human_admin(member, *, delete=False, restrict=False) -> bool:
    user = getattr(member, "user", None)
    if not user or getattr(user, "is_bot", False):
        return False
    if member.status == "creator":
        return True
    if member.status != "administrator":
        return False
    can_delete = bool(getattr(member, "can_delete_messages", False))
    can_restrict = bool(getattr(member, "can_restrict_members", False))
    if not delete and not restrict:
        return can_delete or can_restrict
    return (can_delete or not delete) and (can_restrict or not restrict)


async def _member(bot, cid: int, uid: int):
    try:
        return await bot.get_chat_member(cid, uid)
    except TelegramError:
        return None


def _batch_module(kind):
    return "appeal" if kind == "allow" else "config" if kind == "reset" else "review"


class Workbench:
    def __init__(self, engine):
        self.engine = engine
        self.store = WorkbenchStore(engine.storage.conn)
        engine.storage.workbench = self.store
        self.store.group_available = lambda cid: available(engine, cid)
        self._releasing: set[str] = set()
        # A process restart cannot establish whether the last Telegram RPC succeeded.
        with self.store.conn:
            self.store.conn.execute(
                """UPDATE wb_batches SET state='interrupted',result='操作中途重启；请核对群状态，系统未自动重试。'
                    WHERE state='executing'"""
            )

    async def admin(self, bot, cid: int, uid: int, *, delete=False, restrict=False, module="review") -> bool:
        if not available(self.engine, cid):
            return False
        member = await _member(bot, cid, uid)
        return _human_admin(member, delete=delete, restrict=restrict) and await module_allowed(
            self.engine, bot, cid, uid, module, member=member, require_delete=delete, require_restrict=restrict)

    async def can_target(self, bot, cid: int, uid: int) -> bool:
        if uid < 0:
            try:
                group = await bot.get_chat(cid)
            except TelegramError:
                return False
            return uid != cid and uid != getattr(group, "linked_chat_id", None)
        if uid == 0 or self.engine.is_owner(uid) or self.engine.storage.is_trusted(cid, uid):
            return False
        member = await _member(bot, cid, uid)
        return bool(member and member.status not in {"administrator", "creator"}
                    and not getattr(getattr(member, "user", None), "is_bot", True))

    async def notify(self, bot, cid: int, text: str, action_rows, *, exclude=0, restrict=False, delete=False, module="review"):
        try:
            admins = await bot.get_chat_administrators(cid)
        except TelegramError:
            return False
        users = [m.user.id for m in admins
                 if _human_admin(m, restrict=restrict, delete=delete) and m.user.id != exclude]
        bound = self.engine.get_group_settings(cid).log_chat_id
        users.sort(key=lambda uid: uid != bound)
        for uid in users:
            if not await module_allowed(self.engine, bot, cid, uid, module, require_delete=delete, require_restrict=restrict):
                continue
            try:
                await bot.send_message(uid, text, reply_markup=_kb(action_rows))
                return True
            except TelegramError:
                continue
        return False

    def build_home(self, cid: int, *, review=True, appeal=True, config=True):
        dup = self.engine.storage.moderation.enabled(cid, "v22_dupes")
        off = self.engine.storage.moderation.enabled(cid, "v22_reports_off")
        group = self.engine.get_group_settings(cid)
        rows = []
        if review:
            rows.extend([
                [_btn("待审消息 / 举报", "reports", cid, 0)],
                [_btn("近期审核记录", "logs", cid, 0), _btn("活跃处罚", "penalties", cid, 0)],
                [_btn("相同广告待清理", "dupes", cid)],
                [_btn(f"群友举报：{'关' if off else '开'}", "togrpt", cid),
                 _btn(f"副本跟踪：{'开' if dup else '关'}", "togdup", cid)],
            ])
        if appeal:
            rows.append([_btn("待处理申诉", "appeals", cid, 0)])
        if review or appeal or config:
            rows.extend([[_btn("双人审批", "batches", cid)], [_btn("批量操作入口", "bulk", cid)]])
        rows.append([InlineKeyboardButton("⬅️ 日志与申诉", callback_data=f"cfg:cat_audit:{cid}"),
                     InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")])
        return f"🛡 审核工作台 · {group.chat_title or cid}\n查看已授权模块；举报次数不会自动触发处罚。", _kb(rows)

    def build_reports(self, cid: int, offset: int):
        items = self.store.get_reports(cid, offset)
        rows = [[_btn(f"#{r['mid']} · {'举报' if r['source']=='report' else '系统复核'} · {r['preview'][:26]}",
                      "item", cid, r["mid"])] for r in items[:PAGE]]
        text = "📥 待审消息\n未发现待处理记录。" if not rows else "📥 待审消息\n点开一条查看原因和操作。"
        rows.extend(self.pages("reports", cid, offset, len(items) > PAGE))
        return text, _kb(rows + [_back(cid)])

    def build_item(self, cid: int, mid: int):
        item = self.store.get_queue(cid, mid)
        if not item:
            return "未找到这条待审消息。", _kb([_back(cid)])
        rows = []
        if (url := _msg_link(cid, mid)):
            rows.append([InlineKeyboardButton("打开群内原消息", url=url)])
        if item["state"] == "open":
            rows.extend([
                [_btn("确认广告：仅删除这条", "qdelete", cid, mid)],
                [_btn("正常 / 关闭", "dismiss", cid, mid)],
            ])
        state = {"open": "待审", "deleted": "已删除", "dismissed": "正常 / 已关闭", "edited": "已编辑，需重新核实",
                 "resolving": "操作中或状态待核对", "banned": "已通过双人审核封禁"}
        return (f"待审消息 #{mid} · {state.get(item['state'], item['state'])}\n"
                f"发送者 ID：{item['target']}\n举报人数：{item['reports']}（不触发自动处罚）\n"
                f"摘要：{item['preview']}\n来源：{item['reason']}"), _kb(rows + [_back(cid)])

    def build_appeals(self, cid: int, offset: int):
        rows = self.store.conn.execute(
            """SELECT * FROM ban_appeals WHERE chat_id=? AND state='pending' AND created_at>=?
               ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?""",
            (cid, now() - MAX_AGE, PAGE + 1, offset),
        ).fetchall() if self.engine.storage.moderation.enabled(cid, "appeal") else []
        buttons = [[_btn(f"{r['display_name'][:18]} · {'已通知' if r['notified'] or r['reminder_state'] == 'sent' else '通知待核实'}", "appeal", cid, r["token"])]
                   for r in rows[:PAGE]]
        buttons.extend(self.pages("appeals", cid, offset, len(rows) > PAGE))
        return ("📝 待处理申诉" if rows else "📝 没有待处理申诉。"), _kb(buttons + [_back(cid)])

    def build_appeal(self, cid: int, token: str):
        r = self.engine.storage.moderation.case(token, now())
        if (not r or r["chat_id"] != cid or r["state"] != "pending"
                or not self.engine.storage.moderation.enabled(cid, "appeal")):
            return "这个申诉已经处理、已过期或未开启。", _kb([_back(cid)])
        return (f"📝 解封申请\n申请人：{r['display_name']}（{r['user_id']}）\n原因：{r['reason']}\n"
                f"首通知：{delivery_label(r, admin=True)}",
                _kb([[InlineKeyboardButton("确认解封", callback_data=f"appeal:allow:{token}"),
                      InlineKeyboardButton("维持封禁", callback_data=f"appeal:deny:{token}")], _back(cid)]))

    def build_logs(self, cid: int, offset: int):
        rows = self.store.conn.execute(
            """SELECT a.*, f.admin_id AS marked FROM action_logs a LEFT JOIN wb_false_positives f
               ON f.chat_id=a.chat_id AND f.log_id=a.id WHERE a.chat_id=? ORDER BY a.id DESC LIMIT ? OFFSET ?""",
            (cid, PAGE + 1, offset),
        ).fetchall()
        buttons = [[_btn(f"{'✎' if r['marked'] else '○'} #{r['id']} · {r['display_name'][:15]} · {r['score']}分",
                         "log", cid, r["id"])] for r in rows[:PAGE]]
        buttons.extend(self.pages("logs", cid, offset, len(rows) > PAGE))
        return ("📚 近期审核记录" if rows else "📚 暂无审核记录。"), _kb(buttons + [_back(cid)])

    def get_log(self, cid, lid):
        return self.store.conn.execute(
            """SELECT a.*, f.admin_id AS marked FROM action_logs a LEFT JOIN wb_false_positives f
               ON f.chat_id=a.chat_id AND f.log_id=a.id WHERE a.chat_id=? AND a.id=?""",
            (cid, lid),
        ).fetchone()

    def build_log(self, cid: int, lid: int):
        r = self.get_log(cid, lid)
        if not r:
            return "该审核记录不存在。", _kb([_back(cid)])
        buttons = [] if r["marked"] else [[_btn("标记误判（不加入白名单）", "false", cid, lid)]]
        uid = r["user_id"]
        if uid and not r["dry_run"]:
            for kind in ("mute", "ban"):
                p = self.store.penalty(cid, uid, kind)
                if p and p["updated"] >= int(r["created_at"]) and (p["expires"] == 0 or p["expires"] > now()):
                    buttons.append([_btn("查看当前禁言" if kind == "mute" else "查看当前封禁",
                                         "penalty", cid, p["token"])])
        text = (f"审核记录 #{lid} · {'未自动处置 / 试运行' if r['dry_run'] else r['trigger_type']}\n"
                f"发送者：{r['display_name'][:120]}\n风险分：{r['score']}\n"
                f"原因：{r['reason'][:420]}\n内容摘要：{r['preview'][:250]}\n"
                f"{'已标记误判，未自动入白。' if r['marked'] else ''}")
        return text, _kb(buttons + [_back(cid)])

    def build_penalties(self, cid: int, offset: int):
        rows = self.store.conn.execute(
            """SELECT * FROM wb_penalty WHERE chat_id=? AND (expires=0 OR expires>?)
               ORDER BY updated DESC,uid DESC LIMIT ? OFFSET ?""", (cid, now(), PAGE + 1, offset),
        ).fetchall()
        buttons = [[_btn(f"{'禁言' if r['kind']=='mute' else '封禁'} · 用户 {r['uid']}",
                         "penalty", cid, r["token"])] for r in rows[:PAGE]]
        buttons.extend(self.pages("penalties", cid, offset, len(rows) > PAGE))
        return ("活跃处罚记录 · 操作前仍会核验 Telegram 的实际状态。" if rows else "没有活跃处罚记录。"), _kb(buttons + [_back(cid)])

    def build_penalty(self, cid: int, token: str):
        r = self.store.conn.execute(
            "SELECT * FROM wb_penalty WHERE chat_id=? AND token=?", (cid, token),
        ).fetchone()
        if not r or (r["expires"] > 0 and r["expires"] <= now()):
            return "这个处罚记录已变更或已到期。", _kb([_back(cid)])
        mute = r["kind"] == "mute"
        due = datetime.fromtimestamp(r["expires"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if r["expires"] else "无预设到期时间"
        label = "禁言" if mute else "封禁"
        text = f"用户 {r['uid']} · {label}\n原因：{r['reason']}\n到期：{due}\n解除不会加入白名单。"
        return text, _kb([[_btn(f"确认解除{label}", "unmute" if mute else "unban", cid, r["token"])], _back(cid)])

    def build_dupes(self, cid: int):
        if not self.engine.storage.moderation.enabled(cid, "v22_dupes"):
            return "副本跟踪未开启。可回工作台开启；只保存符合条件的指纹，不复制普通聊天内容。", _kb([_back(cid)])
        hits = self.store.duplicates(cid)
        rows = [[_btn(f"#{r['mid']} · 上限 {min(r['n'], MAX_BATCH)} 个候选", "copies", cid, r["mid"])] for r in hits]
        return ("🗑 相同广告副本\n只匹配已确认广告的完全相同文本。先检查原消息；批次只删除，不封禁。"
                if rows else "🗑 没有可预览的相同文本副本。"), _kb(rows + [_back(cid)])

    def build_batches(self, cid: int, modules=("review","appeal","config")):
        rows = [r for r in self.store.active_batches(cid) if _batch_module(r["kind"]) in modules]
        state = {"pending": "待第二人", "executing": "执行中", "done": "完成", "partial": "需核对",
                 "interrupted": "已中断需核对", "cancelled": "已撤回"}
        buttons = [[_btn(f"{state.get(r['state'],r['state']) if r['expires']>now() or r['state']!='pending' else '已过期'} · "
                         f"{ACTIONS[r['kind']][:15]}", "batch", cid, r["token"])] for r in rows]
        return "👥 双人审批 · 最近记录", _kb(buttons + [_back(cid)])

    def render_batch(self, r):
        cid, kind, payload = r["chat_id"], r["kind"], json.loads(r["payload"])
        text = f"👥 双人审批 · {ACTIONS[kind]}\n发起管理员：{r['proposer']}\n"
        if kind == "ban":
            text += "执行封禁时，Telegram 可能同时撤回该成员先前的消息。\n"
        if kind == "clean" and payload:
            preview = self.store.confirmed_preview(cid, payload[0]["fingerprint"])
            text += f"已确认广告的摘要：{preview or '存档已失效，请核对原消息。'}\n"
        buttons = []
        if kind == "reset":
            text += (f"群主题：{payload['group_topic'] or '（空）'} → （空）\n"
                     f"AI 阈值：{payload['spam_score']} → 80\n"
                     f"本地规则：{'开启' if payload['local_rules_enabled'] else '关闭'} → 关闭\n")
        else:
            minimum = 2 if kind in {"ban", "allow"} else 1
            for index, item in enumerate(payload):
                row = []
                if kind in {"clean", "ban"}:
                    text += f"• #{item['mid']} · 用户 {item['uid']}\n"
                    if (url := _msg_link(cid, item["mid"])):
                        row.append(InlineKeyboardButton(f"核对消息 #{item['mid']}", url=url))
                else:
                    text += f"• 用户 {item['uid']} · {item['name'][:25]}\n"
                if r["state"] == "preview" and len(payload) > minimum:
                    row.append(_btn(f"排除第 {index+1} 项", "remove", cid, f"{r['token']}{len(payload):x}{index:x}"))
                if row:
                    buttons.append(row)
        if r["expires"] > now() and r["state"] == "preview":
            buttons.append([_btn("确认清单，提交第二管理员", "request", cid, r["token"])])
        elif r["expires"] > now() and r["state"] == "pending":
            buttons.append([_btn("以第二位管理员身份批准", "approve", cid, r["token"])])
            text += "⚠️ 批准后立即执行；仅有相应实时权限且不同于发起人的群管理可以批准。\n"
        elif r["state"] in {"preview","pending"}:
            text += "请求已过期，未执行。\n"
        if r["state"] in {"preview","pending"}:
            buttons.append([_btn("撤回（发起人）", "cancel", cid, r["token"])])
        if r["approver"]:
            text += f"批准管理员：{r['approver']}\n"
        if r["result"]:
            text += r["result"]
        return text, _kb(buttons + [_back(cid)])

    @staticmethod
    def pages(action, cid, offset, more):
        row = []
        if offset:
            row.append(_btn("上一页", action, cid, max(0, offset - PAGE)))
        if more:
            row.append(_btn("下一页", action, cid, offset + PAGE))
        return [row] if row else []

    async def review_report(self, bot, q, cid: int, mid: int, uid: int, delete: bool):
        row = self.store.get_queue(cid, mid)
        if not row or row["state"] != "open" or row["created"] < now() - MAX_AGE:
            await q.answer("待审项已处理、已过期或消息改过。", show_alert=True)
            return
        if not delete:
            if not await self.admin(bot, cid, uid):
                await q.answer("审核权限已变化。", show_alert=True)
                return
            if not self.store.transition(cid, mid, "open", "dismissed", uid, row["snapshot"]):
                await q.answer("待审项已变更。", show_alert=True)
                return
        else:
            if not await self.admin(bot, cid, uid, delete=True):
                await q.answer("没有实时的本群删消息权限。", show_alert=True)
                return
            if not await self.can_target(bot, cid, row["target"]):
                await q.answer("发送者受保护或无法核实，未删除。", show_alert=True)
                return
            if not await self.admin(bot, cid, uid, delete=True):
                await q.answer("审核权限已变化。", show_alert=True)
                return
            if not self.store.transition(cid, mid, "open", "resolving", uid, row["snapshot"]):
                await q.answer("待审项已变更。", show_alert=True)
                return
            try:
                if not await bot.delete_message(cid, mid):
                    raise TelegramError("deletion rejected")
            except TelegramError:
                self.store.transition(cid, mid, "resolving", "open", uid, row["snapshot"])
                await q.answer("未确认删除成功，请核对群内消息和权限。", show_alert=True)
                return
            self.store.transition(cid, mid, "resolving", "deleted", uid, row["snapshot"])
            self.store.clear_message(cid, mid)
            if self.engine.storage.moderation.enabled(cid, "v22_dupes"):
                self.store.confirm_snapshot(row)
        await _edit(q, self.build_item(cid, mid))

    async def release_penalty(self, bot, q, cid: int, uid: int, action: str, token: str):
        if token in self._releasing:
            await q.answer("这笔处罚正在处理。", show_alert=True)
            return
        self._releasing.add(token)
        try:
            await self._release_penalty(bot, q, cid, uid, action, token)
        finally:
            self._releasing.discard(token)

    async def _release_penalty(self, bot, q, cid: int, uid: int, action: str, token: str):
        kind = "mute" if action == "unmute" else "ban"
        if not await self.admin(bot, cid, uid, restrict=True, module="appeal" if kind == "ban" else "review"):
            await q.answer("没有实时的本群解封权限。", show_alert=True)
            return
        row = self.store.conn.execute(
            "SELECT * FROM wb_penalty WHERE chat_id=? AND kind=? AND token=?", (cid, kind, token),
        ).fetchone()
        if not row or (row["expires"] > 0 and row["expires"] <= now()):
            await q.answer("原处罚已结束或已变化。", show_alert=True)
            return
        target = row["uid"]
        member = await _member(bot, cid, target)
        status_is_current = _current(member, kind, row["expires"])
        try:
            # Check the exact recording again after asynchronous chat lookups to reject stale buttons.
            group = await bot.get_chat(cid) if kind == "mute" and status_is_current else None
            if not await self.admin(bot, cid, uid, restrict=True, module="appeal" if kind == "ban" else "review"):
                await q.answer("模块权限已变化。", show_alert=True)
                return
            p = self.store.penalty(cid, target, kind)
            if not status_is_current or not p or p["token"] != token:
                await q.answer("Telegram 当前处罚和记录不吻合，未修改。", show_alert=True)
                return
            if kind == "mute":
                perms = getattr(group, "permissions", None)
                ok = perms is not None and await bot.restrict_chat_member(cid, target, permissions=perms)
            else:
                ok = await bot.unban_chat_member(cid, target, only_if_banned=True)
            if not ok:
                raise TelegramError("release rejected")
        except TelegramError:
            await q.answer("Telegram 操作未确认成功，请核对状态。", show_alert=True)
            return
        self.store.clear_penalty(cid, target, kind, token)
        if kind == "ban":
            self.engine.storage.moderation.invalidate(cid, target)
        await _edit(q, ("✅ 已撤销记录对应的处罚；未加入白名单。", _kb([_back(cid)])))

    async def batch_preview(self, bot, q, cid: int, uid: int, kind: str, ref=0):
        need_delete = kind == "clean"
        need_restrict = not need_delete
        if not await self.admin(bot, cid, uid, delete=need_delete, restrict=need_restrict, module=_batch_module(kind)):
            await q.answer("当前没有此批次所需的本群权限。", show_alert=True)
            return
        if kind in {"ban", "clean"} and self.engine.get_group_settings(cid).dry_run:
            await q.answer("试运行模式下不执行批量封禁或删消息。", show_alert=True)
            return
        if kind == "clean":
            enabled = self.engine.storage.moderation.enabled(cid, "v22_dupes")
            payload = self.store.recent_copies(cid, ref) if enabled else []
            payload = [p for p in payload if await self.can_target(bot, cid, p["uid"])]
        elif kind == "ban":
            payload = []
            records = self.store.conn.execute(
                """SELECT * FROM wb_queue WHERE chat_id=? AND state='open' AND source='report'
                   AND target>0 AND updated>=? ORDER BY updated DESC, mid DESC LIMIT 15""",
                (cid, now() - 86400),
            ).fetchall()
            seen = set()
            for r in records:
                if r["target"] in seen:
                    continue
                seen.add(r["target"])
                if await self.can_target(bot, cid, r["target"]):
                    payload.append({"mid": r["mid"], "uid": r["target"], "snapshot": r["snapshot"]})
                if len(payload) >= 5:
                    break
        elif kind == "allow":
            payload = []
            if self.engine.storage.moderation.enabled(cid, "appeal"):
                rows = self.store.conn.execute(
                    """SELECT * FROM ban_appeals WHERE chat_id=? AND state='pending' AND created_at>=?
                       ORDER BY created_at DESC,rowid DESC LIMIT 10""", (cid, now() - MAX_AGE),
                ).fetchall()
                for r in rows:
                    if await self.can_target(bot, cid, r["user_id"]):
                        payload.append({"uid": r["user_id"], "token": r["token"], "name": r["display_name"]})
                    if len(payload) >= 5:
                        break
        else:
            payload = self.rules_snapshot(cid)
        if not payload or (kind in {"ban", "allow"} and len(payload) < 2):
            await q.answer("没有足够的可操作候选；单条请从对应记录进入。", show_alert=True)
            return
        if not await self.admin(bot, cid, uid, delete=need_delete, restrict=need_restrict, module=_batch_module(kind)):
            await q.answer("模块权限已变化。", show_alert=True)
            return
        await _edit(q, self.render_batch(self.store.new_batch(cid, kind, payload, uid)))

    def rules_snapshot(self, cid):
        group = self.engine.get_group_settings(cid)
        return {k: getattr(group, k) for k in ("group_topic", "local_rules_enabled", "spam_score")}

    async def execute_batch(self, bot, r, approver):
        summary = []
        cid, kind = r["chat_id"], r["kind"]
        payload = json.loads(r["payload"])
        async def still_permitted():
            opts = {"delete": kind == "clean", "restrict": kind != "clean", "module": _batch_module(kind)}
            if not await self.admin(bot, cid, approver, **opts):
                return False
            if not await self.admin(bot, cid, r["proposer"], **opts):
                return False
            if not await self.admin(bot, cid, approver, **opts):
                return False
            if kind in {"ban", "clean"} and self.engine.get_group_settings(cid).dry_run:
                return False
            if kind == "clean":
                return self.engine.storage.moderation.enabled(cid, "v22_dupes")
            if kind == "allow":
                return self.engine.storage.moderation.enabled(cid, "appeal")
            return True

        if kind == "reset":
            if r["expires"] <= now() or not await still_permitted():
                return "审批权限或开关已改变，没有重置。", "partial"
            if self.rules_snapshot(cid) != payload:
                return "规则已变化，没有重置。", "partial"
            group = self.engine.get_group_settings(cid)
            group.group_topic = ""
            group.spam_score = 80
            group.local_rules_enabled = False
            self.engine.storage.save_group(group)
            return "已重置预览中的三个字段。", "done"
        if kind == "clean" and not self.engine.storage.moderation.enabled(cid, "v22_dupes"):
            return "副本跟踪已关闭，没有删除。", "partial"
        if kind == "allow" and not self.engine.storage.moderation.enabled(cid, "appeal"):
            return "申诉已关闭，没有执行解封。", "partial"
        success = 0
        for item in payload[:MAX_BATCH]:
            ident = item.get("mid", item["uid"])
            if r["expires"] <= now():
                summary.append(f"{ident}：请求过期")
                continue
            if not await self.can_target(bot, cid, item["uid"]):
                summary.append(f"{ident}：受保护或无法核实")
                continue
            if not await still_permitted():
                summary.append(f"{ident} 起：权限或开关已改变，停止后续操作")
                break
            queue = None
            appeal = None
            if kind == "clean":
                if not self.store.match_copy(cid, item):
                    summary.append(f"{ident}：内容已变、更旧或已删除")
                    continue
            elif kind == "ban":
                queue = self.store.get_queue(cid, item["mid"])
                if (not queue or queue["target"] != item["uid"]
                        or not self.store.transition(cid, item["mid"], "open", "resolving", approver, item["snapshot"])):
                    summary.append(f"{ident}：待审消息已变化")
                    continue
            elif kind == "allow":
                appeal = self.engine.storage.moderation.case(item["token"], now())
                if (not appeal or appeal["chat_id"] != cid or appeal["user_id"] != item["uid"]
                        or not self.engine.storage.moderation.acquire(item["token"], "pending", now())):
                    summary.append(f"{ident}：申诉已变化")
                    continue
            try:
                if kind == "clean":
                    ok = await bot.delete_message(cid, item["mid"])
                elif kind == "ban":
                    ok = await bot.ban_chat_member(cid, item["uid"], revoke_messages=True)
                else:
                    ok = await bot.unban_chat_member(cid, item["uid"], only_if_banned=True)
                if not ok:
                    raise TelegramError("action rejected")
            except TelegramError:
                if queue:
                    self.store.transition(cid, item["mid"], "resolving", "open", approver, item["snapshot"])
                if appeal:
                    self.engine.storage.moderation.decide(item["token"], None)
                summary.append(f"{ident}：Telegram 未确认")
                continue
            success += 1
            summary.append(f"{ident}：完成")
            if kind == "clean":
                self.store.clear_message(cid, item["mid"])
            elif kind == "ban":
                self.store.transition(cid, item["mid"], "resolving", "banned", approver, item["snapshot"])
                self.store.record_penalty(cid, item["uid"], "ban", 0, "两名群管理员确认举报")
                self.engine.storage.inc_metric(cid, "bans")
                try:
                    from .appeals import record_ban

                    await record_ban(self.engine, bot, self.engine.get_group_settings(cid), item["uid"],
                                     f"用户 {item['uid']}", "两名群管理员确认举报")
                except TelegramError:
                    pass
            else:
                self.engine.storage.moderation.decide(item["token"], "allowed")
                self.store.clear_penalty(cid, item["uid"], "ban")
                try:
                    await bot.send_message(item["uid"], f"「{appeal['chat_title']}」申诉已批准，可以自行重新入群。")
                except TelegramError:
                    pass
        return f"结果：确认完成 {success}/{len(payload)}。\n" + "\n".join(summary), ("done" if success == len(payload) else "partial")

    async def batch_action(self, bot, q, cid: int, uid: int, action: str, token: str):
        row = self.store.batch(cid, token)
        if not row:
            await q.answer("此审批不存在。", show_alert=True)
            return
        if not await self.admin(bot, cid, uid, module=_batch_module(row["kind"])):
            await q.answer("没有该批次模块权限。", show_alert=True)
            return
        if action == "batch":
            await _edit(q, self.render_batch(row))
            return
        if action == "cancel":
            if not self.store.cancel_batch(row, uid):
                await q.answer("只有发起者可撤回尚未执行的审批。", show_alert=True)
                return
        else:
            need_delete = row["kind"] == "clean"
            opts = {"delete": need_delete, "restrict": not need_delete, "module": _batch_module(row["kind"])}
            if not await self.admin(bot, cid, uid, **opts):
                await q.answer("当前没有此审批所需的本群权限。", show_alert=True)
                return
            if action == "request":
                if not self.store.request_batch(row, uid):
                    await q.answer("只有发起人可确认有效的预览。", show_alert=True)
                    return
                group = self.engine.get_group_settings(cid)
                informed = await self.notify(
                    bot, cid, f"👥 「{group.chat_title or cid}」有待第二位管理员复核的批次。打开清单后再决定。",
                    [[_btn("查看批次清单", "batch", cid, token)]], exclude=uid, **opts,
                )
                await _edit(q, self.render_batch(self.store.batch(cid, token)),
                            "已通知另一名管理员。" if informed else "已排队；其他管理员可从面板打开。")
                return
            if uid == row["proposer"]:
                await q.answer("必须由另一位有对应权限的管理员批准。", show_alert=True)
                return
            if not await self.admin(bot, cid, row["proposer"], **opts):
                await q.answer("发起人的权限已失效，未执行。", show_alert=True)
                return
            if not self.store.acquire_batch(row, uid):
                await q.answer("此申请已执行、已撤回或过期。", show_alert=True)
                return
            await q.answer("审批通过，正在逐项核对。")
            try:
                result, state = await self.execute_batch(bot, row, uid)
            except Exception:
                logger.exception("Workbench batch %s interrupted", token)
                result, state = "操作中断，请核对群状态。系统不会自动重试。", "interrupted"
            self.store.finish_batch(row, result, state)
            view = self.render_batch(self.store.batch(cid, token))
            await _edit_after_answer(q, view)
            return
        await _edit(q, self.render_batch(self.store.batch(cid, token)))


async def _edit(q, view, answer=None):
    await q.answer(answer)
    await _edit_after_answer(q, view)


async def _edit_after_answer(q, view):
    try:
        await q.edit_message_text(view[0], reply_markup=view[1], disable_web_page_preview=True)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).casefold():
            raise


def _current(member, kind: str, expires: int) -> bool:
    if member is None:
        return False
    at = _ts(getattr(member, "until_date", None))
    if kind == "ban":
        return member.status == "kicked" and ((expires == 0 and at == 0) or (expires > now() and abs(at - expires) < 5))
    return (member.status == "restricted" and getattr(member, "is_member", False)
            and getattr(member, "can_send_messages", None) is False
            and ((expires == 0 and at == 0) or (expires > now() and abs(at - expires) < 5)))


def _service(context):
    return context.application.bot_data["workbench"]


async def observe_workbench_message(update, context) -> None:
    """Run before moderation; an edited message invalidates previous exact-text previews."""
    msg = update.effective_message
    w = _service(context)
    if not getattr(w.engine,"review_current",lambda: True)():
        return
    samples = context.application.bot_data.get("sample_actions")
    if samples and msg and msg.chat.type in GROUPS:
        samples.observe(msg)
    if not msg or msg.chat.type not in GROUPS or not available(w.engine, msg.chat.id):
        return
    if (getattr(msg, "text", None) or "").startswith("/") and not getattr(msg, "edit_date", None):
        return
    w.store.observe_message(msg)


async def cmd_member_report(update, context) -> None:
    w = _service(context)
    msg, user = update.effective_message, update.effective_user
    if not msg or msg.chat.type not in GROUPS or not user or getattr(user, "is_bot", False) or context.args:
        return
    if getattr(msg, "sender_chat", None):
        return
    cid = msg.chat.id
    w.engine.mark_command_handled(cid, msg.message_id)
    if not available(w.engine, cid) or w.engine.storage.moderation.enabled(cid, "v22_reports_off"):
        await msg.reply_text("此群暂未启用成员举报。")
        return
    target = getattr(msg, "reply_to_message", None)
    if not target:
        await msg.reply_text("请回复要举报的群消息，再发送 /report。")
        return
    if (getattr(target.chat, "id", None) != cid or getattr(target, "is_automatic_forward", False)
            or not _target(target) or _target(target) == user.id
            or not await w.can_target(context.bot, cid, _target(target))):
        await msg.reply_text("不能举报这条消息，或暂时无法核实。")
        return
    at = now()
    state = w.store.submit_report(target, user.id, at)
    if state == "limited":
        await msg.reply_text("今日举报次数已用完。")
        return
    if state in {"closed", "invalid"}:
        await msg.reply_text("这条消息已处理或已变更。")
        return
    if w.store.claim_notice(cid, target.message_id, at):
        gs = w.engine.get_group_settings(cid)
        sent = await w.notify(
            context.bot, cid, f"📣 「{gs.chat_title or cid}」有成员举报。此消息尚未自动处罚，详情请打开审核工作台。",
            [[_btn("查看待审消息", "item", cid, target.message_id)]], delete=True,
        )
        if sent:
            w.store.note_notice(cid, target.message_id)
    # A Telegram reply-command itself is initially visible in the group; never
    # echo its target, reporter details or review outcome into the group.
    gs = w.engine.get_group_settings(cid)
    if not gs.dry_run:
        try:
            await context.bot.delete_message(cid, msg.message_id)
        except TelegramError:
            pass
    try:
        await context.bot.send_message(
            user.id, "已记录，等待管理员核实。" if state == "accepted" else "你已经举报过这条消息；已合并。",
        )
    except TelegramError:
        pass  # Members who have not opened the bot can still report successfully.



async def cmd_my_status(update, context) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or msg.chat.type != "private" or not user or msg.chat.id != user.id:
        return
    w = _service(context)
    text, markup = await _my_status_view(w, context.bot, user.id)
    await msg.reply_text(text, reply_markup=markup)


async def _my_status_view(w, bot, uid):
    now_at = now()
    appeal_store = w.engine.storage.moderation
    appeals = {r["chat_id"]: r for r in reversed(appeal_store.for_user(uid, now_at))
               if available(w.engine, r["chat_id"]) and appeal_store.enabled(r["chat_id"], "appeal")}
    lines, buttons = [], []
    own = [p for p in w.store.own_status(uid) if available(w.engine, p["chat_id"])]
    groups = set(appeals) | {p["chat_id"] for p in own}
    limit = asyncio.Semaphore(5)

    async def member_in(cid):
        async with limit:
            return cid, await _member(bot, cid, uid)

    members = dict(await asyncio.gather(*(member_in(cid) for cid in groups)))
    for p in own:
        cid, kind, title = p["chat_id"], p["kind"], p["chat_title"] or p["chat_id"]
        member = members[cid]
        if member is None:
            state = "暂时无法核实 Telegram 当前状态"
        elif _current(member, kind, p["expires"]):
            if kind == "mute":
                end = datetime.fromtimestamp(p["expires"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if p["expires"] else "无预设到期时间"
                state = f"当前禁言，到期：{end}"
            else:
                state = "当前封禁"
                if p["expires"]:
                    end = datetime.fromtimestamp(p["expires"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    state += f"，到期：{end}"
        else:
            continue
        if kind == "ban" and cid in appeals:
            continue  # Appeal section combines the live ban and appeal state.
        lines.append(f"• {title}：{state}")
    labels = {"new": "尚未申请", "pending": "等待管理员处理", "allowed": "已批准解封", "denied": "维持封禁"}
    for cid, r in list(appeals.items())[:10]:
        member = members[cid]
        state = ("当前封禁" if getattr(member, "status", None) == "kicked" else
                 "未发现当前封禁" if member else "暂时无法核实当前状态")
        lines.append(f"• {r['chat_title']}：{state}；申诉 {labels.get(r['state'], '已结束')}" +
                     (f"（{delivery_label(r)}）" if r["state"] == "pending" else ""))
        if getattr(member, "status", None) == "kicked" and r["state"] in {"new","pending"}:
            label = "申请解封" if r["state"] == "new" else "重试通知管理员"
            if r["state"] == "new" or can_retry_notice(r):
                buttons.append([InlineKeyboardButton(f"{label} · {r['chat_title'][:20]}",
                                                     callback_data=f"appeal:apply:{r['token']}")])
    text = "🛡 我的处罚与申诉\n" + ("\n".join(lines) if lines else "没有找到你在启用工作台群组的近期相关记录。")
    buttons.append([InlineKeyboardButton("刷新我的状态", callback_data="wb:mine")])
    buttons.append([InlineKeyboardButton("⬅️ 返回机器人主菜单", callback_data="nav:private")])
    return text[:3950], _kb(buttons)


async def handle_workbench_callback(update, context) -> None:
    q = update.callback_query
    w = _service(context)
    m = re.fullmatch(WORKBENCH_PATTERN, q.data or "")
    if not m or not q.message or not q.from_user:
        return
    if q.data == "wb:mine":
        uid = q.from_user.id
        if q.message.chat.type != "private" or q.message.chat.id != uid:
            await q.answer("请在自己的机器人私聊查看。", show_alert=True)
            return
        await q.answer()
        await _edit_after_answer(q, await _my_status_view(w, context.bot, uid))
        return
    _, action, cid_s, *rest = q.data.split(":")
    cid, uid = int(cid_s), q.from_user.id
    if not -(2**63) < cid < 0:
        await q.answer("群组无法识别。", show_alert=True)
        return
    chat = q.message.chat
    if not ((chat.type == "private" and chat.id == uid) or (chat.type in GROUPS and chat.id == cid and action == "home")):
        await q.answer("请在自己的机器人私聊打开。", show_alert=True)
        return
    value = rest[0] if rest else ""
    modules = set()
    if action in {"home", "bulk", "batches"}:
        for module in ("review", "appeal", "config"):
            if await w.admin(context.bot, cid, uid, restrict=module != "review", module=module):
                modules.add(module)
    else:
        module = "review"
        if action in {"appeals","appeal","prevallow","unban"}:
            module = "appeal"
        elif action == "prevreset":
            module = "config"
        elif action in {"batch","request","approve","cancel","remove"}:
            row = w.store.batch(cid, value[:16])
            if row:
                module = _batch_module(row["kind"])
        if await w.admin(context.bot, cid, uid, restrict=module == "appeal", module=module):
            modules.add(module)
    if not modules:
        await q.answer("工作台未启用，或你没有当前的本群模块权限。", show_alert=True)
        return
    idx = min(int(value), 2**63 - 1) if re.fullmatch("[0-9]{1,19}", value) else 0
    offset = min(idx, 500)
    if action == "home":
        view = w.build_home(cid, review="review" in modules, appeal="appeal" in modules, config="config" in modules)
        if chat.type != "private":
            try:
                await context.bot.send_message(uid, view[0], reply_markup=view[1])
            except TelegramError:
                await q.answer("请先私聊机器人发送 /start，再点击本入口。", show_alert=True)
            else:
                await q.answer("工作台已发到私聊。")
        else:
            await _edit(q, view)
    elif action == "reports":
        await _edit(q, w.build_reports(cid, offset))
    elif action == "item":
        await _edit(q, w.build_item(cid, idx))
    elif action in {"qdelete","dismiss"}:
        await w.review_report(context.bot, q, cid, idx, uid, action == "qdelete")
    elif action in {"appeals", "appeal"}:
        if not await w.admin(context.bot, cid, uid, restrict=True, module="appeal"):
            await q.answer("只有具备限制成员权限的群管理员可查看申诉。", show_alert=True)
            return
        await _edit(q, w.build_appeals(cid, offset) if action == "appeals" else w.build_appeal(cid, value))
    elif action == "logs":
        await _edit(q, w.build_logs(cid, offset))
    elif action == "log":
        await _edit(q, w.build_log(cid, idx))
    elif action == "penalties":
        await _edit(q, w.build_penalties(cid, offset))
    elif action == "penalty":
        await _edit(q, w.build_penalty(cid, value))
    elif action == "false":
        w.store.mark_false(cid, idx, uid)
        await _edit(q, w.build_log(cid, idx))
    elif action in {"unban", "unmute"}:
        await w.release_penalty(context.bot, q, cid, uid, action, value)
    elif action == "dupes":
        await _edit(q, w.build_dupes(cid))
    elif action == "batches":
        await _edit(q, w.build_batches(cid, modules))
    elif action == "bulk":
        rows = []
        if "review" in modules:
            rows.append([_btn("预览批量封禁（近期举报）", "prevban", cid)])
        if "appeal" in modules:
            rows.append([_btn("预览批量解封（待审申诉）", "prevallow", cid)])
        if "config" in modules:
            rows.append([_btn("预览重置三项审核规则", "prevreset", cid)])
        await _edit(q, ("👥 批量操作 · 发起、预览、另一名管理员批准", _kb(rows + [_back(cid)])))
    elif action in {"copies", "prevban", "prevallow", "prevreset"}:
        kind = "clean" if action == "copies" else action[4:]
        await w.batch_preview(context.bot, q, cid, uid, kind, idx)
    elif action in {"batch", "request", "approve", "cancel"}:
        await w.batch_action(context.bot, q, cid, uid, action, value)
    elif action == "remove":
        r = w.store.batch(cid, value[:16]) if len(value) == 18 else None
        if not r or not w.store.remove_batch_item(r, uid, int(value[16], 16), int(value[17], 16)):
            await q.answer("清单已改动，或仅发起者能编辑尚未提交的预览。", show_alert=True)
            return
        await _edit(q, w.render_batch(w.store.batch(cid, r["token"])))
    elif action in {"togrpt", "togdup"}:
        if not await w.admin(context.bot, cid, uid, restrict=True):
            await q.answer("只有具备限制成员权限的群管理员可修改。", show_alert=True)
            return
        options = w.engine.storage.moderation
        key = "v22_reports_off" if action == "togrpt" else "v22_dupes"
        options.set_enabled(cid, key, not options.enabled(cid, key))
        if key == "v22_dupes" and not options.enabled(cid, key):
            with w.store.conn:
                w.store.conn.execute("DELETE FROM wb_seen WHERE chat_id=?", (cid,))
        await _edit(q, w.build_home(cid))
    else:
        await q.answer("未知的工作台操作。", show_alert=True)
