"""Durable delivery jobs, independent of drawing winners or reserving stock."""

from __future__ import annotations

import asyncio
import json
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from .module_roles import module_allowed
from .group_migration import group_held, unheld_sql

JOB_CALLBACK_PATTERN = (
    r"^jobs:(?:home|dmon|dmoff|raffle|shop|ra|sh|rr|sr|ru):"
    r"-[1-9][0-9]{0,17}(?::[0-9]{1,18}){0,2}$"
)
_NOTICE_FEATURE = "raffle_dm_v22"
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_PAGE = 6
_EXPIRY = 7 * 86400
_SEND_LEASE = 120
_LABEL = {
    "queued": "排队中", "pending": "排队中", "sending": "发送中", "sent": "已发送",
    "done": "已发送", "delivered": "已发送", "failed": "发送失败", "unknown": "结果不明",
    "uncertain": "结果不明", "expired": "已过期", "cancelled": "已取消",
    "blocked": "消息未送达",
}
_DETAIL = {
    "recipient_unavailable": "对方可能还没私聊 Bot，或者已屏蔽 Bot",
    "rejected": "Telegram 拒绝了此消息", "rate_limit": "Telegram 限流，稍后再试",
    "network": "无法确认 Telegram 是否收到", "lease": "发送期间重启或超时",
    "migration": "群升级后暂停，管理员核实后手动重试", "group_disabled": "群不再启用", "expired": "超过七天未发送",
}


def _pilot(engine, chat_id: int, feature: str) -> bool:
    # Delayed import keeps the worker independent of the panel's construction order.
    from .ops_v22 import pilot_enabled

    return pilot_enabled(engine, chat_id, feature)


def _now() -> int:
    return int(time.time())


async def _live_admin(bot, chat_id: int, user_id: int) -> bool:
    # OWNER_IDS controls this instance, not Telegram authority across all hosted groups.
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except (TelegramError, TimeoutError):
        return False
    return member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_restrict_members", False))
    )


