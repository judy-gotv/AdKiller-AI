"""Bounded operational incident history. Acknowledgement never alters the failing operation."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timezone

from telegram import InlineKeyboardButton
from telegram.error import TelegramError

from .group_migration import group_held

logger = logging.getLogger(__name__)
CATEGORIES = {
    "ai": ("AI 审核异常", "高"),
    "ai_cost": ("AI 费用估算达到预警额度", "中"),
    "ai_probe": ("主模型启动自检失败", "高"),
    "ai_conflict": ("AI 裁决矛盾", "高"),
    "ai_failover": ("主模型切换备用", "中"),
    "db": ("数据库完整性检查失败", "高"),
    "backup": ("备份 / 校验异常", "高"),
    "heartbeat": ("容器心跳写入失败", "高"),
    "worker": ("后台任务异常", "高"),
    "game_server": ("棋牌本地服务启动异常", "中"),
    "announcement": ("公告发送异常", "中"),
    "announcement_pin": ("公告置顶异常", "中"),
    "announcement_unpin": ("公告取消置顶异常", "中"),
    "event_notice": ("活动通知发送异常", "中"),
    "raffle_card": ("抽奖发布异常", "中"),
    "raffle_result": ("开奖结果公布异常", "中"),
    "raffle_notice": ("中奖私聊通知异常", "中"),
}
DETAILS = {
    "failed": "明确失败或检查未通过",
    "threshold": "估算金额达到设置的预警额度（非账单）",
    "unknown": "结果未知，需人工核实；未自动重放",
    "retry": "本次尝试失败，沿用原任务重试策略",
    "permission": "权限或文件访问失败",
    "expired": "任务超过有效期",
    "fallback": "主模型未出具最终裁决；本次由已授权备用模型完成",
}
FILTERS = {"active": "待处理", "ack": "已确认待恢复", "resolved": "已恢复", "all": "全部历史", **{k: v[0] for k,v in CATEGORIES.items()}}
PAGE_SIZE = 5
NOTICE_INTERVAL = 300


class OperationalAlerts:
    def __init__(self, engine):
        self.engine = engine
        self.conn = engine.storage.conn
        self.write_problem = False
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS ops_incident_settings (
                chat_id INTEGER PRIMARY KEY,
                notify INTEGER NOT NULL DEFAULT 0,
                last_attempt INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ops_incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                resource INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 1,
                first_at INTEGER NOT NULL,
                last_at INTEGER NOT NULL,
                acknowledged_at INTEGER NOT NULL DEFAULT 0,
                acknowledged_by INTEGER NOT NULL DEFAULT 0,
                resolved_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS ops_incident_active
                ON ops_incidents(chat_id,category,resource) WHERE resolved_at=0;
            CREATE INDEX IF NOT EXISTS ops_incident_scope
                ON ops_incidents(chat_id,last_at,id);
        """)
        # Pin the previously explicit recipient once, only if legacy alert
        # notifications were already enabled. Never dynamically follow log routes.
        if "recipient" not in {row[1] for row in self.conn.execute("PRAGMA table_info(ops_incident_settings)")}:
            with self.conn:
                self.conn.execute("ALTER TABLE ops_incident_settings ADD COLUMN recipient INTEGER NOT NULL DEFAULT 0")
                self.conn.execute("""UPDATE ops_incident_settings SET recipient=COALESCE(
                    (SELECT log_chat_id FROM group_settings WHERE chat_id=ops_incident_settings.chat_id AND log_chat_id>0),0)
                    WHERE chat_id<0 AND notify=1 AND COALESCE(
                        (SELECT enabled FROM moderation_options WHERE chat_id=ops_incident_settings.chat_id AND option='dm_log'),1)=1""")

    def recipient(self,cid):
        row=self.conn.execute("SELECT recipient FROM ops_incident_settings WHERE chat_id=?",(cid,)).fetchone()
        return int(row[0]) if row else 0

    def bind(self,cid,uid):
        if not cid<0 or not 0<=uid<2**63:
            raise ValueError("invalid recipient")
        with self.conn:
            self.conn.execute("""INSERT INTO ops_incident_settings(chat_id,recipient) VALUES(?,?)
                ON CONFLICT(chat_id) DO UPDATE SET recipient=excluded.recipient,notify=0""",(cid,uid))

    async def recipient_allowed(self,bot,cid,uid):
        if uid<=0 or not self._scope(cid):
            return False
        try:
            member=await asyncio.wait_for(bot.get_chat_member(cid,uid),timeout=5)
            actor=getattr(member,"user",None)
            if not actor or actor.id!=uid or getattr(actor,"is_bot",False):
                return False
            if not (member.status=="creator" or (member.status=="administrator" and getattr(member,"can_restrict_members",False))):
                return False
            from .module_roles import module_allowed
            return await module_allowed(self.engine,bot,cid,uid,"config",member=member,require_restrict=True)
        except (TelegramError,TimeoutError):
            return False

    def _scope(self, cid):
        return cid == 0 or (cid < 0 and self.engine.is_group_allowed(cid)
                            and self.engine.storage.has_group(cid) and not group_held(self.engine,cid))

    def _problem(self):
        if not self.write_problem:
            logger.error("异常中心 SQLite 记录失败：面板记录可能不完整，请检查数据库。")
        self.write_problem = True

    def record(self, cid, category, *, resource=0, reason="failed", now=None):
        if category not in CATEGORIES or reason not in DETAILS or type(resource) is not int or resource < 0:
            raise ValueError("invalid incident classification")
        now = max(1, int(time.time()) if now is None else int(now))
        try:
            if not self._scope(cid):
                return False
            with self.conn:
                self.conn.execute("""
                    INSERT INTO ops_incidents(chat_id,category,resource,reason,first_at,last_at)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(chat_id,category,resource) WHERE resolved_at=0 DO UPDATE SET
                        count=count+1,last_at=excluded.last_at,reason=excluded.reason
                """, (cid,category,resource,reason,now,now))
                # Explicit retention: newest 200 per scope / 3000 total,
                # prioritise still-open incidents over resolved history.
                self.conn.execute("""
                    DELETE FROM ops_incidents WHERE chat_id=? AND id NOT IN (
                        SELECT id FROM ops_incidents WHERE chat_id=?
                        ORDER BY (resolved_at=0) DESC,last_at DESC,id DESC LIMIT 200)
                """, (cid,cid))
                self.conn.execute("""
                    DELETE FROM ops_incidents WHERE id NOT IN (
                        SELECT id FROM ops_incidents
                        ORDER BY (resolved_at=0) DESC,last_at DESC,id DESC LIMIT 3000)
                """)
            return True
        except sqlite3.Error:
            self._problem()
            return False

    def recover(self,cid,category,*,resource=0, now=None):
        """Only called after verified underlying success of the corresponding operation."""
        try:
            if not self._scope(cid):
                return
            now=max(1,int(time.time()) if now is None else int(now))
            with self.conn:
                self.conn.execute("""UPDATE ops_incidents SET resolved_at=?
                    WHERE chat_id=? AND category=? AND resource=? AND resolved_at=0""",
                    (now,cid,category,resource))
        except sqlite3.Error:
            self._problem()

    def acknowledge(self,cid,iid,uid,*,now=None):
        now=max(1,int(time.time()) if now is None else int(now))
        with self.conn:
            return bool(self.conn.execute("""UPDATE ops_incidents
                SET acknowledged_at=?,acknowledged_by=? WHERE chat_id=? AND id=?
                AND acknowledged_at=0 AND resolved_at=0""",(now,uid,cid,iid)).rowcount)

    def notify_enabled(self,cid):
        row=self.conn.execute("SELECT notify FROM ops_incident_settings WHERE chat_id=?",(cid,)).fetchone()
        return bool(row and row[0])

    def set_notify(self,cid,wanted):
        with self.conn:
            self.conn.execute("""INSERT INTO ops_incident_settings(chat_id,notify) VALUES(?,?)
                ON CONFLICT(chat_id) DO UPDATE SET notify=excluded.notify""",(cid,int(wanted)))

    def _reserve_notice(self,cid,now):
        with self.conn:
            return bool(self.conn.execute("""UPDATE ops_incident_settings SET last_attempt=?
                WHERE chat_id=? AND notify=1 AND (last_attempt=0 OR last_attempt<=?)""",
                (now,cid,now-NOTICE_INTERVAL)).rowcount)

    async def report(self, bot, cid, category, *, resource=0, reason="failed"):
        if not self.record(cid,category,resource=resource,reason=reason):
            return
        await self.deliver(bot,cid,category,reason=reason)

    async def deliver(self,bot,cid,category,*,reason="failed"):
        try:
            if not self._scope(cid) or not self.notify_enabled(cid):
                return
            # Use only private destinations; group scope requires a current
            # configured independent recipient.
            if cid == 0:
                owners = self.engine.get_owner_ids()
                uid = min(owners) if owners else 0
                if uid<=0:
                    return
            else:
                uid=self.recipient(cid)
                if uid<=0:
                    return
            # Reserve before network I/O, bounded across categories/restarts.
            if not self._reserve_notice(cid,int(time.time())):
                return
            if cid != 0:
                if not await self.recipient_allowed(bot,cid,uid):
                    return
                if not self._scope(cid) or self.recipient(cid)!=uid:
                    return
            elif not self.engine.is_owner(uid):
                return
            if not self.notify_enabled(cid):
                return
            await asyncio.wait_for(bot.send_message(uid,
                f"⚠️ 运维异常中心 · {'全局（仅主人）' if cid==0 else f'群 {cid}'}\n"
                f"{CATEGORIES[category][0]} · {DETAILS[reason]}\n"
                "仅为异常提醒；未修改原任务或处罚。可在运维私聊查看。"), timeout=6)
        except (TelegramError, TimeoutError):
            logger.warning("异常中心私聊通知未确认送达（不自动重发）。")
        except sqlite3.Error:
            self._problem()

    def page(self, cid, filtr, offset=0):
        condition = {
            "active": "resolved_at=0 AND acknowledged_at=0",
            "ack": "resolved_at=0 AND acknowledged_at>0",
            "resolved": "resolved_at>0",
            "all": "1=1",
        }.get(filtr,"category=?")
        args=(cid,) if filtr in {"active","ack","resolved","all"} else (cid,filtr)
        return self.conn.execute(f"""SELECT * FROM ops_incidents WHERE chat_id=? AND {condition}
            ORDER BY last_at DESC,id DESC LIMIT ? OFFSET ?""",(*args,PAGE_SIZE+1,offset)).fetchall()


