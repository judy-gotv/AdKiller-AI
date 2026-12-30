"""Opt-in, source-bound sample moderation. Telegram forwards are not group message links."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ChatType
from telegram.error import TelegramError

from .module_roles import module_allowed
from .llm import vision_result_label
from .xray import analyze_profile_risk, extract_image_data_url, extract_xray

OPTION = "sample_enforcement"
PATTERN = r"^sample:(?:pick:[0-9a-f]{16}|queue:[0-9]{1,6}|(?:task|cancel):[0-9]{1,19}|history:-[0-9]{1,19}:(?:1|7|30):[0-9]{1,6})$"
TTL = 48 * 3600
CARD_TTL = 15 * 60
INDEX_LIMIT = 30000
TASK_LIMIT = 50
HISTORY_TTL = 30 * 86400
PAGE_SIZE = 4
GROUPS = (ChatType.GROUP, ChatType.SUPERGROUP)
_LINK = re.compile(r"https://t\.me/(?:c/(\d{1,16})|([A-Za-z][A-Za-z0-9_]{3,31}))/(?:\d{1,10}/)?(\d{1,10})(?:\?single)?\Z")


def _stamp(value):
    return int(value.timestamp()) if value and hasattr(value, "timestamp") else 0


def _digest(msg):
    """Exact supported payload only; unsupported/ambiguous carriers require a group reply.

    No names, text, captions or media are retained in the group index.
    """
    if any(getattr(msg, k, None) for k in (
        "contact", "location", "venue", "poll", "dice", "game", "invoice", "paid_media",
        "story", "media_group_id", "reply_markup", "quote", "external_reply", "giveaway", "via_bot",
    )):
        return None
    media = []
    for kind in ("photo", "animation", "audio", "document", "video", "voice", "video_note", "sticker"):
        obj = getattr(msg, kind, None)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1]
        fid = getattr(obj, "file_unique_id", None)
        if not fid:
            return None
        media.append((kind, fid))
    txt, cap = getattr(msg, "text", None), getattr(msg, "caption", None)
    if not (txt or cap or media):
        return None
    entities = [(e.type, e.offset, e.length, getattr(e, "url", None),
                 getattr(e, "custom_emoji_id", None), getattr(getattr(e, "user", None), "id", None))
                for e in (getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or ())]
    return hashlib.sha256(json.dumps([txt, cap, entities, media], ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _origin(msg):
    origin = getattr(msg, "forward_origin", None)
    user = getattr(origin, "sender_user", None)
    if not user or getattr(user, "is_bot", False):
        return None
    sig = _digest(msg)
    posted = _stamp(getattr(origin, "date", None))
    return (int(user.id), posted, sig) if posted and sig else None


@dataclass
class Pending:
    owner: int
    sample: int
    signature: tuple
    expires: float
    prompt_id: int = 0
    task_id: int = 0


class SampleActions:
    def __init__(self, engine):
        self.engine = engine
        self.conn = engine.storage.conn
        self._writes = 0
        self.active: set[tuple[int, int]] = set()
        self.versions: OrderedDict[tuple[int, int], tuple[int, int, str | None]] = OrderedDict()
        self._generation = 0
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS sample_sources (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, uid INTEGER NOT NULL,
                posted INTEGER NOT NULL, signature TEXT NOT NULL,
                PRIMARY KEY(chat_id, mid)
            );
            CREATE INDEX IF NOT EXISTS sample_sources_match ON sample_sources(uid, posted, signature);
            CREATE INDEX IF NOT EXISTS sample_sources_age ON sample_sources(posted);
            CREATE TABLE IF NOT EXISTS sample_action_receipts (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, requester INTEGER NOT NULL,
                sample_id INTEGER, score INTEGER NOT NULL, result TEXT NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(chat_id, mid)
            );
            CREATE TABLE IF NOT EXISTS sample_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL,
                sample_id INTEGER NOT NULL, uid INTEGER NOT NULL, posted INTEGER NOT NULL,
                signature TEXT NOT NULL, expires INTEGER NOT NULL, created INTEGER NOT NULL,
                state TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sample_tasks_owner ON sample_tasks(owner,state,created);
            CREATE TABLE IF NOT EXISTS sample_task_prompts (
                task_id INTEGER NOT NULL, owner INTEGER NOT NULL, prompt INTEGER NOT NULL,
                PRIMARY KEY(owner,prompt)
            );
            CREATE TABLE IF NOT EXISTS sample_task_choices (
                token TEXT PRIMARY KEY, task_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL,
                UNIQUE(task_id,chat_id,mid)
            );
            CREATE TABLE IF NOT EXISTS sample_review_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, mid INTEGER NOT NULL,
                requester INTEGER NOT NULL, sample_id INTEGER, score INTEGER, reason TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT '', deleted TEXT NOT NULL DEFAULT 'not_attempted',
                banned TEXT NOT NULL DEFAULT 'not_attempted', muted TEXT NOT NULL DEFAULT 'not_attempted',
                warned TEXT NOT NULL DEFAULT 'not_attempted', result TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'running', created INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sample_review_history_group ON sample_review_history(chat_id,created,id);
            CREATE TABLE IF NOT EXISTS sample_history_migrations (name TEXT PRIMARY KEY);
        """)

        with self.conn:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(sample_review_history)")}
            if "vision_result" not in cols:
                self.conn.execute("ALTER TABLE sample_review_history ADD COLUMN vision_result TEXT NOT NULL DEFAULT ''")
            # A restart may have interrupted an API mutation. Never replay it.
            self.conn.execute("UPDATE sample_tasks SET state='interrupted' WHERE state='processing'")
            self.conn.execute("""UPDATE sample_review_history SET state='interrupted',
                result='进程中断，未自动重试；请人工核实' WHERE state='running'""")
            if self.conn.execute("INSERT OR IGNORE INTO sample_history_migrations VALUES('receipts_v025')").rowcount:
                self.conn.execute("""INSERT INTO sample_review_history
                    (chat_id,mid,requester,sample_id,score,result,state,created,deleted,banned,muted,warned)
                    SELECT chat_id,mid,requester,sample_id,score,result,'legacy',created,
                           'legacy','legacy','legacy','legacy' FROM sample_action_receipts""")
        self._prune()

    def enabled(self, cid):
        return self.engine.storage.moderation.enabled(cid, OPTION)

    def set_enabled(self, cid, enabled):
        self.engine.storage.moderation.set_enabled(cid, OPTION, enabled)
        if not enabled:
            with self.conn:
                self.conn.execute("DELETE FROM sample_sources WHERE chat_id=?", (cid,))
            for key in list(self.versions):
                if key[0] == cid:
                    self.versions.pop(key, None)

    def observe(self, msg):
        cid = msg.chat.id
        if not self.engine.is_group_allowed(cid) or not self.enabled(cid):
            return
        user = getattr(msg, "from_user", None)
        posted = _stamp(msg.date)
        sig = _digest(msg)
        key = (cid, msg.message_id)
        self._generation += 1
        self.versions[key] = (self._generation, _stamp(getattr(msg, "edit_date", None)), sig)
        self.versions.move_to_end(key)
        while len(self.versions) > INDEX_LIMIT:
            self.versions.popitem(last=False)
        with self.conn:
            # An edit that makes a source ineligible must invalidate its old signature.
            self.conn.execute("DELETE FROM sample_sources WHERE chat_id=? AND mid=?", (cid, msg.message_id))
            if (not user or user.is_bot or getattr(msg, "sender_chat", None)
                    or getattr(msg, "forward_origin", None) or getattr(msg, "reply_to_message", None)
                    or getattr(msg, "is_automatic_forward", False) or not sig
                    or not 0 <= time.time() - posted < TTL):
                return
            self.conn.execute("INSERT INTO sample_sources VALUES (?,?,?,?,?)",
                              (cid, msg.message_id, user.id, posted, sig))
            self._writes += 1
            if self._writes == 1 or self._writes % 100 == 0:
                self.conn.execute("DELETE FROM sample_sources WHERE posted<?", (int(time.time())-TTL,))
                self.conn.execute("""DELETE FROM sample_sources WHERE rowid IN
                    (SELECT rowid FROM sample_sources ORDER BY posted DESC LIMIT -1 OFFSET ?)""", (INDEX_LIMIT,))

    def _prune(self):
        now = int(time.time())
        with self.conn:
            self.conn.execute("UPDATE sample_tasks SET state='expired' WHERE state='waiting' AND expires<=?", (now,))
            # Keep recent outcomes for support, but only fingerprints are stored in tasks.
            self.conn.execute("DELETE FROM sample_tasks WHERE state!='processing' AND created<?", (now-HISTORY_TTL,))
            self.conn.execute("DELETE FROM sample_task_choices WHERE task_id NOT IN (SELECT id FROM sample_tasks WHERE state='waiting')")
            self.conn.execute("DELETE FROM sample_task_prompts WHERE task_id NOT IN (SELECT id FROM sample_tasks)")
            self.conn.execute("DELETE FROM sample_review_history WHERE state!='running' AND created<?", (now-HISTORY_TTL,))

    @staticmethod
    def _pending(row, prompt=0):
        return Pending(row["owner"], row["sample_id"], (row["uid"],row["posted"],row["signature"]),
                       row["expires"], prompt, row["id"])

    def _task(self, owner, task_id):
        return self.conn.execute("SELECT * FROM sample_tasks WHERE owner=? AND id=?", (owner,task_id)).fetchone()

    def _new_task(self, owner, sample, sig, expires=None):
        self._prune()
        with self.conn:
            count = self.conn.execute("SELECT COUNT(*) FROM sample_tasks WHERE owner=? AND state IN ('waiting','processing')", (owner,)).fetchone()[0]
            if count >= TASK_LIMIT:
                return None
            task_id = self.conn.execute("""INSERT INTO sample_tasks
                (owner,sample_id,uid,posted,signature,expires,created,state) VALUES(?,?,?,?,?,?,?,'waiting')""",
                (owner,sample,*sig,int(expires if expires is not None else time.time()+CARD_TTL),int(time.time()))).lastrowid
        return self._pending(self._task(owner,task_id))

    def _attach_prompt(self, pending, prompt):
        if prompt:
            with self.conn:
                self.conn.execute("INSERT OR IGNORE INTO sample_task_prompts VALUES(?,?,?)",
                                  (pending.task_id,pending.owner,prompt))

    def _prompt_task(self, owner, prompt):
        row = self.conn.execute("""SELECT t.* FROM sample_task_prompts p
            JOIN sample_tasks t ON t.id=p.task_id AND t.owner=p.owner
            WHERE p.owner=? AND p.prompt=?""", (owner,prompt)).fetchone()
        return self._pending(row,prompt) if row else None

    def _choice(self, token, owner, prompt):
        row = self.conn.execute("""SELECT t.*, c.chat_id,c.mid FROM sample_task_choices c
            JOIN sample_tasks t ON t.id=c.task_id
            JOIN sample_task_prompts p ON p.task_id=t.id AND p.owner=t.owner
            WHERE c.token=? AND t.owner=? AND p.prompt=? AND t.state='waiting'""",
            (token,owner,prompt)).fetchone()
        return (self._pending(row,prompt),row["chat_id"],row["mid"]) if row else None

    @staticmethod
    def _date(stamp):
        return datetime.fromtimestamp(stamp,timezone.utc).strftime("%m-%d %H:%M UTC")

    def queue_view(self, owner, page=0):
        self._prune()
        page=max(0,min(page,999999))
        rows = self.conn.execute("""SELECT * FROM sample_tasks WHERE owner=?
            ORDER BY CASE state WHEN 'waiting' THEN 0 WHEN 'processing' THEN 1 ELSE 2 END, id DESC
            LIMIT ? OFFSET ?""",(owner,PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
        waiting = self.conn.execute("SELECT COUNT(*) FROM sample_tasks WHERE owner=? AND state='waiting'", (owner,)).fetchone()[0]
        text = [f"🔬 样本确认队列 · 待确认 {waiting} 条 · 第 {page+1} 页",
                "每笔独立确认；15 分钟有效，重启不延长。原消息仍须在 48 小时内。",
                "确认前不执行，执行中断或结果不明绝不自动重试。"]
        buttons=[]
        states={"waiting":"待确认","processing":"正在处理","expired":"已过期",
                "done":"处理结束（查看原回复或群执行明细）","interrupted":"中断，需人工核实",
                "cancelled":"已取消","invalid":"来源未能核实，未处置"}
        for row in rows[:PAGE_SIZE]:
            sid=row["sample_id"]
            text.append(f"样本 #{sid} · {states.get(row['state'],'未知')} · {self._date(row['created'])}")
            if row["state"]=="waiting":
                buttons.append([InlineKeyboardButton(f"确认样本 #{sid}",callback_data=f"sample:task:{row['id']}"),
                                InlineKeyboardButton("取消",callback_data=f"sample:cancel:{row['id']}")])
        nav=[]
        if page:
            nav.append(InlineKeyboardButton("上一页",callback_data=f"sample:queue:{page-1}"))
        if len(rows)>PAGE_SIZE:
            nav.append(InlineKeyboardButton("下一页",callback_data=f"sample:queue:{page+1}"))
        if nav: buttons.append(nav)
        buttons.append([InlineKeyboardButton("刷新队列",callback_data=f"sample:queue:{page}")])
        buttons.append([InlineKeyboardButton("⬅️ 返回机器人主菜单",callback_data="nav:private")])
        return "\n".join(text),InlineKeyboardMarkup(buttons)

    async def authorized(self, bot, cid, requester):
        """Both requester and bot must currently have real group delete + restrict rights.

        Global owner bypass of other administrative controls is deliberately not used here.
        """
        if not self.engine.is_group_allowed(cid) or not self.engine.storage.has_group(cid) or not self.enabled(cid):
            return False
        from .guard import _extract_member_rights
        try:
            for uid in (requester, bot.id):
                member = await bot.get_chat_member(cid, uid)
                if not _extract_member_rights(member).satisfies(require_delete=True, require_restrict=True):
                    return False
            return await module_allowed(self.engine, bot, cid, requester, "review", require_delete=True, require_restrict=True)
        except TelegramError:
            return False

    async def _candidate_view(self, bot, pending):
        rows = self.conn.execute("""SELECT chat_id, mid FROM sample_sources
             WHERE uid=? AND posted=? AND signature=? ORDER BY chat_id,mid LIMIT 21""", pending.signature).fetchall()
        buttons = []
        for row in rows[:20]:
            cid, mid = row["chat_id"], row["mid"]
            if not await self.authorized(bot, cid, pending.owner):
                continue
            title = self.engine.get_group_settings(cid).chat_title or str(cid)
            with self.conn:
                self.conn.execute("""INSERT OR IGNORE INTO sample_task_choices(token,task_id,chat_id,mid)
                    VALUES(?,?,?,?)""", (secrets.token_hex(8),pending.task_id,cid,mid))
            token = self.conn.execute("SELECT token FROM sample_task_choices WHERE task_id=? AND chat_id=? AND mid=?",
                                      (pending.task_id,cid,mid)).fetchone()[0]
            row_buttons = [InlineKeyboardButton(f"确认来源：{title[:24]} · #{mid}", callback_data=f"sample:pick:{token}")]
            if str(cid).startswith("-100"):
                row_buttons.append(InlineKeyboardButton("查看原消息", url=f"https://t.me/c/{str(cid)[4:]}/{mid}"))
            buttons.append(row_buttons)
            if len(buttons) == 5:
                break
        tip = ("已找到可能的群消息，请确认原群与消息编号；确认后重新按该群设置审核并执行。"
               if buttons else "未找到可验证的原群记录。请回复本诊断发送原消息链接；若消息未被开启联动后的索引记录，请在原群回复 /checkspam（先从 /config 开启联动）。")
        buttons.append([InlineKeyboardButton("查看独立确认队列",callback_data="sample:queue:0")])
        return (f"🔬 样本 #{pending.sample} · 已加入独立待确认队列\n" + tip
                + f"\n（未处置，有效至 {self._date(pending.expires)}；新转发不覆盖本任务。）",
                InlineKeyboardMarkup(buttons))

    async def offer(self, bot, msg, sample_id, report):
        uid = msg.from_user.id
        sig = _origin(msg)
        if not self.engine.is_owner(uid):
            return
        if not sig:
            await msg.reply_text(report + "\n\n⚠️ 无法验证转发的原发件人/载体。请在原群回复广告发送 /checkspam。仅存档，未处罚。",
                                 disable_web_page_preview=True)
            return
        if not 0 <= time.time() - sig[1] < TTL:
            await msg.reply_text(report + "\n\n⚠️ 原消息已超删除时限或时间无效，未处罚。", disable_web_page_preview=True)
            return
        pending = self._new_task(uid,sample_id,sig)
        if not pending:
            await msg.reply_text(report + "\n\n⚠️ 待确认队列已满，仅存档。请先处理/取消现有任务。",
                                 reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("查看队列",callback_data="sample:queue:0")]]),
                                 disable_web_page_preview=True)
            return
        tip,markup = await self._candidate_view(bot,pending)
        sent = await msg.reply_text(report + "\n\n" + tip,reply_markup=markup,disable_web_page_preview=True)
        self._attach_prompt(pending,sent.message_id)

    async def _fresh_source(self, bot, pending, cid, mid):
        """Re-fetch through Telegram forward into the requesting admin's private chat;
        never follow URLs in the advertisement itself. The returned forward must match
        the original user, date, exact payload. Remove the verifier copy best-effort."""
        if (pending.expires <= time.time() or not 0 <= time.time()-pending.signature[1] < TTL
                or not self.engine.is_owner(pending.owner) or not await self.authorized(bot, cid, pending.owner)):
            return None
        # Forwarding a message that was itself forwarded can expose the FIRST
        # author's identity rather than the member who posted it to this group.
        # Only an actual observed, direct group message establishes that actor.
        row = self.conn.execute("SELECT uid,posted,signature FROM sample_sources WHERE chat_id=? AND mid=?",
                                (cid, mid)).fetchone()
        if not row or tuple(row) != pending.signature:
            return None
        copy = None
        try:
            chat = await bot.get_chat(cid)
            if chat.type not in GROUPS or chat.id != cid or pending.expires <= time.time():
                return None
            copy = await bot.forward_message(pending.owner, cid, mid, disable_notification=True)
            if (_origin(copy) != pending.signature or pending.expires <= time.time()
                    or not 0 <= time.time()-pending.signature[1] < TTL):
                return None
            current = self.conn.execute("SELECT uid,posted,signature FROM sample_sources WHERE chat_id=? AND mid=?",
                                        (cid, mid)).fetchone()
            if not current or tuple(current) != pending.signature:
                return None
            orig = copy.forward_origin
            data = copy.to_dict()
            data.update(chat={"id": cid, "type": chat.type, "title": chat.title or str(cid)},
                        message_id=mid, date=pending.signature[1], **{"from": orig.sender_user.to_dict()})
            for key in ("forward_origin", "sender_chat", "is_automatic_forward", "reply_to_message"):
                data.pop(key, None)
            return Message.de_json(data, bot)
        except TelegramError:
            return None
        finally:
            if copy is not None:
                try:
                    await bot.delete_message(pending.owner, copy.message_id)
                except TelegramError:
                    pass

    async def on_link(self, bot, msg):
        self._prune()
        if not self.engine.is_owner(msg.from_user.id) or not getattr(msg,"reply_to_message",None):
            return False
        pending = self._prompt_task(msg.from_user.id,msg.reply_to_message.message_id)
        if not pending:
            return False
        if pending.expires <= time.time() or self._task(pending.owner,pending.task_id)["state"] != "waiting":
            await msg.reply_text("⚠️ 样本确认已失效或已处理，不再执行；请重新转发。")
            return True
        match = _LINK.fullmatch((msg.text or "").strip())
        if not match:
            await msg.reply_text("请只发送原群的 Telegram 消息链接，或在原群回复广告发送 /checkspam。")
            return True
        numeric, username, mid = match.groups()
        try:
            chat = await bot.get_chat(int("-100"+numeric) if numeric else "@"+username)
            if chat.type not in GROUPS:
                raise ValueError("not a group")
        except (TelegramError, ValueError):
            await msg.reply_text("⚠️ 无法定位原群，未处置。")
            return True
        result = await self.execute_forward(bot, pending, chat.id, int(mid))
        await msg.reply_text(result, disable_web_page_preview=True)
        return True

    async def execute_forward(self, bot, pending, cid, mid):
        # Persistently claim before awaiting the API; simultaneous clicks/restarts cannot repeat a task.
        if not self.engine.is_owner(pending.owner):
            return "⚠️ 样本确认已失效，权限不足。"
        with self.conn:
            claimed = self.conn.execute("""UPDATE sample_tasks SET state='processing'
                WHERE id=? AND owner=? AND expires>? AND state='waiting'""",
                (pending.task_id,pending.owner,time.time())).rowcount
        if not claimed:
            return "⚠️ 样本确认已失效或已处理，请重新转发。"
        state="interrupted"
        try:
            target = await self._fresh_source(bot, pending, cid, mid)
            if target is None:
                state="invalid"
                return "⚠️ 原消息已变化、不可转发、无法匹配或权限不足。未删除、未处罚。请在原群回复 /checkspam。"
            async def revalidate():
                fresh=await self._fresh_source(bot,pending,cid,mid)
                return fresh is not None and pending.expires > time.time()
            result = await self.review(bot, target, pending.owner, sample_id=pending.sample, revalidate=revalidate)
            state="done"
            return result
        finally:
            with self.conn:
                self.conn.execute("UPDATE sample_tasks SET state=? WHERE id=? AND state='processing'",
                                  (state,pending.task_id))

    async def _protect(self, bot, msg, requester):
        cid = msg.chat.id
        if not await self.authorized(bot, cid, requester):
            return "本群样本查杀未开启，或机器人/管理员缺少删除与限制成员权限"
        gs = self.engine.get_group_settings(cid)
        if not gs.enabled:
            return "本群已暂停审核"
        if not 0 <= time.time() - _stamp(msg.date) < TTL or not msg.message_id:
            return "消息已超过 48 小时或时间无效"
        user = msg.from_user
        sender_chat = getattr(msg, "sender_chat", None)
        if getattr(msg, "is_automatic_forward", False) or (sender_chat and sender_chat.id == cid):
            return "关联频道或匿名管理员身份受保护"
        if sender_chat:
            if gs.external_channel_mode == "allow":
                return "本群已放行外部频道身份"
            try:
                chat = await bot.get_chat(cid)
                if getattr(chat, "linked_chat_id", None) == sender_chat.id:
                    return "关联频道身份受保护"
            except TelegramError:
                return "无法实时核实关联频道身份"
            return None
        if not user or user.is_bot:
            return "机器人或未知发送者身份，请人工复核"
        if self.engine.is_owner(user.id) or self.engine.storage.is_trusted(cid, user.id):
            return "目标受主人或白名单保护"
        # Always fresh, independent from the owner's configured bypass or stale admin cache.
        try:
            member = await bot.get_chat_member(cid, user.id)
            if member.status not in ("member", "restricted") or (
                member.status == "restricted" and not getattr(member, "is_member", False)
            ):
                return "目标不是可核实的普通在群成员，未处罚"
        except TelegramError:
            return "无法实时核实目标身份，未处罚"
        return None

    def _history_update(self, history_id, **values):
        allowed={"score","reason","action","deleted","banned","muted","warned","result","error","state","vision_result"}
        if not values or not values.keys() <= allowed:
            raise ValueError("invalid sample history fields")
        with self.conn:
            self.conn.execute("UPDATE sample_review_history SET " + ",".join(k+"=?" for k in values) + " WHERE id=?",
                              (*values.values(),history_id))

    def history_view(self, cid, days=1, page=0):
        self._prune()
        days=days if days in (1,7,30) else 1
        page=max(0,min(page,999999))
        rows=self.conn.execute("""SELECT * FROM sample_review_history WHERE chat_id=? AND created>=?
            ORDER BY created DESC,id DESC LIMIT ? OFFSET ?""",
            (cid,int(time.time())-days*86400,PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
        group=self.engine.get_group_settings(cid).chat_title or str(cid)
        text=[f"🔬 样本查杀明细 · {group[:80]}（{cid}）",
              f"最近 {days} 天 · 第 {page+1} 页 · 时间 UTC",
              "实际成功以 Telegram 确认结果为准；未确认不等于成功。"]
        labels={"not_attempted":"未执行","confirmed":"已确认成功","failed":"未成功",
                "uncertain":"结果未确认","legacy":"旧版未细分"}
        actions={"ban":"永久封禁","mute_review":"禁言/人工复核","warn":"提醒","delete_only":"仅删除","skip":"已存在处罚"}
        states={"running":"处理中","interrupted":"中断","done":"已结束","legacy":"旧版记录"}
        for row in rows[:PAGE_SIZE]:
            score="未评分" if row["score"] is None else f"{row['score']}/100"
            text.append(f"#{row['mid']} · {self._date(row['created'])} · {score} · {states.get(row['state'],'未知')}"
                        + f"\n处置策略：{actions.get(row['action'],'未执行')}｜删除：{labels[row['deleted']]}"
                        + f"\n封禁：{labels[row['banned']]}｜禁言：{labels[row['muted']]}｜提醒：{labels[row['warned']]}"
                        + (f"\n视觉：{row['vision_result'][:100]}" if row["vision_result"] else "")
                        + (f"\n理由：{row['reason'][:160]}" if row["reason"] else "")
                        + (f"\n失败或未确认原因：{row['error'][:160]}" if row["error"] else "")
                        + (f"\n结果：{row['result'][:240]}" if row["result"] else ""))
        if not rows: text.append("暂无符合日期范围的记录")
        buttons=[[InlineKeyboardButton(("✓ " if d==days else "")+f"{d}天",callback_data=f"sample:history:{cid}:{d}:0") for d in (1,7,30)]]
        nav=[]
        if page: nav.append(InlineKeyboardButton("上一页",callback_data=f"sample:history:{cid}:{days}:{page-1}"))
        if len(rows)>PAGE_SIZE: nav.append(InlineKeyboardButton("下一页",callback_data=f"sample:history:{cid}:{days}:{page+1}"))
        if nav: buttons.append(nav)
        buttons.append([InlineKeyboardButton("刷新",callback_data=f"sample:history:{cid}:{days}:{page}")])
        buttons.append([InlineKeyboardButton("⬅️ 返回样本查杀设置",callback_data=f"cfg:sample_menu:{cid}")])
        return "\n\n".join(text),InlineKeyboardMarkup(buttons)

    async def history_authorized(self, bot, cid, requester):
        # Turning the feature off must not remove access to earlier receipts.
        if not self.engine.is_group_allowed(cid) or not self.engine.storage.has_group(cid):
            return False
        from .guard import _extract_member_rights
        try:
            return (_extract_member_rights(await bot.get_chat_member(cid,requester)).satisfies(require_delete=True,require_restrict=True)
                    and await module_allowed(self.engine, bot, cid, requester, "review", require_delete=True, require_restrict=True))
        except TelegramError:
            return False

    async def review(self, bot, msg, requester, *, sample_id=None, revalidate=None):
        key = (msg.chat.id, msg.message_id)
        if key in self.active:
            return "此原消息正在复查，请等待，不重复执行。"
        self.active.add(key)
        history_id=None
        try:
            # Do not write arbitrary unauthorized lookups to a group's history.
            if not await self.authorized(bot,key[0],requester):
                return "⚠️ 样本查杀：本群样本查杀未开启，或机器人/管理员缺少删除与限制成员权限。未处置。"
            self._prune()
            with self.conn:
                history_id=self.conn.execute("""INSERT INTO sample_review_history(chat_id,mid,requester,sample_id,created)
                    VALUES(?,?,?,?,?)""", (*key,requester,sample_id,int(time.time()))).lastrowid
            def progress(**values):
                self._history_update(history_id,**values)
            result = await self._review(bot, msg, requester, sample_id=sample_id, revalidate=revalidate,progress=progress)
            progress(result=result[:600],state="done")
            return result
        finally:
            if history_id is not None:
                with self.conn:
                    self.conn.execute("""UPDATE sample_review_history SET state='interrupted',
                        result='处理中断，未自动重试；请人工核实' WHERE id=? AND state='running'""",(history_id,))
            self.active.discard(key)

    async def _review(self, bot, msg, requester, *, sample_id=None, revalidate=None, progress):
        cid, mid = msg.chat.id, msg.message_id
        err = await self._protect(bot, msg, requester)
        if err:
            return f"⚠️ 样本查杀：{err}。未处置。"
        existing = self.conn.execute("SELECT result FROM sample_action_receipts WHERE chat_id=? AND mid=?", (cid, mid)).fetchone()
        if existing:
            return "已有查杀记录，不重复执行：" + existing["result"]
        gs = self.engine.get_group_settings(cid)
        cache_revision = self.engine.audit_cache_revision(cid)
        if not self.engine.llm.is_configured:
            return "⚠️ 未配置 AI，未确认广告，不执行处罚。"
        channel = getattr(msg, "sender_chat", None)
        clean = 0 if channel else self.engine.storage.get_session_clean_count(cid, msg.from_user.id)
        xray = extract_xray(msg, is_edited=bool(msg.edit_date))
        from .moderation_v22 import pilot_moderation
        mod = pilot_moderation(self.engine, cid)
        if mod and not self.engine.mod_v22.try_ai(time.monotonic()):
            return "⚠️ AI 服务暂时退避，未确认广告，未处罚。"
        try:
            profile = {} if channel else await self.engine.get_profile(bot, msg.from_user)
            image = await extract_image_data_url(bot, msg) if gs.vision_enabled and self.engine.llm.review_vision_supported else None
            summary = xray.format_for_ai(profile=profile, recent_context=[], user_fragments=[],
                                         clean_count=clean, vision_attached=bool(image))
            self.engine.storage.inc_metric(cid, "ai_checks")
            verdict = await self.engine.llm.classify(summary_text=summary, group_topic=gs.group_topic,
                                                      image_data_url=image, allow_vision=gs.vision_enabled, chat_id=cid)
            visual = vision_result_label(verdict, bool(image))
            progress(vision_result=visual)
            if verdict.used_vision:
                self.engine.storage.inc_metric(cid, "vision_checks")
            self.engine.storage.record_token_usage(cid, verdict.prompt_tokens, verdict.completion_tokens, verdict.cached_tokens)
            if mod:
                self.engine.mod_v22.ai_available(cid)
        except asyncio.CancelledError:
            if mod:
                self.engine.mod_v22.release_probe()
            raise
        except Exception as exc:
            category=type(exc).__name__
            failure = {"AIContradiction":"AI 裁决矛盾，需人工复核",
                       "AIBudgetExceeded":"本群 AI 用量已达上限",
                       "AIReviewPolicyChanged":"本群识图设置已变化，请重新复查"}.get(category,"AI 审核异常")
            if mod:
                if category in ("AIContradiction","AIBudgetExceeded","AIReviewPolicyChanged"):
                    self.engine.mod_v22.release_probe()
                else:
                    self.engine.mod_v22.ai_failure(cid, time.monotonic(), attempted=True)
            if category not in ("AIBudgetExceeded","AIReviewPolicyChanged"):
                self.engine.storage.inc_metric(cid, "ai_errors")
            if category=="AIContradiction" and not gs.dry_run:
                self.engine._queue_review(msg,"ai_contradiction",failure)
                await self.engine._review_alert(bot,msg,"ai_contradiction",failure)
            progress(reason=failure,vision_result="无有效 AI 裁决；未确认识图")
            return f"⚠️ {failure}，未确认广告，未处罚。"
        # This additional opt-in path is conservative: inconsistent label/score never auto-punishes.
        flags, boost, _ = analyze_profile_risk(profile, clean_count=clean)
        minimum = 35 if any("隔断混淆" in f or "引流" in f for f in flags) else 45
        score = min(100, verdict.score + boost) if boost > 0 and verdict.score >= minimum else verdict.score
        progress(score=score,reason=verdict.reason[:500])
        if revalidate and not await revalidate():
            return "⚠️ 审核期间原消息已变化或不可读取，未处罚。"
        err = await self._protect(bot, msg, requester)
        if err:
            return f"⚠️ 样本查杀：{err}。未处置。"
        if not await module_allowed(self.engine, bot, cid, requester, "review", require_delete=True, require_restrict=True):
            return "⚠️ 审核模块权限已变化，未处罚。"
        current = self.engine.get_group_settings(cid)
        if self.engine.audit_cache_revision(cid) != cache_revision:
            return "⚠️ 群审核配置或 AI 设置已变化，请重新查杀；未处罚。"
        # If scoring context changed during the review, a new review is required.
        if (gs.group_topic, gs.vision_enabled) != (current.group_topic, current.vision_enabled) or (gs.dry_run and not current.dry_run):
            return "⚠️ 群审核配置已变化，请重新查杀。"
        action = ("ban" if score >= current.spam_score else "mute_review"
                  if current.gray_zone_mute and score >= max(60, current.spam_score-15) else None)
        reason = f"样本复查{f' #{sample_id}' if sample_id else ''}：{verdict.reason}"
        if not verdict.is_spam or not action:
            return f"🔎 原群复查 {score}/100，未达到明确广告处置条件，未处罚。\n视觉：{visual}"
        # A dry-run does not consume a real-action reservation.
        if not current.dry_run:
            with self.conn:
                self.conn.execute("DELETE FROM sample_action_receipts WHERE created<?", (int(time.time())-TTL,))
                claimed = self.conn.execute("INSERT OR IGNORE INTO sample_action_receipts VALUES (?,?,?,?,?,?,?)",
                                            (cid, mid, requester, sample_id, score, "执行中/待核实", int(time.time()))).rowcount
            if not claimed:
                return "已有执行记录，不重复处置。"
        try:
            result = await self.engine.enforce_action(bot, msg, current, action=action,
                      trigger_type=("ai_vision" if verdict.used_vision else "ai_text") if action=="ban" else "gray_zone",
                      score=score, reason=reason, xray=xray, profile=profile, exact_sample=True, sample_progress=progress,
                      cache_revision=cache_revision,
                      retry_requester=requester, retry_revalidate=revalidate,
                      confirmed_high_risk=(verdict.is_spam and verdict.score >= max(65,current.spam_score)))
            result = result or "未完成操作；请人工复核"
        except Exception:
            result = "执行异常，结果不确定；请人工复核，不自动重试"
        if not current.dry_run:
            with self.conn:
                self.conn.execute("UPDATE sample_action_receipts SET result=? WHERE chat_id=? AND mid=?", (result, cid, mid))
        return f"🛡 样本查杀结果\n群：{current.chat_title or cid}（{cid}） · 原消息 #{mid}\n风险分：{score}/100\n视觉：{visual}\n理由：{verdict.reason[:300]}\n{result}"


def service(context):
    return context.application.bot_data["sample_actions"]


async def cmd_checkspam(update, context):
    msg = update.message
    user = update.effective_user
    if not msg or not user or getattr(msg, "sender_chat", None):
        return
    s = service(context)
    if not await s.authorized(context.bot, msg.chat.id, user.id):
        # No feedback to ordinary unauthorized users, but tell real administrators
        # when their group switch or bot rights prevent this administrative action.
        from .guard import _extract_member_rights
        try:
            rights = _extract_member_rights(await context.bot.get_chat_member(msg.chat.id, user.id))
        except TelegramError:
            return
        if rights.is_admin and s.engine.is_group_allowed(msg.chat.id):
            s.engine.mark_command_handled(msg.chat.id, msg.message_id)
            await msg.reply_text("⚠️ 本群样本查杀未开启或权限不足，请检查 /config 和机器人管理权限。")
        return
    s.engine.mark_command_handled(msg.chat.id, msg.message_id)
    target = msg.reply_to_message
    if not target or target.chat.id != msg.chat.id:
        await msg.reply_text("请回复本群真实广告消息发送 /checkspam。")
        return
    # Revalidate through the observed source index if available. A reply to an
    # unsupported carrier can still be explicitly checked using its actual message.
    sig = _digest(target)
    key = (target.chat.id, target.message_id)
    version = s.versions.get(key)
    if version and (version[1], version[2]) != (_stamp(target.edit_date), sig):
        await msg.reply_text("⚠️ 原消息已编辑，请重新回复最新消息复查。")
        return
    async def revalidate():
        latest = s.versions.get(key)
        return latest == version
    result = await s.review(context.bot, target, user.id, revalidate=revalidate)
    # Keep member details out of the group receipt when possible.
    try:
        await context.bot.send_message(user.id, result, disable_web_page_preview=True)
        await msg.reply_text("🔎 复查结果已发送私聊。")
    except TelegramError:
        # AI reasons may contain sender profile information. Do not spill the
        # private detailed receipt into the group when DM delivery is blocked.
        await msg.reply_text("🔎 复查已结束，但无法发送私聊。请私聊机器人 /start 后，"
                             "由管理员在 /config → 样本查杀联动 → 详细执行记录查看结果。")


async def handle_sample_callback(update, context):
    q = update.callback_query
    s = service(context)
    if (not q or not q.message or q.message.chat.type != ChatType.PRIVATE
            or q.message.chat.id != q.from_user.id):
        if q: await q.answer("请在本人私聊中操作",show_alert=True)
        return
    s._prune()
    pieces=q.data.split(":")
    action=pieces[1]
    if action=="history":
        cid,days,page=map(int,pieces[2:])
        if not await s.history_authorized(context.bot,cid,q.from_user.id):
            await q.answer("仅本群有删除及限制权限的真实管理员可查看",show_alert=True)
            return
        text,markup=s.history_view(cid,days,page)
        await q.answer("已刷新查杀明细")
        try: await q.edit_message_text(text,reply_markup=markup,disable_web_page_preview=True)
        except TelegramError: pass
        return
    if not s.engine.is_owner(q.from_user.id):
        await q.answer("仅当前 Bot 主人可管理自己的样本队列",show_alert=True)
        return
    uid=q.from_user.id
    if action=="queue":
        text,markup=s.queue_view(uid,int(pieces[2]))
        await q.answer("已打开样本队列")
        # In-place navigation on queue/dashboard; individual source-bound
        # cards stay intact because their message IDs bind the confirmation.
        old_text=getattr(q.message,"text","") or ""
        if old_text.startswith(("🔬 样本确认队列","🛡 欢迎使用")):
            try: await q.edit_message_text(text,reply_markup=markup,disable_web_page_preview=True)
            except TelegramError: pass
        else:
            await q.message.reply_text(text,reply_markup=markup,disable_web_page_preview=True)
        return
    if action in ("task","cancel"):
        row=s._task(uid,int(pieces[2]))
        if not row or row["state"]!="waiting":
            await q.answer("任务已过期或已处理",show_alert=True)
            return
        pending=s._pending(row)
        if action=="cancel":
            with s.conn:
                changed=s.conn.execute("UPDATE sample_tasks SET state='cancelled' WHERE id=? AND owner=? AND state='waiting'",
                                       (pending.task_id,uid)).rowcount
            await q.answer("已取消" if changed else "任务已处理")
            text,markup=s.queue_view(uid)
            try: await q.edit_message_text(text,reply_markup=markup,disable_web_page_preview=True)
            except TelegramError: pass
            return
        await q.answer("正在重新检查候选来源…")
        text,markup=await s._candidate_view(context.bot,pending)
        sent=await q.message.reply_text(text,reply_markup=markup,disable_web_page_preview=True)
        s._attach_prompt(pending,sent.message_id)
        return
    if action!="pick":
        return
    choice=s._choice(pieces[2],uid,q.message.message_id)
    if not choice:
        await q.answer("确认已失效，请重新转发或查看队列。", show_alert=True)
        return
    await q.answer("正在核验原消息并复查…")
    result = await s.execute_forward(context.bot, *choice)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    await q.message.reply_text(result, disable_web_page_preview=True,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("返回样本队列",callback_data="sample:queue:0")],[InlineKeyboardButton("返回主菜单",callback_data="nav:private")]]))