class RaffleJobs:
    """Track delivery to already-selected winners. No method ever enters or redraws a raffle."""

    def __init__(self, engine):
        self.engine = engine
        self.store = engine.storage.addons
        self.conn = engine.storage.conn
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS v22_raffle_publication (
                raffle_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
                dm_requested INTEGER NOT NULL, seeded INTEGER NOT NULL DEFAULT 0,
                public_state TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS v22_raffle_publication_pending
                ON v22_raffle_publication (seeded, raffle_id);
            CREATE TABLE IF NOT EXISTS v22_raffle_notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, raffle_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued',
                revision INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0,
                due_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, lease_until INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                UNIQUE (raffle_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS v22_raffle_notice_queue
                ON v22_raffle_notices (state, due_at, id);
            CREATE INDEX IF NOT EXISTS v22_raffle_notice_group
                ON v22_raffle_notices (chat_id, id);
        """)

    def dm_enabled(self, chat_id: int) -> bool:
        return self.store.enabled(chat_id, _NOTICE_FEATURE)

    def set_dm(self, chat_id: int, enabled: bool) -> None:
        # Controls future cards only. Published cards retain exactly what they disclosed.
        self.store.set_enabled(chat_id, _NOTICE_FEATURE, enabled)

    def track_card(self, chat_id: int, raffle_id: int) -> bool:
        with self.conn:
            self.conn.execute("""
                INSERT OR IGNORE INTO v22_raffle_publication (chat_id, raffle_id, dm_requested)
                SELECT chat_id, id, ? FROM community_raffles WHERE chat_id=? AND id=? AND status='open'
            """, (int(self.dm_enabled(chat_id) and _pilot(self.engine, chat_id, "jobs")), chat_id, raffle_id))
            row = self.conn.execute("""
                SELECT dm_requested FROM v22_raffle_publication WHERE chat_id=? AND raffle_id=?
            """, (chat_id, raffle_id)).fetchone()
        return bool(row and row["dm_requested"])

    def public_result(self, raffle_id: int, state: str) -> None:
        if state not in {"sent", "failed"}:
            raise ValueError("Invalid public delivery status")
        with self.conn:
            self.conn.execute("""
                UPDATE v22_raffle_publication SET public_state=? WHERE raffle_id=?
            """, (state, raffle_id))

    def _seed(self, now: int) -> None:
        """Reconcile after a restart from immutable draw results, never from entrant records."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rows = self.conn.execute("""
                SELECT r.*, p.dm_requested FROM v22_raffle_publication p JOIN community_raffles r
                ON r.id=p.raffle_id AND r.chat_id=p.chat_id
                WHERE p.seeded=0 AND r.status<>'open'
            """ + unheld_sql(self.conn, "r.chat_id") + " ORDER BY r.id LIMIT 50").fetchall()
            for row in rows:
                if group_held(self.engine, row["chat_id"]):
                    continue
                if row["dm_requested"] and row["status"] == "drawn" and row["message_id"]:
                    for user_id, _ in json.loads(row["winners"]):
                        self.conn.execute("""
                            INSERT OR IGNORE INTO v22_raffle_notices
                            (chat_id, raffle_id, user_id, due_at, expires_at)
                            VALUES (?, ?, ?, ?, ?)
                        """, (row["chat_id"], row["id"], user_id, now, row["closes_at"] + _EXPIRY))
                self.conn.execute("UPDATE v22_raffle_publication SET seeded=1 WHERE raffle_id=?", (row["id"],))
            interrupted = self.conn.execute("""
                SELECT id,chat_id FROM v22_raffle_notices WHERE state='sending' AND lease_until<=?
            """,(now,)).fetchall()
            self.conn.execute("""
                UPDATE v22_raffle_notices SET state='unknown', reason='lease', lease_until=0,
                    revision=revision+1 WHERE state='sending' AND lease_until<=?
            """, (now,))
            self.conn.execute("""
                UPDATE v22_raffle_notices SET state='expired', reason='expired', revision=revision+1
                WHERE state IN ('queued', 'failed') AND expires_at<=?
            """, (now,))
        center=getattr(self.engine,"ops_alerts",None)
        if center:
            for row in interrupted:
                center.record(row["chat_id"],"raffle_notice",resource=row["id"],reason="unknown")

    def draws(self, chat_id: int):
        return self.conn.execute("""
            SELECT r.id, r.status, r.title, r.message_id, r.announced, r.winners, r.closes_at, p.public_state,
                p.dm_requested
            FROM community_raffles r LEFT JOIN v22_raffle_publication p ON r.id=p.raffle_id AND r.chat_id=p.chat_id
            WHERE r.chat_id=? ORDER BY r.id DESC LIMIT 5
        """, (chat_id,)).fetchall()

    def jobs(self, chat_id: int, offset: int = 0):
        return self.conn.execute("""
            SELECT id, raffle_id, state, attempts, reason, expires_at, revision FROM v22_raffle_notices
            WHERE chat_id=? ORDER BY id DESC LIMIT ? OFFSET ?
        """, (chat_id, _PAGE + 1, offset)).fetchall()

    def job(self, chat_id: int, job_id: int):
        return self.conn.execute("""
            SELECT id, raffle_id, state, attempts, reason, expires_at, revision FROM v22_raffle_notices
            WHERE chat_id=? AND id=?
        """, (chat_id, job_id)).fetchone()

    def retry(self, chat_id: int, job_id: int, revision: int, *, uncertain: bool = False, now: int | None = None) -> bool:
        now = _now() if now is None else now
        state = "unknown" if uncertain else "failed"
        with self.conn:
            row = self.conn.execute("""
                UPDATE v22_raffle_notices SET state='queued', reason='', revision=revision+1,
                    due_at=?, lease_until=0
                WHERE id=? AND chat_id=? AND revision=? AND state=? AND expires_at>?
            """, (now, job_id, chat_id, revision, state, now))
            return row.rowcount == 1

    def _claim(self, job_id: int, now: int):
        with self.conn:
            result = self.conn.execute("""
                UPDATE v22_raffle_notices SET state='sending', attempts=attempts+1,
                    lease_until=?, revision=revision+1
                WHERE id=? AND state='queued' AND due_at<=? AND expires_at>?
            """, (now + _SEND_LEASE, job_id, now, now))
            if result.rowcount:
                return self.conn.execute("""
                    SELECT n.*, r.title, r.prize FROM v22_raffle_notices n
                    JOIN community_raffles r ON r.id=n.raffle_id AND r.chat_id=n.chat_id
                    WHERE n.id=? AND r.status='drawn'
                """, (job_id,)).fetchone()

    def _finish(self, row, state, reason="", due_at=0):
        with self.conn:
            self.conn.execute("""
                UPDATE v22_raffle_notices SET state=?, reason=?, due_at=?, lease_until=0, revision=revision+1
                WHERE id=? AND revision=? AND state='sending'
            """, (state, reason, due_at, row["id"], row["revision"]))

    async def tick(self, bot, now: int | None = None) -> None:
        now = _now() if now is None else now
        self._seed(now)
        due = self.conn.execute("""
            SELECT id, chat_id FROM v22_raffle_notices WHERE state='queued' AND due_at<=? AND expires_at>?
        """ + unheld_sql(self.conn, "v22_raffle_notices.chat_id") + " ORDER BY due_at, id LIMIT 10", (now, now)).fetchall()
        for item in due:
            if group_held(self.engine, item["chat_id"]):
                continue
            if not _pilot(self.engine, item["chat_id"], "jobs"):
                # Park pilot-disabled work briefly without consuming attempts or blocking other groups.
                with self.conn:
                    self.conn.execute("""
                        UPDATE v22_raffle_notices SET due_at=?
                        WHERE id=? AND state='queued' AND due_at<=?
                    """, (now + 60, item["id"], now))
                continue
            row = self._claim(item["id"], now)
            if row is None:
                continue
            if not self.engine.is_group_allowed(row["chat_id"]) or not self.engine.storage.has_group(row["chat_id"]):
                self._finish(row, "cancelled", "group_disabled")
                continue
            title = row["title"] or "免费抽奖"
            text = (f"🎁 你在「{title}」#{row['raffle_id']} 中抽中 1 份：{row['prize']}。\n"
                    "请通过原群联系管理员领取。本私聊只是通知，不会再发放一份奖品。")
            try:
                await bot.send_message(row["user_id"], text, link_preview_options=_NO_PREVIEW)
            except RetryAfter as exc:
                delay = exc.retry_after
                if hasattr(delay, "total_seconds"):
                    delay = delay.total_seconds()
                # Telegram explicitly refused the request. Requeue only a bounded number of times.
                if row["attempts"] < 4:
                    self._finish(row, "queued", "rate_limit", now + max(10, int(delay) + 1))
                else:
                    self._finish(row, "failed", "rate_limit")
                    from .ops_alerts import report as report_incident
                    await report_incident(self.engine,bot,row["chat_id"],"raffle_notice",resource=row["id"])
            except Forbidden:
                self._finish(row, "failed", "recipient_unavailable")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,row["chat_id"],"raffle_notice",resource=row["id"],reason="permission")
            except BadRequest:
                self._finish(row, "failed", "rejected")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,row["chat_id"],"raffle_notice",resource=row["id"])
            except TelegramError:
                # A timeout may happen after Telegram sent the message. Never auto-resend.
                self._finish(row, "unknown", "network")
                from .ops_alerts import report as report_incident
                await report_incident(self.engine,bot,row["chat_id"],"raffle_notice",resource=row["id"],reason="unknown")
            except asyncio.CancelledError:
                self._finish(row, "unknown", "lease")
                center=getattr(self.engine,"ops_alerts",None)
                if center:
                    center.record(row["chat_id"],"raffle_notice",resource=row["id"],reason="unknown")
                raise
            else:
                self._finish(row, "sent")
                from .ops_alerts import recover as recover_incident
                recover_incident(self.engine,row["chat_id"],"raffle_notice",resource=row["id"])


def _button(text, action, chat_id, *values):
    suffix = "".join(f":{value}" for value in values)
    return InlineKeyboardButton(text, callback_data=f"jobs:{action}:{chat_id}{suffix}")


def _shop_text(row):
    job = "兑换码通知" if row["kind"] == "code" else "到货提醒"
    status = _LABEL.get(row["status"], "发送中" if row["status"] == "working" else "未知")
    error = row["error"] if "error" in row.keys() else ""
    if row["status"] == "failed" and error in ("发送结果未确认", "TimedOut", "NetworkError"):
        status = _LABEL["unknown"]
    return f"#{row['id']} {job} · {status}（尝试 {row['attempts']} 次）"


def _raffle_text(row):
    status = _LABEL.get(row["state"], "未知")
    detail = _DETAIL.get(row["reason"], "")
    return f"#{row['id']} 抽奖 #{row['raffle_id']} · {status}（尝试 {row['attempts']} 次）" + (
        f"\n   {detail}" if detail else ""
    )


def _view(jobs, shop, chat_id, action="home", offset=0, notice="", *, can_raffle=True, can_shop=True):
    rows = []
    lines = ["📦 开奖与发货任务", "只重试通知，不会重新开奖、扣库存或发新码。", ""]
    if notice:
        lines.append(notice)
    if action == "home" and can_raffle:
        dm = jobs.dm_enabled(chat_id)
        lines.extend(["最近 5 场抽奖："])
        for r in jobs.draws(chat_id):
            if r["status"] == "open":
                summary = "待开奖"
            else:
                summary = f"已开奖（{len(json.loads(r['winners']))} 人中奖）" if r["status"] == "drawn" else "已取消"
                public = r["public_state"]
                if not r["message_id"]:
                    summary += " · 无原群卡片"
                elif public == "sent":
                    summary += " · 群卡片已更新"
                elif public == "failed":
                    summary += " · 群卡片更新失败"
                elif r["announced"]:
                    summary += " · 已处理，公布结果未核验"
                elif r["closes_at"] <= _now() - 86400:
                    summary += " · 公布窗口已过期"
                else:
                    summary += " · 群卡片待更新"
            lines.append(f"#{r['id']} {r['title'] or '免费抽奖'} · {summary}")
        lines.extend(["", f"新抽奖私聊通知：{'开' if dm else '关'}（不改变已发布的抽奖）"])
        rows.extend([
            [_button("查看中奖私聊", "raffle", chat_id, 0)],
            [_button(f"{'关闭' if dm else '开启'}新抽奖私聊通知", "dmoff" if dm else "dmon", chat_id)],
        ])
        if can_shop:
            rows.append([_button("查看兑换码／到货通知", "shop", chat_id, 0)])
    elif action == "home":
        if can_shop:
            rows.append([_button("查看兑换码／到货通知", "shop", chat_id, 0)])
    else:
        raffle = action == "raffle"
        entries = jobs.jobs(chat_id, offset) if raffle else shop.jobs(chat_id, offset=offset)
        lines.append("中奖私聊通知" if raffle else "商城兑换码／到货通知")
        if not entries:
            lines.append("本页没有通知任务。")
        for row in entries[:_PAGE]:
            lines.append(_raffle_text(row) if raffle else _shop_text(row))
            state = row["state"] if raffle else row["status"]
            if raffle and state in ("failed", "unknown") and row["expires_at"] > _now():
                rows.append([_button(f"查看重试 #{row['id']}", "ra", chat_id, row["id"])])
            elif not raffle and state == "failed":
                rows.append([_button(f"查看重试 #{row['id']}", "sh", chat_id, row["id"])])
        nav = []
        if offset >= _PAGE:
            nav.append(_button("上一页", action, chat_id, offset - _PAGE))
        if len(entries) > _PAGE and offset < 60000:
            nav.append(_button("下一页", action, chat_id, offset + _PAGE))
        if nav:
            rows.append(nav)
        rows.append([_button("↩️ 任务主页", "home", chat_id)])
    if action == "home":
        rows.append([InlineKeyboardButton("⬅️ 娱乐与群运营", callback_data=f"cfg:cat_community:{chat_id}"),
                     InlineKeyboardButton("主面板", callback_data=f"cfg:open:{chat_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def handle_job_callback(update, context):
    query = update.callback_query
    if not query or not query.message or not query.data:
        return
    fields = query.data.split(":")
    if len(fields) not in (3, 4, 5):
        return
    _, action, raw_chat, *values = fields
    try:
        chat_id = int(raw_chat)
        params = [int(v) for v in values]
    except ValueError:
        return
    user = query.from_user
    if not user or getattr(user, "is_bot", False):
        return
    msg = query.message
    private = msg.chat.type == "private" and msg.chat.id == user.id
    if not private and (action != "home" or msg.chat.type not in ("group", "supergroup") or msg.chat.id != chat_id):
        await query.answer("请从对应群的 /config 或 Bot 私聊打开。", show_alert=True)
        return
    engine = context.application.bot_data["engine"]
    if (chat_id >= 0 or not engine.is_group_allowed(chat_id) or not engine.storage.has_group(chat_id)
            or not await _live_admin(context.bot, chat_id, user.id)):
        await query.answer("需要本群当前的封禁管理权限。", show_alert=True)
        return
    can_raffle = await module_allowed(engine, context.bot, chat_id, user.id, "raffle", require_restrict=True)
    can_shop = await module_allowed(engine, context.bot, chat_id, user.id, "shop", require_restrict=True)
    if ((action == "home" and not (can_raffle or can_shop))
            or (action in {"shop", "sh", "sr"} and not can_shop)
            or (action not in {"home", "shop", "sh", "sr"} and not can_raffle)):
        await query.answer("没有对应抽奖或商城模块权限。", show_alert=True)
        return
    if not _pilot(engine, chat_id, "jobs"):
        await query.answer("开奖与发放任务面板尚未为本群开启。", show_alert=True)
        return
    if action in {"sh", "sr"} and not _pilot(engine, chat_id, "commerce"):
        await query.answer("新版商城未为本群开启，不能重试商城通知。", show_alert=True)
        return
    jobs = context.application.bot_data["community"].jobs
    shop = engine.storage.addons.shop
    notice = ""
    target = action
    if action in ("dmon", "dmoff", "home") and not params:
        if action != "home":
            if not await module_allowed(engine, context.bot, chat_id, user.id, "raffle", require_restrict=True):
                await query.answer("抽奖权限已变化。", show_alert=True)
                return
            jobs.set_dm(chat_id, action == "dmon")
            notice = "设置已保存，只适用于之后发布的抽奖。"
        target, offset = "home", 0
    elif action in ("raffle", "shop") and len(params) == 1 and 0 <= params[0] <= 60000:
        offset = params[0]
    elif action in ("ra", "sh") and len(params) == 1:
        raffle = action == "ra"
        jid = params[0]
        row = (jobs if raffle else shop).job(chat_id, jid)
        if not row:
            await query.answer("这项任务不存在。", show_alert=True)
            return
        state = row["state"] if raffle else row["status"]
        if state not in (("failed", "unknown") if raffle else ("failed",)):
            await query.answer("这项任务已不在可重试状态。", show_alert=True)
            return
        text = (
            (_raffle_text(row) if raffle else _shop_text(row))
            + "\n\n这只会重发已有的通知；如果上一次实际已送达，对方可能再收到同一份。"
            + "\n不会重复开奖、扣库存或生成新兑换码。"
        )
        confirm = ("ru" if state == "unknown" else "rr") if raffle else "sr"
        revision = row["revision"] if raffle else row["attempts"]
        markup = InlineKeyboardMarkup([
            [_button("确认重新发送通知", confirm, chat_id, jid, revision)],
            [_button("返回", "raffle" if raffle else "shop", chat_id, 0)],
        ])
        await query.answer()
        try:
            await query.edit_message_text(text, reply_markup=markup, link_preview_options=_NO_PREVIEW)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        return
    elif action in ("rr", "ru", "sr") and len(params) == 2:
        jid, version = params
        if not await module_allowed(engine, context.bot, chat_id, user.id, "shop" if action=="sr" else "raffle", require_restrict=True):
            await query.answer("模块权限已变化。", show_alert=True)
            return
        if action == "sr":
            queued = shop.retry(chat_id, jid, _now(), actor=user.id, expected_attempts=version)
            target = "shop"
        else:
            queued = jobs.retry(chat_id, jid, version, uncertain=(action == "ru"))
            target = "raffle"
        notice = "已加入重试队列。" if queued else "状态已变化或已过期，没有重试。"
        offset = 0
    else:
        await query.answer("无效的任务操作。", show_alert=True)
        return
    text, markup = _view(jobs, shop, chat_id, target, offset, notice, can_raffle=can_raffle, can_shop=can_shop)
    if not private:
        try:
            await context.bot.send_message(user.id, text, reply_markup=markup, link_preview_options=_NO_PREVIEW)
        except TelegramError:
            await query.answer("请先私聊 Bot，发送 /start 后再从本群打开。", show_alert=True)
        else:
            await query.answer("任务面板已发到私聊。")
        return
    await query.answer()
    try:
        await query.edit_message_text(text, reply_markup=markup, link_preview_options=_NO_PREVIEW)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
