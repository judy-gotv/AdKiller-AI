"""Opt-in, bounded last-observed automatic moderation decision receipts.

Records fixed decision codes and numeric scores only; no message body, model
reason, bio, usernames, URLs or credentials. Records are diagnostic, not a
basis for deleting or punishing anyone. Telegram updates not delivered to the
bot are not observable.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import sqlite3
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from .group_migration import group_held
from .module_roles import module_allowed

logger = logging.getLogger(__name__)
RETENTION = 7 * 86400
GROUP_LIMIT = 2000
GLOBAL_LIMIT = 30000

STAGES = {
    "pending": "正在审核（尚未确认结果）",
    "command": "已处理的机器人命令，不进入广告审核",
    "paused": "本群审核暂停",
    "edit_off": "本群关闭编辑消息审核",
    "bot_self": "机器人自身消息，不审核",
    "anon_admin": "匿名群管理员豁免",
    "linked": "关联频道豁免",
    "channel_allow": "本群允许外部频道发言",
    "identity_unknown": "身份/群权限查询未确认，停止自动处置",
    "owner": "机器人主人豁免",
    "admin": "管理员豁免",
    "trusted": "白名单豁免",
    "onboarding": "由新人群规防护处理（非 AI 查杀）",
    "first_only": "仅审首条：本条未获首条审核资格；基础防护仍运行",
    "layered_skip": "分层审核：超过首段且无扩展审核信号；基础防护仍运行",
    "short_bypass": "持续审核中的风险/正常短句筛选未送入 AI",
    "ai_pending": "已进入模型审核（尚未确认裁决）",
    "ai_negative": "AI 判为正常/不构成明确广告",
    "below_threshold": "风险分未达自动处置条件",
    "local_only": "未配置 AI，使用已开启的本地基础规则",
    "no_ai": "未配置 AI 且本地关键词规则关闭",
    "ai_failure": "模型调用失败或暂时降级",
    "ai_budget": "群 AI 预算不足，未确认自动处置",
    "ai_conflict": "AI 广告标签与评分矛盾，转人工检查",
    "ai_vision_revoked": "审核过程中识图设置变化，停止处置",
    "cache_revision_changed": "审核配置发生变化，旧裁决失效",
    "image_review": "OCR/二维码等辅助证据仅供人工复核",
    "enforcement": "已选择处置；请看各操作实际回执",
    "fast_chat": "快聊限流路径；非广告判定",
    "superseded": "新修订或成员会话变化，旧审核停止",
    "interrupted": "审核中断，未确认执行结果",
    "unknown": "流程已结束，但没有足够证据判断具体原因",
}
ACTIONS = {"warn":"提醒", "mute_review":"删除/禁言待复核", "ban":"封禁",
           "delete_only":"仅删除", "skip":"已有处置记录，未重复", "busy":"上一次阶梯处置未确认，仅人工复核", "none":"无"}
OUTCOMES = {"not_attempted":"未尝试", "uncertain":"结果未确认",
            "failed":"失败", "confirmed":"已确认", "trial":"仅试运行"}
TRIGGERS = {"ai_text","ai_vision","edited_ai","spam_cache","repeat_escalation","gray_zone",
            "gray_basic","basic_rules","external_channel","via_bot","cas_blacklist","join_raid",
            "anti_flood_spam","anti_flood_review","anti_flood_repeat","malware_file","channel_review"}
FIELDS = {"threshold","raw_score","effective_score","route","label","vision","action","trigger",
          "deleted","warned","muted","banned","trial","media_image","media_document","cache_skipped"}


@dataclass
class Diagnosis:
    cid: int
    mid: int
    revision: str
    epoch: int
    stage: str = "pending"
    data: dict = field(default_factory=dict)

    def mark(self, stage=None, **fields):
        if stage in STAGES:
            self.stage = stage
        for k, v in fields.items():
            if k not in FIELDS:
                continue
            if k in ("threshold", "raw_score", "effective_score"):
                if type(v) in (int, float) and 0 <= v <= 100:
                    self.data[k] = int(v)
            elif k in ("vision", "trial", "media_image", "media_document", "cache_skipped"):
                if type(v) is bool:
                    self.data[k] = v
            elif k == "route" and v in ("primary", "backup", "local", "cache", "unknown"):
                self.data[k] = v
            elif k == "label" and v in ("spam", "normal", "unknown"):
                self.data[k] = v
            elif k == "action" and v in ACTIONS:
                self.data[k] = v
            elif k == "trigger" and v in TRIGGERS:
                self.data[k] = v
            elif k in ("deleted", "warned", "muted", "banned") and v in OUTCOMES:
                self.data[k] = v


current_decision: ContextVar[Diagnosis | None] = ContextVar("moderation_diagnosis", default=None)


class DiagnosisStore:
    def __init__(self, conn):
        self.conn = conn
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS review_diagnosis_settings (
                chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
                epoch INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS review_diagnoses (
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, revision TEXT NOT NULL,
                epoch INTEGER NOT NULL, stage TEXT NOT NULL, data TEXT NOT NULL, recorded_at REAL NOT NULL,
                PRIMARY KEY(chat_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS review_diag_time ON review_diagnoses(recorded_at);
            CREATE INDEX IF NOT EXISTS review_diag_group_time ON review_diagnoses(chat_id,recorded_at);
        """)
        # A single bot instance owns this store. No process can still execute a
        # receipt left pending by the previous process; don't replay it.
        self.conn.execute("UPDATE review_diagnoses SET stage='interrupted' WHERE stage IN ('pending','ai_pending')")
        self.conn.execute("DELETE FROM review_diagnoses WHERE recorded_at<?", (time.time()-RETENTION,))
        self.conn.commit()

    def state(self, cid):
        r = self.conn.execute("SELECT enabled,epoch FROM review_diagnosis_settings WHERE chat_id=?", (cid,)).fetchone()
        return (bool(r[0]), int(r[1])) if r else (False, 0)

    def set(self, cid, enabled):
        with self.conn:
            self.conn.execute("""INSERT INTO review_diagnosis_settings(chat_id,enabled,epoch)
                VALUES(?,?,1) ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled,
                epoch=review_diagnosis_settings.epoch+1""", (cid, int(enabled)))
            if not enabled:
                # The user explicitly switches off the optional diagnostic recorder.
                # Existing receipts are deleted as stated in its panel.
                self.conn.execute("DELETE FROM review_diagnoses WHERE chat_id=?", (cid,))

    def begin(self, token):
        if token is None:
            return None
        enabled, epoch = self.state(token.chat_id)
        if not enabled:
            return None
        d = Diagnosis(token.chat_id, token.message_id, token.revision, epoch)
        self.save(d)
        return d

    def save(self, d):
        if self.state(d.cid) != (True, d.epoch):
            return
        now = time.time()
        with self.conn:
            # Only the exact latest delivered revision may overwrite a receipt.
            self.conn.execute("""INSERT INTO review_diagnoses
                SELECT ?,?,?,?,?,?,?
                WHERE EXISTS(SELECT 1 FROM review_message_revision
                    WHERE chat_id=? AND message_id=? AND revision=? AND invalidated=0)
                ON CONFLICT(chat_id,message_id) DO UPDATE SET revision=excluded.revision,
                    epoch=excluded.epoch,stage=excluded.stage,data=excluded.data,recorded_at=excluded.recorded_at""",
                (d.cid, d.mid, d.revision, d.epoch, d.stage, json.dumps(d.data), now,
                 d.cid, d.mid, d.revision))
            self.conn.execute("DELETE FROM review_diagnoses WHERE recorded_at<?", (now - RETENTION,))
            # Count via the indexes, and only scan excess rows when necessary.
            n = self.conn.execute("SELECT COUNT(*) FROM review_diagnoses WHERE chat_id=?", (d.cid,)).fetchone()[0]
            if n > GROUP_LIMIT:
                self.conn.execute("""DELETE FROM review_diagnoses WHERE rowid IN
                    (SELECT rowid FROM review_diagnoses WHERE chat_id=?
                     ORDER BY recorded_at,message_id LIMIT ?)""", (d.cid,n-GROUP_LIMIT))
            n = self.conn.execute("SELECT COUNT(*) FROM review_diagnoses").fetchone()[0]
            if n > GLOBAL_LIMIT:
                self.conn.execute("""DELETE FROM review_diagnoses WHERE rowid IN
                    (SELECT rowid FROM review_diagnoses ORDER BY recorded_at,rowid LIMIT ?)""", (n-GLOBAL_LIMIT,))

    def lookup(self, cid, mid):
        if not self.state(cid)[0]:
            return None
        r = self.conn.execute("""SELECT d.*, r.revision AS latest_revision, r.invalidated
            FROM review_diagnoses d LEFT JOIN review_message_revision r USING(chat_id,message_id)
            WHERE d.chat_id=? AND d.message_id=? AND d.recorded_at>=?""",
            (cid,mid,time.time()-RETENTION)).fetchone()
        return dict(r) if r else None

    def count(self, cid):
        return self.conn.execute("SELECT COUNT(*) FROM review_diagnoses WHERE chat_id=? AND recorded_at>=?",
                                 (cid,time.time()-RETENTION)).fetchone()[0]