async def report(engine,bot,cid,category,**kwargs):
    center=getattr(engine,"ops_alerts",None)
    if center:
        await center.report(bot,cid,category,**kwargs)


def recover(engine,cid,category,**kwargs):
    center=getattr(engine,"ops_alerts",None)
    if center:
        center.recover(cid,category,**kwargs)


def _button(text,action,entry,*args):
    return InlineKeyboardButton(text,callback_data=":".join(map(str,("ox",action,entry,*args))))


def _at(stamp):
    return datetime.fromtimestamp(stamp,timezone.utc).strftime("%m-%d %H:%MZ")


def center_view(center, entry, cid, owner, filtr="active", offset=0, notice=""):
    prefix="g" if cid==0 else "c"
    rows=[]
    title="全局异常（仅主人）" if cid==0 else f"本群运维异常 · {cid}"
    try:
        records=center.page(cid,filtr,offset)
        notify=center.notify_enabled(cid)
    except sqlite3.Error:
        center._problem()
        return "⚠️ 异常中心数据库读取失败，当前记录不可用，不能据此判断运行正常。",[
            [_button("重试","alerts",entry,prefix+"active",0)],
            [_button("返回运维","home",entry)] if entry else [InlineKeyboardButton("返回主人主菜单",callback_data="aiconf:back")]
        ]
    lines=[f"🚨 {title} · {FILTERS[filtr]}",
           "记录来自实际异常；确认仅标记管理员已读，只有原操作确认成功才恢复。",
           "保留最近 200 条/范围、总计 3000 条，优先保留未恢复；上限可能淘汰过旧异常。"]
    if center.write_problem:
        lines.append("⚠️ 本进程发生过数据库记录失败，列表可能不完整。")
    if notice:
        lines.append(notice)
    if not records:
        lines.append("本筛选暂无记录（不代表系统健康）。")
    for row in records[:PAGE_SIZE]:
        label,severity=CATEGORIES[row["category"]]
        status=("已恢复" if row["resolved_at"] else "已确认待恢复" if row["acknowledged_at"] else "待处理")
        r=row["resource"]
        resource=f" · 项 #{r}" if r else ""
        if cid==0 and row["category"]=="backup":
            resource={1:" · 创建快照",2:" · 校验快照"}.get(r,resource)
        if cid==0 and row["category"]=="worker":
            resource={1:" · 群运营",2:" · 抽奖",3:" · 商城"}.get(r,resource)
        lines.append(f"\n#{row['id']} · {label}{resource} · {severity} · {status}\n"
            f"{DETAILS[row['reason']]} · {row['count']} 次\n首次 {_at(row['first_at'])} / 最近 {_at(row['last_at'])}"
            + (f" / 恢复 {_at(row['resolved_at'])}" if row["resolved_at"] else ""))
        if not row["acknowledged_at"] and not row["resolved_at"]:
            rows.append([_button(f"确认已读 #{row['id']}","alertack",entry,prefix,row["id"])])
    nav=[]
    if offset:
        nav.append(_button("上一页","alerts",entry,prefix+filtr,max(0,offset-PAGE_SIZE)))
    if len(records)>PAGE_SIZE:
        nav.append(_button("下一页","alerts",entry,prefix+filtr,offset+PAGE_SIZE))
    if nav:
        rows.append(nav)
    for filters in (("active","ack","resolved","all"),("ai","ai_probe","db","backup"),
                    ("heartbeat","worker","announcement","announcement_pin"),
                    ("ai_conflict","ai_failover","ai_cost"),
                    ("event_notice","raffle_card","raffle_result","raffle_notice"),("announcement_unpin",)):
        rows.append([_button(FILTERS[f],"alerts",entry,prefix+f,0) for f in filters])
    rows.append([_button("私信提醒："+("开" if notify else "关"),"alertnotify",entry,prefix,"off" if notify else "on")])
    if cid!=0:
        recipient=center.recipient(cid)
        lines.append(f"独立运维接收人：{recipient or '未绑定'}（不会跟随查杀日志或申诉）")
        rows.append([_button("绑定本人","alertself",entry),_button("指定 ID","alertbind",entry),_button("清除","alertclear",entry)])
    lines.append("\n私信默认关；每范围 5 分钟最多尝试一次，不自动重发。"
                 + ("全局推给主人。" if cid==0 else "本群独立设置接收人，接收人需已私聊机器人并实时具备配置权限；绑定后须单独开启。"))
    if owner and entry!=0:
        rows.append([_button("查看本群异常" if cid==0 else "查看全局异常（主人）","alerts",entry,"cactive" if cid==0 else "gactive",0)])
    rows.append([_button("返回运维","home",entry)] if entry else [InlineKeyboardButton("返回主人主菜单",callback_data="aiconf:back")])
    return "\n".join(lines),rows
