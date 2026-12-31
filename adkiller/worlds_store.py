"""Separate, installation-wide cooperative world games. No shared paid economy.

Groups only store admission switches; every world uses the same installation's
SQLite DB and verified Telegram account ID, independent of which allowed group
was used to enter. Never mix these resources with moderation, shops or raffles.
"""
from __future__ import annotations

import logging
import hashlib
import json
import re
from collections import deque
import time
from pathlib import Path

from .group_migration import group_held

logger = logging.getLogger(__name__)
WORLD_KINDS = {
    "farm": ("农场与餐厅", "生产、配送、烹饪和服务，真人共同经营"),
    "beast": ("全服打年兽", "节庆攻城、共享血条、轮流协作、除夕决战"),
    "chess": ("家乡象棋战", "自选城市、合法象棋、全城投票、城市荣誉"),
    "planet": ("星球改造计划", "全服协作、分区改造、气候海洋森林、多季接力"),
    "island": ("浮岛天空世界", "漂移地图、动态航线、运输贸易、虚拟岛屿争夺"),
    "friendfarm": ("好友农场", "田园种植、好友偷菜、互助、公会与天气"),
    "parking": ("同年回忆-抢车位", "好友空位、离线停车收益、贴条与车辆升级"),
    "charging": ("抢充电桩", "好友充电桩、离线充电奖励、拔枪罚款与电动车升级"),
}
WORLD_START = re.compile(r"worlds_([1-9][0-9]{0,18})(?:_(farm|beast|chess|planet|island|friendfarm|parking|charging))?(?:_([fg])_([0-9a-f]{16}))?\Z")

def valid_invite(kind, invite_type, code):
    return (isinstance(code,str) and re.fullmatch(r"[0-9a-f]{16}",code) is not None
            and (invite_type=="f" and kind in {"friendfarm","parking","charging"}
                 or invite_type=="g" and kind=="friendfarm"))

WORLD_GLOBAL_ACTION = re.compile(r"[A-Za-z0-9_]{1,40}\Z")


class WorldBusy(ValueError):
    """A bounded admission failure, surfaced as HTTP 429."""