def view(engine, cid, notice=""):
    enabled, _ = engine.diagnosis.state(cid)
    return ("🔎 漏杀原因查询\n"
            f"记录开关：{'开启' if enabled else '关闭'}\n"
            f"最近记录：{engine.diagnosis.count(cid)} 条（最多 {GROUP_LIMIT} 条 / 7 天，全局上限 {GLOBAL_LIMIT}）\n"
            "开启后仅记录自动审核决策、评分和操作状态，不保存额外消息正文、个人资料或模型原始理由。"
            "\n管理员在本群回复目标消息发送 /whyspam，结果仅发本人私聊。请先私聊机器人 /start。"
            "\n旧消息、未送达机器人或已过期的记录无法补查。手动样本查杀请看样本详细执行记录。"
            "\n⚠️ 关闭会清除此功能本群诊断记录，不删除其他审计和处罚记录。"
            + (f"\n\n{notice}" if notice else ""), InlineKeyboardMarkup([
                [InlineKeyboardButton("关闭并清除诊断记录" if enabled else "开启诊断记录",
                                      callback_data=f"cfg:diagnosis_toggle:{cid}")],
                [InlineKeyboardButton("⬅️ 日志与申诉",callback_data=f"cfg:cat_audit:{cid}"),
                 InlineKeyboardButton("主面板",callback_data=f"cfg:open:{cid}")]
            ]))


