"""Group-scoped Telegram Mini App for free multiplayer games.

HTTP only serves the game, never a general administration or bot-token endpoint.
The aiohttp server shares the polling application's event loop and SQLite store.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlencode

from aiohttp import web

from .games_store import KINDS, WAIT_TTL, PLAY_TTL, safe_name
from .group_migration import group_held
from .worlds_store import WORLD_KINDS, WorldBusy, WorldService

logger = logging.getLogger(__name__)
AUTH_TTL = 8 * 3600
UI = Path(__file__).with_name("game_web")
ROOM_RE = re.compile(r"[0-9a-f]{24}")
CID_RE = re.compile(r"-[1-9][0-9]{0,18}")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    ),
}


def verify_init_data(raw, token, now=None):
    """Telegram's HMAC algorithm, with strict duplicate and time checks."""
    if not isinstance(raw, str) or not raw or len(raw.encode()) > 8192:
        raise ValueError("请从 Telegram 机器人打开棋牌大厅")
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            raise ValueError
        digest = fields.pop("hash")
        if not re.fullmatch(r"[0-9a-f]{64}",digest):
            raise ValueError
        check = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
        secret = hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret,check.encode(),hashlib.sha256).hexdigest(),digest):
            raise ValueError
        when = int(fields["auth_date"])
        ts = time.time() if now is None else now
        if when > ts+30 or ts-when > AUTH_TTL:
            raise ValueError("登录已过期，请重新从机器人打开")
        user = json.loads(fields["user"])
        if (not isinstance(user,dict) or type(user.get("id")) is not int
                or not 0<user["id"]<2**63 or user.get("is_bot") is True):
            raise ValueError
        return user["id"],safe_name(user.get("first_name","")+" "+user.get("last_name",""))
    except (KeyError,TypeError,ValueError,AttributeError,UnicodeError) as exc:
        if str(exc) == "登录已过期，请重新从机器人打开":
            raise
        raise ValueError("Telegram 登录校验失败，请重新打开") from None


def validate_url(raw):
    """Dedicated HTTPS origin/path, no credentials, queries or dynamic destinations."""
    if not raw:
        return ""
    parsed = urlsplit(raw)
    path = parsed.path.rstrip("/") + "/"
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*",path)):
        raise ValueError("GAMES_WEB_URL 必须为 HTTPS 的固定目录地址")
    # Accessing port also rejects malformed ports.
    _ = parsed.port
    return parsed._replace(path=path).geturl()


def member_ok(member, uid):
    user=getattr(member,"user",None)
    status=getattr(member,"status",None)
    return bool(user and user.id==uid and not user.is_bot
                and (status in {"creator","administrator","member"}
                     or (status=="restricted" and getattr(member,"is_member",False))))