class WorldStore:
    def __init__(self, conn):
        # Import lazily to keep this layer independent of engines and UI.
        from .world_farm import FarmWorld
        from .world_beast import BeastWorld
        from .world_chess import ChessWorld
        from .world_planet import PlanetWorld
        from .world_island import IslandWorld
        from .world_friendfarm import FriendFarm
        from .world_parking import ParkingWorld
        from .world_charging import ChargingWorld
        self.conn = conn
        conn.executescript("""CREATE TABLE IF NOT EXISTS world_group_settings(
            chat_id INTEGER NOT NULL, feature TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)),
            PRIMARY KEY(chat_id,feature));""")
        self.worlds = {"farm":FarmWorld(conn), "beast":BeastWorld(conn),
                       "chess":ChessWorld(conn), "planet":PlanetWorld(conn), "island":IslandWorld(conn), "friendfarm":FriendFarm(conn), "parking":ParkingWorld(conn), "charging":ChargingWorld(conn)}

    def settings(self, cid):
        # Absence follows the default-open policy; an explicit disabled entry
        # still overrides it (including a lobby-wide pause).
        off = {r[0] for r in self.conn.execute("SELECT feature FROM world_group_settings WHERE chat_id=? AND enabled=0", (cid,))}
        return "lobby" not in off, set(WORLD_KINDS)-off

    def configure(self, cid, feature, enabled):
        if type(cid) is not int or not -2**63 < cid < 0 or feature not in {"lobby",*WORLD_KINDS} or type(enabled) is not bool:
            raise ValueError("无效世界游戏设置")
        with self.conn:
            self.conn.execute("INSERT INTO world_group_settings(chat_id,feature,enabled) VALUES(?,?,?) "
                              "ON CONFLICT(chat_id,feature) DO UPDATE SET enabled=excluded.enabled",(cid,feature,int(enabled)))

    def view(self, kind, uid, now):
        with self.conn:
            return self.worlds[kind].view(uid, now)

    def action(self, kind, uid, payload, now, cid=None):
        if not isinstance(payload, dict) or not 1<=len(payload)<=16:
            raise ValueError("无效世界游戏操作")
        with self.conn:
            notice=self.worlds[kind].action(uid,payload,now,cid=cid) if kind=="friendfarm" else self.worlds[kind].action(uid,payload,now)
            state=self.worlds[kind].view(uid,now)
            return state,str(notice or "操作成功")[:180]

    @staticmethod
    def _admin_actions(result):
        if not isinstance(result,dict):raise ValueError("管理面板数据不正确")
        return [(key,str(label)[:60]) for key,label in result.get("actions",[]) if isinstance(key,str) and WORLD_GLOBAL_ACTION.fullmatch(key)][:25]

    def admin_view(self, kind, now):
        with self.conn:
            result=self.worlds[kind].admin_view(now)
            return str(result.get("text", ""))[:2800],self._admin_actions(result)

    @staticmethod
    def admin_snapshot(kind,key,result):
        # Lifecycle actions bind to the event/season/round and its configuration,
        # not its live HP/vote totals. Explicit setting presets are idempotent.
        lifecycle={"cancel","start_training","start_festival","start","round","season"}
        fence=result.get("fence",result.get("text","")) if key in lifecycle else "setting"
        return hashlib.sha256(json.dumps([kind,key,fence],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()

    def admin_offer(self,kind,key,now):
        with self.conn:
            result=self.worlds[kind].admin_view(now)
            labels=dict(self._admin_actions(result))
            if key not in labels:raise ValueError("操作已失效，请刷新")
            return labels[key],self.admin_snapshot(kind,key,result)

    def admin(self, kind, key, now, expected_snapshot=None):
        with self.conn:
            result=self.worlds[kind].admin_view(now)
            if expected_snapshot is not None and expected_snapshot!=self.admin_snapshot(kind,key,result):
                raise ValueError("全服活动或配置已变化，请重新确认")
            if key not in dict(self._admin_actions(result)):
                raise ValueError("此全服操作已失效，请刷新管理面板")
            return str(self.worlds[kind].admin(key,now) or "已保存")[:180]

    def tick(self, now):
        for kind, world in self.worlds.items():
            try:
                with self.conn:
                    world.tick(now)
            except Exception:
                logger.error("World timer transition failed (%s)",kind)


class WorldService:
    def __init__(self, games):
        self.games=games
        self.engine=games.engine
        self.store=WorldStore(self.engine.storage.conn)
        self.requests=deque()
        self.actions=deque()
        self.confirms={}

    def assets_ready(self):
        ui=Path(__file__).with_name("game_web")
        names={"worlds.html","worlds.js","worlds.css",*(f"world_{kind}.{ext}" for kind in WORLD_KINDS for ext in ("js","css"))}
        return all((ui/name).is_file() for name in names)

    def pilot(self,cid):
        from .ops_v22 import pilot_enabled
        return self.games.allowed_group(cid) and pilot_enabled(self.engine,cid,"worlds")

    def active(self,cid):
        on,modes=self.store.settings(cid)
        return self.games.ready and self.assets_ready() and self.pilot(cid) and on and bool(modes)

    def mode_active(self,cid,kind):
        return kind in WORLD_KINDS and self.active(cid) and kind in self.store.settings(cid)[1]

    def permit(self,is_action):
        # Bound overall load without claiming untested ten-thousand concurrent
        # HTTP requests. Client polling jitter avoids synchronized bursts.
        now=time.monotonic()
        while self.requests and self.requests[0]<now-1:self.requests.popleft()
        while self.actions and self.actions[0]<now-1:self.actions.popleft()
        if len(self.requests)>=180 or (is_action and len(self.actions)>=80):
            return False
        self.requests.append(now)
        if is_action:self.actions.append(now)
        return True

    async def dispatch(self,op,cid,uid,data):
        if op not in {"world_lobby","world_view","world_action"}:
            raise ValueError("未知世界游戏操作")
        if not self.active(cid):
            raise ValueError("本群大型联机世界未开放或已暂停")
        if not self.permit(op=="world_action"):
            raise WorldBusy("全服游戏繁忙，请稍后刷新")
        if not await self.games.current_member(cid,uid,fresh=op=="world_action"):
            raise ValueError("无法确认你是当前群成员")
        if group_held(self.engine,cid) or not self.active(cid):
            raise ValueError("本群大型联机世界已暂停")
        response={"ok":True,"chat_id":str(cid)}
        if op=="world_lobby":
            modes=self.store.settings(cid)[1]
            response["kinds"]=[{"id":k,"label":label,"description":description} for k,(label,description) in WORLD_KINDS.items() if k in modes]
        else:
            kind=data.get("kind")
            if not isinstance(kind,str) or not self.mode_active(cid,kind):
                raise ValueError("本群未开放此世界")
            response["kind"]=kind
            response["invite_url"]=self.invite_url(cid,kind)
            now=time.time()
            if op=="world_action":
                response["state"],response["notice"]=self.store.action(kind,uid,data.get("action"),now,cid=cid)
            else:
                response["state"]=self.store.view(kind,uid,now)
            # Only the viewer's own invite codes, never another player's.
            state=response["state"]
            own=(state.get("own") or {}) if kind in {"friendfarm","parking","charging"} else {}
            code=own.get("invite") if kind=="friendfarm" else own.get("code")
            response["friend_invite_url"]=self.invite_url(cid,kind,invite_type="f",code=code) if valid_invite(kind,"f",code) else ""
            guild_code=(state.get("guild") or {}).get("code") if kind=="friendfarm" else None
            response["guild_invite_url"]=self.invite_url(cid,kind,invite_type="g",code=guild_code) if valid_invite(kind,"g",guild_code) else ""
        return response

    def tick(self,now):
        ops=getattr(self.engine,"ops_v22",None)
        if ops is not None and ops.store.mode("worlds") in {"public","pilot"}:
            self.store.tick(now)

    async def farm_reminders(self, now):
        import asyncio
        farm=self.store.worlds["friendfarm"]
        for row in farm.reminder_candidates(now):
            uid,cid=row["uid"],row["origin"]
            if not self.mode_active(cid,"friendfarm"):
                farm.defer_reminder(uid,now)
                continue
            try:
                if not await self.games.current_member(cid,uid,fresh=True):
                    farm.defer_reminder(uid,now)
                    continue
                current=farm.conn.execute("SELECT origin,enabled,last FROM ff_reminder WHERE uid=?",(uid,)).fetchone()
                if not current or not current["enabled"] or current["origin"]!=cid or current["last"]>now-3600 or not self.mode_active(cid,"friendfarm"):
                    continue
                with farm.conn:
                    n=farm.claim_reminder(uid,now)
                if n:
                    async with asyncio.timeout(4):
                        await self.games.bot.send_message(uid,f"🌱 好友农场：{n} 格作物已成熟！回原群 /worlds friendfarm 收获。")
            except Exception:
                logger.warning("Friend farm reminder unavailable")

    def invite_url(self,cid,kind=None,*,private=False,invite_type=None,code=None):
        payload=f"worlds_{-cid}"+(f"_{kind}" if kind in WORLD_KINDS else "")
        if invite_type is not None:
            if not valid_invite(kind,invite_type,code):return ""
            payload+=f"_{invite_type}_{code}"
        return self.games.invites.link(cid,payload,private=private)

    def url(self,cid,kind=None,invite_type=None,code=None):
        return self.games.web_url+f"worlds/?chat={cid}&ui=7"+(f"&kind={kind}" if kind in WORLD_KINDS else "")+(f"&invite={invite_type}_{code}" if valid_invite(kind,invite_type,code) else "")