def render(row, mid):
    if not row:
        return f"消息 #{mid}：无近期诊断记录。可能是开启前、过期、未送达或尚未处理；不能推断本条已判正常。"
    try:
        d = json.loads(row["data"])
    except (ValueError, TypeError):
        d = {}
    stale = not row["latest_revision"] or row["latest_revision"] != row["revision"] or row["invalidated"]
    lines = [f"🔎 消息 #{mid} · 最近已记录的自动审核",
             f"决策：{STAGES.get(row['stage'], STAGES['unknown'])}"]
    if stale:
        lines.append("⚠️ 消息观察已变化/过期；以下为旧版历史，不能代表当前审核结果。")
    for k,label in (("threshold","审核时封禁阈值"),("raw_score","原始评分"),("effective_score","最终风险分")):
        if k in d:
            lines.append(f"{label}：{d[k]}/100")
    if "route" in d:
        lines.append("裁决来源："+{"primary":"主模型","backup":"备用模型","local":"本地规则","cache":"缓存","unknown":"未确认"}.get(d["route"],"未确认"))
    if "label" in d:
        lines.append("标签："+{"spam":"广告","normal":"正常","unknown":"未确认"}.get(d["label"],"未确认"))
    if "vision" in d:
        lines.append("裁决请求含图："+("是" if d["vision"] else "否"))
    if "action" in d:
        lines.append("拟处置："+ACTIONS.get(d["action"],"未知"))
    if d.get("trigger"):
        lines.append("触发："+d["trigger"])
    if d.get("trial"):
        lines.append("试运行或安全阻断：仅拟处置，未执行实际处罚。")
    if d.get("media_image"):
        lines.append("本地相似图片候选：仅供人工复核，不独立处罚。")
    if d.get("media_document"):
        lines.append("本文档含本地辅助证据：仅供人工复核，不独立处罚。")
    if d.get("cache_skipped"):
        lines.append("额外共享缓存复核额度不足：未写共享缓存，原有效裁决仍按本群规则处理。")
    for k,label in (("warned","提醒"),("deleted","触发消息删除"),("muted","禁言"),("banned","封禁")):
        if k in d:
            lines.append(f"{label}：{OUTCOMES.get(d[k], '未确认')}")
    lines.append("这不是补做处罚的指令；无法确认机器人未收到的更新。")
    return "\n".join(lines)


async def cmd_whyspam(update, context):
    engine = context.application.bot_data["engine"]
    msg, who = update.message, update.effective_user
    if not msg or not who or msg.chat.type not in ("group","supergroup") or getattr(msg,"sender_chat",None):
        return
    cid = msg.chat.id
    if group_held(engine,cid) or not engine.storage.has_group(cid) or not engine.is_group_allowed(cid):
        return
    if (not await engine.check_admin_perm(context.bot,cid,who.id,require_restrict=True,fresh=True)
            or not await module_allowed(engine,context.bot,cid,who.id,"review",require_restrict=True)):
        return
    engine.mark_command_handled(cid,msg.message_id)
    target = getattr(msg,"reply_to_message",None)
    if not target or target.chat.id != cid:
        await msg.reply_text("请在本群回复目标消息发送 /whyspam。结果仅发送至你的机器人私聊。")
        return
    try:
        if engine.diagnosis.state(cid)[0]:
            result = render(engine.diagnosis.lookup(cid,target.message_id),target.message_id)
        else:
            result = "本群漏杀原因记录未开启，请在 /config → 漏杀原因查询开启；无法补查之前的记录。"
        # Query private information only after a fresh rights check.
        if (not await engine.check_admin_perm(context.bot,cid,who.id,require_restrict=True,fresh=True)
            or not await module_allowed(engine,context.bot,cid,who.id,"review",require_restrict=True)):
            return
        await context.bot.send_message(who.id,result,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回漏杀原因查询",callback_data=f"cfg:diagnosis_menu:{cid}")]]))
    except TelegramError:
        await msg.reply_text("无法发送私聊结果，请先私聊机器人 /start，再重试。")
    except sqlite3.Error:
        await msg.reply_text("诊断数据库暂不可用，未执行任何处罚。")
    else:
        await msg.reply_text("已将查询结果发送至你的私聊。")
