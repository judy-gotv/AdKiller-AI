"""Durable, bounded Telegram invitation cards for the free games.

Cards are read-only projections of the actual game state. Sending failures never
roll back gameplay, and an ambiguous send is never automatically replayed.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import unicodedata

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, Forbidden, RetryAfter

from .games_store import KINDS, safe_name
from .worlds_store import WORLD_KINDS

logger = logging.getLogger(__name__)
ROOM_RULES = {
    "landlord": "经典斗地主 · 三人竞赛",
    "sichuan": "四川血战麻将 · 定缺",
    "guangdong": "广东麻将 · 本群胡牌规则",
    "guandan": "双副牌 · 双人搭档",
    "paodekuai": "跑得快 · 48张牌",
    "tractor": "双副牌升级 · 四人搭档",
}
ICONS = dict(zip(KINDS, ("♠️", "🀄", "🀄", "♥️", "♣️", "♦️")))
WORLD_ICONS = dict(zip(WORLD_KINDS, ("🌾", "🧧", "♟️", "🪐", "☁️", "🥬", "🚙", "⚡")))
WORLD_TTL = 86400
PENDING_TTL = 90
# Temporary group command responses only; active invitation cards have their own lifecycle.
ENTRY_TTL_DEFAULT = 120
ENTRY_TTLS = (0,30,60,120,300,600,1800)

def entry_ttl_label(seconds):
    return "不自动删除" if not seconds else f"{seconds}秒" if seconds<60 else f"{seconds//60}分钟"


def card_name(name):
    # A public bot message must not echo a user-supplied mention, URL or
    # phone number. Keep a short readable nickname without link punctuation.
    plain="".join(c if unicodedata.category(c)[0] in {"L","M","N"} or c==" " else " " for c in safe_name(name))
    return re.sub(r"\d{5,}","…"," ".join(plain.split()))[:24] or "群成员"


class GameInvites:
    def __init__(self, games):
        self.games = games
        self.conn = games.store.conn
        self.main_available = False
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS game_invite_settings(
            chat_id INTEGER PRIMARY KEY, rooms INTEGER NOT NULL DEFAULT 0,
            worlds INTEGER NOT NULL DEFAULT 0, direct INTEGER NOT NULL DEFAULT 0,
            entry_ttl INTEGER NOT NULL DEFAULT 120);
        CREATE TABLE IF NOT EXISTS game_invite_cards(
            chat_id INTEGER NOT NULL, card_key TEXT NOT NULL, kind TEXT NOT NULL,
            subject TEXT NOT NULL, requested_by INTEGER NOT NULL, thread_id INTEGER,
            created REAL NOT NULL, next_at REAL NOT NULL, status TEXT NOT NULL,
            message_id INTEGER, digest TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(chat_id,card_key));
        CREATE INDEX IF NOT EXISTS game_invite_due ON game_invite_cards(status,next_at);
        """)
        # A send interrupted after the remote call may have succeeded. Never
        # recreate a group message without a verified message ID.
        with self.conn:
            if "entry_ttl" not in {r[1] for r in self.conn.execute("PRAGMA table_info(game_invite_settings)")}:
                self.conn.execute("ALTER TABLE game_invite_settings ADD COLUMN entry_ttl INTEGER NOT NULL DEFAULT 120")
            self.conn.execute("UPDATE game_invite_cards SET status='unknown' WHERE status='sending'")

    def settings(self,cid):
        row=self.conn.execute("SELECT rooms,worlds,direct FROM game_invite_settings WHERE chat_id=?",(cid,)).fetchone()
        return tuple(map(bool,row)) if row else (False,False,False)

    def set(self,cid,key,enabled):
        if key not in {"rooms","worlds","direct"} or type(cid) is not int or cid>=0 or type(enabled) is not bool:
            raise ValueError("无效邀请卡设置")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO game_invite_settings(chat_id) VALUES(?)",(cid,))
            self.conn.execute(f"UPDATE game_invite_settings SET {key}=? WHERE chat_id=?",(int(enabled),cid))

    def entry_ttl(self,cid):
        row=self.conn.execute("SELECT entry_ttl FROM game_invite_settings WHERE chat_id=?",(cid,)).fetchone()
        return int(row[0]) if row and row[0] in ENTRY_TTLS else ENTRY_TTL_DEFAULT

    def set_entry_ttl(self,cid,seconds):
        if type(cid) is not int or cid>=0 or type(seconds) is not int or seconds not in ENTRY_TTLS:
            raise ValueError("无效入口消息清理时间")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO game_invite_settings(chat_id) VALUES(?)",(cid,))
            self.conn.execute("UPDATE game_invite_settings SET entry_ttl=? WHERE chat_id=?",(seconds,cid))

    async def reply_entry(self,msg,bot,text,**kwargs):
        # No reply quote: the originating command may already be removed by
        # moderation. Persist only the exact bot-authored message ID returned.
        cid=msg.chat.id
        sent=await msg.reply_text(text,do_quote=False,**kwargs)
        ttl=self.entry_ttl(cid)
        mid=getattr(sent,"message_id",None)
        if ttl>0 and type(mid) is int and mid>0 and self.games.allowed_group(cid):
            self.games.engine.schedule_auto_delete(bot,cid,mid,ttl,persist=True)
        return sent

    async def detect_main_app(self):
        try:
            async with asyncio.timeout(5):
                me=await self.games.bot.get_me()
            self.main_available=getattr(me,"has_main_web_app",False) is True
        except Exception:
            self.main_available=False
        return self.main_available

    def direct(self,cid):
        name=getattr(self.games.bot,"username","")
        return bool(self.settings(cid)[2] and self.main_available and name and re.fullmatch(r"[A-Za-z0-9_]{5,32}",name))

    def link(self,cid,payload,*,private=False):
        name=getattr(self.games.bot,"username","")
        if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}",name):
            return ""
        return f"https://t.me/{name}?{'startapp' if self.direct(cid) and not private else 'start'}={payload}"

    def buttons(self,cid,payload,label):
        link=self.link(cid,payload)
        if not link:return []
        rows=[[InlineKeyboardButton(label if self.direct(cid) else label+"（私聊入口）",url=link)]]
        if self.direct(cid):
            rows.append([InlineKeyboardButton("备用私聊入口",url=self.link(cid,payload,private=True))])
        return rows

    def directory(self,cid):
        """Compact, live-gated directory: each button targets its exact game."""
        rows=[];sections=[];fallback=[]
        for kinds,icons,prefix,title,active in (
            (WORLD_KINDS,WORLD_ICONS,"worlds","🌏 联机世界",self.games.worlds.mode_active),
            (KINDS,ICONS,"games","🀄 棋牌娱乐",self.games.mode_active),
        ):
            buttons=[];labels=[]
            for k,v in kinds.items():
                if not active(cid,k):continue
                payload=f"worlds_{-cid}_{k}" if prefix=="worlds" else f"games_{-cid}_k_{k}"
                link=self.link(cid,payload)
                if not link:continue
                labels.append(v[0])
                buttons.append(InlineKeyboardButton(f"{icons[k]} {v[0]}",url=link))
            if not buttons:continue
            sections.append(f"{title}（{len(buttons)} 款）"+"：\n"+"、".join(labels))
            # Long names remain on full-width rows; shorter adjacent buttons pair.
            row=[]
            for b in buttons:
                if len(b.text)>12:
                    if row:rows.append(row);row=[]
                    rows.append([b]);continue
                row.append(b)
                if len(row)==2:rows.append(row);row=[]
            if row:rows.append(row)
            if self.direct(cid):
                fallback.append(InlineKeyboardButton("私聊："+title[2:].strip(),url=self.link(cid,f"{prefix}_{-cid}",private=True)))
        if not rows:return "",[]
        if fallback:rows.append(fallback)
        n=sum(1 for row in rows for b in row if not b.text.startswith("私聊："))
        return "\n\n".join([f"🎮 免费游戏大厅 · 已开放 {n} 款",*sections,"👇 点击下方游戏名称进入"+("（直开失败可用私聊入口）" if fallback else "（机器人私聊入口）")]),rows

    def _queue(self,cid,key,kind,subject,uid,thread,now):
        old=self.conn.execute("SELECT * FROM game_invite_cards WHERE chat_id=? AND card_key=?",(cid,key)).fetchone()
        if old:
            if kind=="room" or old["status"] in {"pending","sending","live","unknown"}:
                return False
            if now-old["created"]<WORLD_TTL:return False
        # A malicious rapid create/leave loop cannot flood the bot's groups.
        if self.conn.execute("SELECT COUNT(*) FROM game_invite_cards WHERE created>?",(now-60,)).fetchone()[0]>=50:return False
        if self.conn.execute("SELECT COUNT(*) FROM game_invite_cards WHERE chat_id=? AND created>?",(cid,now-60)).fetchone()[0]>=6:return False
        if self.conn.execute("SELECT COUNT(*) FROM game_invite_cards WHERE chat_id=? AND requested_by=? AND created>?",(cid,uid,now-30)).fetchone()[0]>=2:return False
        if self.conn.execute("SELECT COUNT(*) FROM game_invite_cards WHERE status IN ('pending','sending','live')").fetchone()[0]>=600:return False
        with self.conn:
            self.conn.execute("""INSERT OR REPLACE INTO game_invite_cards
                (chat_id,card_key,kind,subject,requested_by,thread_id,created,next_at,status)
                VALUES(?,?,?,?,?,?,?,?,'pending')""",(cid,key,kind,subject,uid,thread,now,now))
        return True

    def queue_room(self,r,uid,now):
        cid=r["chat_id"]
        if not self.settings(cid)[0] or not self.games.mode_active(cid,r["kind"]):return False
        return self._queue(cid,"r:"+r["id"],"room",r["id"],uid,None,now)

    def queue_world(self,cid,kind,uid,thread,now):
        if not self.settings(cid)[1] or not self.games.worlds.active(cid):return False
        if kind!="all" and not self.games.worlds.mode_active(cid,kind):return False
        thread=thread if type(thread) is int and thread>0 else None
        return self._queue(cid,f"w:{kind}:{thread or 0}","world",kind,uid,thread,now)

    def _room(self,row,now):
        cid,rid=row["chat_id"],row["subject"]
        room=self.games.store.room(cid,rid)
        if not room:return "🀄 好友房 "+rid[-8:].upper()+" · 已关闭",[],True
        kind=room["kind"];label,capacity,_=KINDS[kind]
        seats=self.games.store.seats(rid)
        host=next((card_name(s["name"]) for s in seats if s["user_id"]==room["host"]),"群成员")
        phase=room["phase"]
        open_=self.settings(cid)[0] and self.games.mode_active(cid,kind)
        terminal=phase=="finished" or not open_ or (phase=="waiting" and room["deadline"]<=now)
        state=("已结束" if phase=="finished" else "已关闭" if terminal else "对局中" if phase=="playing"
               else "满员 · 等待开局" if len(seats)==capacity else "等待开局")
        title=f"{ICONS[kind]} {label} · 好友房 {rid[-8:].upper()}"
        text=(f"{title}\n当前房主：{host}\n场馆：好友牌桌（{capacity}人桌 · 已坐{len(seats)}人 · {state}）"
              f"\n规则：{ROOM_RULES[kind]}\n免费竞技，仅游戏战绩。")
        rows=[]
        if not terminal and phase=="waiting" and len(seats)<capacity:
            text+="\n👇 点击下方进入指定牌桌入座"
            rows=self.buttons(cid,f"games_{-cid}_{rid}",f"{ICONS[kind]} 加入{label}牌桌")
        return text,rows,terminal

    def _world_status(self,kind,now):
        w=self.games.worlds.store.worlds[kind]
        # Public aggregate data only; no personal inventories or player IDs.
        if kind=="farm":
            c=w._counts();s=w._world()
            return f"合作经营中 · 农场 {c['farm']} 人 / 餐厅 {c['restaurant']} 人 · 累计出餐 {s['served']} 道"
        if kind=="beast":
            from .world_beast import phase_label
            e=w._event()
            return f"{phase_label(e)} · 生命 {e['hp']}/{e['max_hp']} · 参与 {e['participants']} 人" if e else "等待主人安排活动"
        if kind=="chess":
            c=w._config()
            return f"赛季 {c['season']} · 第 {c['round_no']} 轮 · {w._active_count()} 桌进行中"
        if kind=="planet":
            s=w._latest();t=w._totals()
            stage="等待开启赛季" if s is None else f"第{s['id']}赛季"+("已结束" if s["closed_at"] is not None else "进行中")
            return f"{stage} · 大气 {t['atmosphere']} / 海洋 {t['ocean']} / 森林 {t['forest']} 个区域"
        if kind=="friendfarm":
            return f"好友种植互助 · {w.conn.execute('SELECT count(*) FROM ff_player').fetchone()[0]} 位农友"
        if kind=="parking":
            s=w.stats(now)
            return f"好友抢车位 · {s['players']} 位车友 / {s['parked']} 辆停放中"
        if kind=="charging":
            s=w.stats(now)
            return f"好友充电 · {s['players']} 位车友 / {s['parked']} 辆充电中"
        from .world_island import world_day
        _,routes=w._landscape(world_day(now))
        return f"探索贸易开放 · 今日通航 {sum(r['open'] for r in routes)}/{len(routes)} 条"

    def _world(self,row,now):
        cid,subject=row["chat_id"],row["subject"]
        terminal=(not self.settings(cid)[1] or not self.games.worlds.active(cid)
                  or now-row["created"]>=WORLD_TTL)
        kinds=[k for k in WORLD_KINDS if (subject=="all" or k==subject) and self.games.worlds.mode_active(cid,k)]
        if terminal or not kinds:return "🌏 大型联机世界 · 邀请已关闭\n如需新入口，请在原群发送 /worlds。",[],True
        text=["🌏 大型联机世界 · 活动邀请" if subject=="all" else f"{WORLD_ICONS[subject]} {WORLD_KINDS[subject][0]} · 活动邀请"]
        rows=[]
        for k in kinds:
            text += [f"{WORLD_ICONS[k]} {WORLD_KINDS[k][0]}",
                     f"状态：{self._world_status(k,now)}",
                     f"玩法：{WORLD_KINDS[k][1]}"]
            link=self.link(cid,f"worlds_{-cid}_{k}")
            if link:rows.append([InlineKeyboardButton(f"{WORLD_ICONS[k]} 进入{WORLD_KINDS[k][0]}"+("" if self.direct(cid) else "（私聊）"),url=link)])
        if subject=="all":
            cards=[k for k in KINDS if self.games.mode_active(cid,k)]
            if cards:
                text.append("🀄 棋牌娱乐："+ "、".join(KINDS[k][0] for k in cards))
                entries=[InlineKeyboardButton(f"{ICONS[k]} {KINDS[k][0]}",url=self.link(cid,f"games_{-cid}_k_{k}")) for k in cards if self.link(cid,f"games_{-cid}_k_{k}")]
                rows.extend([entries[i:i+2] for i in range(0,len(entries),2)])
        text.append("👇 选择游戏进入可视化界面 · 免费合作与竞技")
        if self.direct(cid):
            rows.append([InlineKeyboardButton("备用私聊入口",url=self.link(cid,f"worlds_{-cid}"+(f"_{subject}" if subject!="all" else ""),private=True))])
            if subject=="all" and cards:
                rows.append([InlineKeyboardButton("棋牌备用私聊入口",url=self.link(cid,f"games_{-cid}",private=True))])
        return "\n".join(text),rows,False

    def _set_status(self,row,status,now,*,message_id=None,digest=""):
        with self.conn:
            self.conn.execute("""UPDATE game_invite_cards SET status=?,next_at=?,message_id=COALESCE(?,message_id),digest=?
                WHERE chat_id=? AND card_key=?""",(status,now,message_id,digest,row["chat_id"],row["card_key"]))

    async def step(self,now):
        rows=self.conn.execute("""SELECT * FROM game_invite_cards WHERE status IN ('pending','live') AND next_at<=?
            ORDER BY next_at LIMIT 8""",(now,)).fetchall()
        for row in rows:
            try:
                await self._deliver(row,now)
            except asyncio.CancelledError:raise
            except Exception:
                logger.warning("Game invitation projection failed")
                self._set_status(row,"live" if row["message_id"] else "unknown",now+60,digest=row["digest"])
        with self.conn:
            self.conn.execute("DELETE FROM game_invite_cards WHERE status NOT IN ('pending','live','sending') AND created<?",(now-7*86400,))
            self.conn.execute("""DELETE FROM game_invite_cards WHERE rowid IN (
                SELECT rowid FROM game_invite_cards WHERE status NOT IN ('pending','live','sending')
                ORDER BY created DESC LIMIT -1 OFFSET 5000)""")

    async def _deliver(self,row,now):
        cid=row["chat_id"]
        if not self.games.allowed_group(cid):
            self._set_status(row,"closed",now);return
        if row["status"]=="live" and now-row["created"]>2*86400:
            self._set_status(row,"closed",now);return
        if row["status"]=="pending" and (now-row["created"]>PENDING_TTL or not self.games.allowed_group(cid)):
            self._set_status(row,"closed",now);return
        text,rows,terminal=self._room(row,now) if row["kind"]=="room" else self._world(row,now)
        if row["status"]=="pending":
            if terminal or not rows or not await self.games.current_member(cid,row["requested_by"]):
                self._set_status(row,"closed",now);return
            # Membership lookup yields; repeat authoritative checks after it.
            text,rows,terminal=self._room(row,time.time()) if row["kind"]=="room" else self._world(row,time.time())
            if terminal or not rows:
                self._set_status(row,"closed",now);return
        digest=hashlib.sha256(repr((text,[[ (b.text,b.url) for b in r] for r in rows])).encode()).hexdigest()
        delay=15 if row["kind"]=="room" else 60
        if row["status"]=="live" and row["digest"]==digest:
            self._set_status(row,"closed" if terminal else "live",now+delay,digest=digest);return
        keyboard=InlineKeyboardMarkup(rows) if rows else InlineKeyboardMarkup([])
        try:
            if row["status"]=="pending":
                self._set_status(row,"sending",now)
                async with asyncio.timeout(5):
                    result=await self.games.bot.send_message(chat_id=cid,text=text,reply_markup=keyboard,link_preview_options=LinkPreviewOptions(is_disabled=True),
                        **({"message_thread_id":row["thread_id"]} if row["thread_id"] else {}))
                mid=getattr(result,"message_id",None)
                if type(mid) is not int or mid<=0:raise ValueError("missing message ID")
                self._set_status(row,"live",now+delay,message_id=mid,digest=digest)
            else:
                async with asyncio.timeout(5):
                    await self.games.bot.edit_message_text(chat_id=cid,message_id=row["message_id"],text=text,reply_markup=keyboard,link_preview_options=LinkPreviewOptions(is_disabled=True))
                self._set_status(row,"closed" if terminal else "live",now+delay,digest=digest)
        except RetryAfter as exc:
            if row["status"]=="pending":
                self._set_status(row,"closed",now)
            else:
                delay=exc.retry_after
                if hasattr(delay,"total_seconds"):delay=delay.total_seconds()
                self._set_status(row,"live",now+max(60,float(delay)),digest=row["digest"])
        except Forbidden:
            self._set_status(row,"closed",now)
        except BadRequest as exc:
            # Deleted/inaccessible cards are not recreated; not-modified is success.
            if row["status"]=="live" and "message is not modified" in str(exc).lower():
                self._set_status(row,"closed" if terminal else "live",now+delay,digest=digest)
            else:self._set_status(row,"closed",now)
        except asyncio.CancelledError:raise
        except Exception:
            # Ambiguous new message: never blindly re-send. Edits are idempotent.
            self._set_status(row,"unknown" if row["status"]=="pending" else "live",now+60,digest=row["digest"])

    def recent(self,cid,kind):
        rows=self.conn.execute("""SELECT status,count(*) n FROM game_invite_cards
            WHERE chat_id=? AND kind=? AND created>? GROUP BY status""",(cid,kind,time.time()-86400))
        counts={r["status"]:r["n"] for r in rows}
        return f"近24h 活跃卡 {counts.get('live',0)} · 未确认 {counts.get('unknown',0)} · 已关闭 {counts.get('closed',0)}"

    async def run(self):
        last_check=time.time()
        while True:
            try:
                now=time.time()
                if now-last_check>=600:
                    if self.conn.execute("SELECT 1 FROM game_invite_settings WHERE direct=1 LIMIT 1").fetchone():
                        await self.detect_main_app()
                    last_check=now
                await self.step(now)
            except asyncio.CancelledError:raise
            except Exception:logger.warning("Game invitation worker failed")
            await asyncio.sleep(2)