class GameService:
    def __init__(self,engine,token):
        self.engine=engine
        self.store=engine.storage.games
        self.token=token
        self.bot=None
        self.runner=None
        self.worker=None
        self.web_url=""
        self.error=""
        self.rate=OrderedDict()
        self.members=OrderedDict()
        self.member_epoch=OrderedDict()
        self.move_rates=OrderedDict()
        self.global_moves=deque()
        self.entries=OrderedDict()
        self.member_slots=asyncio.Semaphore(12)
        self.worlds=WorldService(self)
        from .game_invites import GameInvites
        self.invites=GameInvites(self)
        self.invite_worker=None
        self.farm_worker=None

    @property
    def ready(self):
        return self.runner is not None and bool(self.web_url)

    def allowed_group(self,cid):
        return (self.engine.is_group_allowed(cid) and self.engine.storage.has_group(cid)
                and not group_held(self.engine,cid))

    def pilot(self,cid):
        from .ops_v22 import pilot_enabled
        return self.allowed_group(cid) and pilot_enabled(self.engine,cid,"games")

    def active(self,cid):
        return self.ready and self.pilot(cid) and self.store.settings(cid)[0]

    def mode_active(self,cid,kind):
        return self.active(cid) and kind in self.store.settings(cid)[1]

    async def current_member(self,cid,uid,*,fresh=True):
        if not self.allowed_group(cid):
            return False
        now=time.monotonic()
        key=(cid,uid)
        hit=self.members.get(key)
        if not fresh and hit and now-hit[0]<15:
            return hit[1]
        epoch=self.member_epoch.get(key,0)
        try:
            async with asyncio.timeout(5), self.member_slots:
                member=await self.bot.get_chat_member(cid,uid)
            ok=member_ok(member,uid)
        except Exception:
            # Network/permissions unknown is not a proven membership.
            ok=False
        if epoch!=self.member_epoch.get(key,0):
            # A membership event arrived during the lookup. Retry from fresh state.
            return False
        self.members[key]=(time.monotonic(),ok)
        self.members.move_to_end(key)
        while len(self.members)>2048:
            self.members.popitem(last=False)
        return ok and self.allowed_group(cid)

    def invalidate_member(self,cid,uid):
        key=(cid,uid)
        self.member_epoch[key]=self.member_epoch.get(key,0)+1
        self.member_epoch.move_to_end(key)
        while len(self.member_epoch)>4096:self.member_epoch.popitem(last=False)
        self.members.pop(key,None)

    def permit_rate(self,uid):
        now=time.monotonic()
        q=self.rate.setdefault(uid,deque())
        self.rate.move_to_end(uid)
        while len(self.rate)>4096:
            self.rate.popitem(last=False)
        while q and q[0]<now-30:
            q.popleft()
        if len(q)>=75:
            return False
        q.append(now)
        return True

    def permit_entry(self,cid,uid):
        now=time.monotonic()
        key=(cid,uid)
        if now-self.entries.get(key,-100)<10:return False
        groupkey=(cid,0)
        if now-self.entries.get(groupkey,-100)<2:return False
        self.entries[key]=now;self.entries[groupkey]=now
        self.entries.move_to_end(key);self.entries.move_to_end(groupkey)
        while len(self.entries)>4096:self.entries.popitem(last=False)
        return True

    def permit_move(self,uid):
        now=time.monotonic()
        q=self.move_rates.setdefault(uid,deque())
        self.move_rates.move_to_end(uid)
        while len(self.move_rates)>4096:self.move_rates.popitem(last=False)
        while q and q[0]<now-10:q.popleft()
        while self.global_moves and self.global_moves[0]<now-1:self.global_moves.popleft()
        if len(q)>=12 or len(self.global_moves)>=30:return False
        q.append(now);self.global_moves.append(now)
        return True

    def url(self,cid,rid=None,*,kind=None):
        return self.web_url+"?"+urlencode({"chat":str(cid),"ui":"8",**({"room":rid} if rid else {}),**({"kind":kind} if kind in KINDS and not rid else {})})

    def invite_url(self,cid,rid=None,*,private=False):
        return self.invites.link(cid,"games_"+str(-cid)+(("_"+rid) if rid else ""),private=private)

    def response(self,cid,uid,room=None,*,lobby=True,rank=False):
        _,modes,_=self.store.settings(cid)
        return {
            "ok":True,"chat_id":str(cid),
            "lobby":self.store.list_rooms(cid,modes) if lobby else [],
            "room":self.store.public_room(room,uid) if room is not None else None,
            "kinds":[{"id":kind,"label":KINDS[kind][0],"capacity":KINDS[kind][1]}
                     for kind in KINDS if kind in modes],
            "rank_visible":self.store.visible(cid,uid),
            "room_invites":self.invites.settings(cid)[0],
            "leaderboard":self.store.leaderboard(cid) if rank else [],
            "invite_url":self.invite_url(cid,room["id"]) if room is not None else self.invite_url(cid),
        }

    @staticmethod
    def _id(data):
        rid=data.get("room_id")
        if not isinstance(rid,str) or not ROOM_RE.fullmatch(rid):
            raise ValueError("无效房间号")
        return rid

    @staticmethod
    def _rev(data):
        rev=data.get("revision")
        if type(rev) is not int or not 1<=rev<2**53:
            raise ValueError("无效回合编号，请刷新")
        return rev

    async def dispatch(self,data,uid,name):
        if not isinstance(data,dict) or not isinstance(data.get("op"),str):
            raise ValueError("无效请求")
        op=data["op"]
        try:
            raw_cid=data.get("chat_id")
            if not isinstance(raw_cid,str) or not CID_RE.fullmatch(raw_cid):
                raise ValueError
            cid=int(raw_cid)
            if not -2**63<cid<0:
                raise ValueError
        except ValueError:
            raise ValueError("请从原群 /games 打开") from None
        if op.startswith("world_"):
            return await self.worlds.dispatch(op,cid,uid,data)
        if not self.active(cid):
            raise ValueError("棋牌大厅暂未开放或已暂停")
        if not await self.current_member(cid,uid,fresh=op not in {"room","lobby","history"}):
            raise ValueError("无法确认你是当前群成员")
        if not self.active(cid):
            raise ValueError("本群棋牌已暂停")
        now=time.time()
        r=None
        if op in {"lobby","history","visibility"}:
            if op=="visibility":
                self.store.set_visible(cid,uid,data.get("visible"))
            r=self.store.active(cid,uid)
            res=self.response(cid,uid,r if r is not None and self.mode_active(cid,r["kind"]) else None, rank=op in {"history","visibility"})
            if op=="history":
                res["history"]=self.store.history(cid,uid)
            return res
        if op in {"create","match"}:
            kind=data.get("kind")
            if not isinstance(kind,str) or not self.mode_active(cid,kind):
                raise ValueError("本群未开放此游戏")
            r=self.store.active(cid,uid)
            if r is not None:
                if not self.mode_active(cid,r["kind"]):
                    raise ValueError("你还有暂停的房间，联系管理员或等待过期")
                return self.response(cid,uid,r)
            if op=="match":
                for item in self.store.list_rooms(cid,{kind}):
                    if item["count"]<item["capacity"]:
                        r=self.store.join(cid,item["id"],uid,name,now)
                        break
            if r is None:
                r=self.store.create(cid,uid,name,kind,now)
                try:self.invites.queue_room(r,uid,now)
                except Exception:logger.warning("Game invitation enqueue failed")
        else:
            rid=self._id(data)
            r=self.store.room(cid,rid)
            if r is None or not self.mode_active(cid,r["kind"]):
                raise ValueError("房间不存在或游戏已暂停")
            if op=="join":
                r=self.store.join(cid,rid,uid,name,now)
            elif op=="room":
                pass  # public_room below checks seat membership.
            elif op=="leave":
                self.store.leave(cid,rid,uid,now)
                r=None
            elif op=="start":
                rev=self._rev(data)
                if r["host"]!=uid or r["revision"]!=rev or r["phase"]!="waiting":
                    raise ValueError("仅房主可开始，房间有变更请刷新")
                seats=self.store.seats(rid)
                if len(seats)!=KINDS[r["kind"]][1]:
                    raise ValueError("人数未满")
                checks=await asyncio.gather(*(self.current_member(cid,s["user_id"]) for s in seats))
                if not all(checks) or not self.mode_active(cid,r["kind"]):
                    raise ValueError("有玩家已离群或权限查询失败，请检查后重试")
                r=self.store.start(cid,rid,uid,rev,time.time())
            elif op=="move":
                if not self.permit_move(uid):
                    raise ValueError("出牌频率过高，请稍后")
                r=self.store.move(cid,rid,uid,self._rev(data),data.get("action"),now)
            else:
                raise ValueError("不支持的操作")
        return self.response(cid,uid,r,lobby=op=="leave")

    def origin(self):
        u=urlsplit(self.web_url)
        return f"{u.scheme}://{u.netloc}"

    async def handle_api(self,request):
        try:
            if request.headers.get("Origin") not in (None,self.origin()):
                return web.json_response({"ok":False,"error":"不允许此来源"},status=403,headers=SECURITY_HEADERS)
            uid,name=verify_init_data(request.headers.get("X-Telegram-Init-Data",""),self.token)
        except ValueError as exc:
            return web.json_response({"ok":False,"error":str(exc)},status=401,headers=SECURITY_HEADERS)
        if not self.permit_rate(uid):
            return web.json_response({"ok":False,"error":"操作频率过高，请稍后"},status=429,headers=SECURITY_HEADERS)
        try:
            # aiohttp's Application caps total body size before JSON decoding.
            data=await request.json()
            result=await self.dispatch(data,uid,name)
            return web.json_response(result,headers=SECURITY_HEADERS,dumps=lambda v:json.dumps(v,ensure_ascii=False,allow_nan=False))
        except web.HTTPException:
            raise
        except WorldBusy as exc:
            return web.json_response({"ok":False,"error":str(exc)},status=429,headers={**SECURITY_HEADERS,"Retry-After":"10"})
        except (ValueError,TypeError,KeyError,json.JSONDecodeError) as exc:
            msg=str(exc) if isinstance(exc,ValueError) and not isinstance(exc,json.JSONDecodeError) else "操作无效"
            # Engine validation messages are fixed or client values; truncate output.
            return web.json_response({"ok":False,"error":msg[:160] or "操作无效"},status=400,headers=SECURITY_HEADERS)
        except Exception:
            # No secrets, signed initData, state, or player names in logs.
            logger.error("Games request failed")
            return web.json_response({"ok":False,"error":"服务异常，请刷新后重试"},status=503,headers=SECURITY_HEADERS)

    def application(self):
        app=web.Application(client_max_size=16*1024)
        prefix=urlsplit(self.web_url).path or "/"
        async def static(request):
            key=request.match_info.get("asset","index.html")
            if key not in {"index.html","app.js","style.css","invite.js"}:
                raise web.HTTPNotFound()
            return web.FileResponse(UI/key,headers=SECURITY_HEADERS)
        app.router.add_get(prefix,static)
        app.router.add_get(prefix+"{asset:index.html|app.js|style.css|invite.js}",static)
        world_assets={"worlds.js","worlds.css",*(f"world_{kind}.{ext}" for kind in WORLD_KINDS for ext in ("js","css"))}
        async def worlds_static(request):
            key=request.match_info.get("asset","worlds.html")
            if key!="worlds.html" and key not in world_assets:
                raise web.HTTPNotFound()
            if not (UI/key).is_file():
                raise web.HTTPNotFound()
            return web.FileResponse(UI/key,headers=SECURITY_HEADERS)
        app.router.add_get(prefix+"worlds/",worlds_static)
        app.router.add_get(prefix+"worlds/{asset:[a-z_.]+}",worlds_static)
        app.router.add_post(prefix+"api",self.handle_api)
        return app

    async def start(self,bot):
        self.bot=bot
        try:
            self.web_url=validate_url(getattr(self.engine.cfg,"games_web_url",""))
            if not self.web_url:
                return
            host=getattr(self.engine.cfg,"games_web_host","0.0.0.0")
            port=int(getattr(self.engine.cfg,"games_web_port","8787"))
            if not 1<=port<=65535:
                raise ValueError("无效棋牌端口")
            if not all((UI/p).is_file() for p in ("index.html","app.js","style.css","invite.js")):
                raise ValueError("棋牌静态文件缺失")
            runner=web.AppRunner(self.application(),access_log=None,shutdown_timeout=2)
            await runner.setup()
            try:
                await web.TCPSite(runner,host,port).start()
            except Exception:
                await runner.cleanup()
                raise
            self.runner=runner
            self.worker=asyncio.create_task(self.run_worker())
            await self.invites.detect_main_app()
            self.invite_worker=asyncio.create_task(self.invites.run())
            self.farm_worker=asyncio.create_task(self.run_farm_worker())
            logger.info("棋牌 Mini App 本地服务已启动；需独立配置 HTTPS 反代与群组开关")
            from .ops_alerts import recover
            recover(self.engine,0,"game_server")
        except Exception:
            self.error="棋牌服务未启动，请检查 HTTPS 地址、静态文件或端口。"
            logger.warning("%s",self.error)
            from .ops_alerts import report
            try:await report(self.engine,bot,0,"game_server")
            except Exception:pass

    async def stop(self):
        if self.farm_worker:
            self.farm_worker.cancel()
            await asyncio.gather(self.farm_worker,return_exceptions=True)
            self.farm_worker=None
        if self.invite_worker:
            self.invite_worker.cancel()
            await asyncio.gather(self.invite_worker,return_exceptions=True)
            self.invite_worker=None
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker,return_exceptions=True)
            self.worker=None
        if self.runner:
            await self.runner.cleanup()
            self.runner=None

    def tick(self,now):
        for r in self.store.due(now):
            if group_held(self.engine,r["chat_id"]):
                binding=self.engine.group_migrations.binding(r["chat_id"])
                if binding and binding["state"]=="waiting":continue
                # Old source room IDs are never retargeted to a migrated group.
                if r["phase"]=="waiting" and r["deadline"]<=now:
                    self.store.cancel(r,now,"旧群房间已过期")
                elif r["phase"]=="playing" and r["started"]+PLAY_TTL<=now:
                    self.store.cancel(r,now,"旧群对局已到期")
                continue
            if r["phase"]=="waiting" or r["started"]+PLAY_TTL<=now:
                self.store.cancel(r,now,"房间已过期，未计战绩")
            elif self.mode_active(r["chat_id"],r["kind"]):
                try:
                    self.store.timeout(r,now)
                except Exception:
                    self.store.cancel(r,now,"托管规则异常，对局中止，未计战绩")
                    logger.error("Games timeout transition failed")

    async def run_farm_worker(self):
        while True:
            try:
                await self.worlds.farm_reminders(time.time())
            except Exception:
                logger.warning("Farm reminder iteration failed")
            await asyncio.sleep(60)

    async def run_worker(self):
        last=0
        last_world=0
        while True:
            try:
                now=time.time()
                self.tick(now)
                if now-last_world>=5:
                    self.worlds.tick(now)
                    last_world=now
                if now-last>=60:
                    self.store.cleanup(now)
                    last=now
            except Exception:
                logger.error("Games worker iteration failed")
            await asyncio.sleep(2)
