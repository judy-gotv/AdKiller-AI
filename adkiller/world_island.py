"""Free shared floating-island world; server-owned drift, voyages and barter.

All methods are synchronous and use the caller's SQLite transaction. The game
never grants money, marketplace credits or real-world items. Player identifiers
are stored privately for fencing, cooldowns and persistence, never in public views.
"""
from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone, timedelta

ISLANDS = {
    "harbor": ("风港", "grain", 30, 45),
    "grove": ("翡翠林岛", "wood", 24, 17),
    "crystal": ("星晶岛", "crystal", 76, 20),
    "orchard": ("晴穗岛", "grain", 68, 70),
    "ruins": ("云墟", "crystal", 41, 76),
    "spire": ("晨塔", "wood", 79, 46),
}
RESOURCES = {"wood": "云木", "crystal": "星晶", "grain": "风粮"}
FACTIONS = {"sun": "晨辉盟", "moon": "夜穹盟"}
WEATHER = {"clear": "晴空", "wind": "疾风", "storm": "风暴"}
PACE = {"fast": 20, "normal": 40, "slow": 80}
RADIUS = {"near": 40, "normal": 54, "wide": 66}
DAY_OFFSET = 8 * 3600
PLAYER_CAP = 80
MARKET_START = 24
MARKET_CAP = 90
GATHER_LIMIT = 10
TRADE_LIMIT = 16
CONTEST_LIMIT = 5
CLAIM_THRESHOLD = 12
CLAIM_MARGIN = 3
GATHER_COOLDOWN = 15
TRADE_COOLDOWN = 4
CONTEST_COOLDOWN = 30
HONOR_CAP = 2**31 - 1


def world_day(now):
    return int((now + DAY_OFFSET) // 86400)


def _seed(*parts):
    return int.from_bytes(hashlib.sha256(":".join(map(str, parts)).encode()).digest()[:8], "big")


def _date(day):
    return datetime.fromtimestamp(day * 86400 - DAY_OFFSET, timezone(timedelta(hours=8))).date().isoformat()


def landscape(day, radius=RADIUS["normal"], pace=PACE["normal"]):
    """Daily coordinates, weather, and deterministic connected route graph.

    An MST of local corridors remains usable in all weather. Other routes are
    distance-limited and close if either island has storms. Wind/storm increase
    travel time. In-flight voyage deadlines never follow later drift.
    """
    zones = {}
    for key, (label, resource, x, y) in ISLANDS.items():
        phase = (_seed(key, "phase") % 6283) / 1000
        px = round(x + 16 * math.sin(day * .71 + phase), 1)
        py = round(y + 12 * math.cos(day * .53 + phase), 1)
        weather = ("clear", "clear", "clear", "wind", "storm")[_seed(day, key, "weather") % 5]
        zones[key] = {"id": key, "label": label, "resource": resource,
                      "resource_label": RESOURCES[resource], "x": min(90, max(10, px)),
                      "y": min(88, max(12, py)), "weather": weather,
                      "weather_label": WEATHER[weather],
                      "contest_open": key != "harbor" and weather != "storm"}
    edges = []
    keys = tuple(ISLANDS)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            distance = math.hypot(zones[a]["x"] - zones[b]["x"], zones[a]["y"] - zones[b]["y"])
            edges.append((distance, a, b))
    # Guaranteed safety corridors ensure that free players are never marooned.
    parent = {key: key for key in keys}
    def find(key):
        while parent[key] != key:
            key = parent[key]
        return key
    corridors = set()
    for _, a, b in sorted(edges):
        pa, pb = find(a), find(b)
        if pa != pb:
            parent[pa] = pb
            corridors.add((a, b))
    routes = []
    for distance, a, b in edges:
        corridor = (a, b) in corridors
        states = (zones[a]["weather"], zones[b]["weather"])
        open_route = corridor or (distance <= radius and "storm" not in states)
        # 20–80 second presets, increased by distance and weather.
        weather_factor = 1.65 if "storm" in states else 1.25 if "wind" in states else 1
        seconds = max(8, min(240, round(pace * (.55 + distance / 60) * weather_factor)))
        routes.append({"a": a, "b": b, "open": open_route, "corridor": corridor,
                       "seconds": seconds, "distance": round(distance, 1),
                       "reason": "保底航道" if corridor else "风暴停航" if "storm" in states
                       else "距离过远" if distance > radius else "开放"})
    return zones, routes


class IslandWorld:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS wi_config(
          key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS wi_player(
          uid INTEGER PRIMARY KEY, revision INTEGER NOT NULL,
          faction TEXT NOT NULL, zone TEXT NOT NULL,
          dest TEXT NOT NULL DEFAULT '', departed REAL NOT NULL DEFAULT 0,
          arrival REAL NOT NULL DEFAULT 0,
          wood INTEGER NOT NULL, crystal INTEGER NOT NULL, grain INTEGER NOT NULL,
          honor INTEGER NOT NULL DEFAULT 0, day INTEGER NOT NULL,
          gathers INTEGER NOT NULL DEFAULT 0, trades INTEGER NOT NULL DEFAULT 0,
          contests INTEGER NOT NULL DEFAULT 0,
          last_gather REAL NOT NULL DEFAULT 0, last_trade REAL NOT NULL DEFAULT 0,
          last_contest REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS wi_arrival_idx ON wi_player(dest,arrival);
        CREATE TABLE IF NOT EXISTS wi_market(
          day INTEGER NOT NULL, zone TEXT NOT NULL, resource TEXT NOT NULL,
          stock INTEGER NOT NULL CHECK(stock>=0 AND stock<=90),
          PRIMARY KEY(day,zone,resource));
        CREATE TABLE IF NOT EXISTS wi_claim(
          day INTEGER NOT NULL, zone TEXT NOT NULL,
          sun INTEGER NOT NULL DEFAULT 0, moon INTEGER NOT NULL DEFAULT 0,
          owner TEXT NOT NULL DEFAULT '', changes INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(day,zone));
        """)

    def _config(self):
        rows = dict(self.conn.execute("SELECT key,value FROM wi_config").fetchall())
        pace = rows.get("pace", "normal")
        radius = rows.get("radius", "normal")
        return pace if pace in PACE else "normal", radius if radius in RADIUS else "normal"

    def _landscape(self, day):
        pace, radius = self._config()
        return landscape(day, RADIUS[radius], PACE[pace])

    def _player(self, uid):
        return self.conn.execute("SELECT * FROM wi_player WHERE uid=?", (uid,)).fetchone()

    def _settle(self, uid, now):
        day = world_day(now)
        self.conn.execute("""UPDATE wi_player SET zone=dest,dest='',departed=0,arrival=0,
          revision=revision+1 WHERE uid=? AND dest<>'' AND arrival<=?""", (uid, now))
        self.conn.execute("""UPDATE wi_player SET day=?,gathers=0,trades=0,contests=0,
          revision=revision+1 WHERE uid=? AND day<?""", (day, uid, day))
        return self._player(uid)

    def tick(self, now):
        day = world_day(now)
        # A bounded batch is convenient for offline voyages; view/action also
        # settle the requesting player's arrival immediately.
        self.conn.execute("""UPDATE wi_player SET zone=dest,dest='',departed=0,arrival=0,
          revision=revision+1 WHERE uid IN
          (SELECT uid FROM wi_player WHERE dest<>'' AND arrival<=? ORDER BY arrival LIMIT 256)""", (now,))
        for table in ("wi_market", "wi_claim"):
            self.conn.execute(f"""DELETE FROM {table} WHERE rowid IN
               (SELECT rowid FROM {table} WHERE day<? ORDER BY day LIMIT 256)""", (day-14,))

    def _stocks(self, day, zone):
        stocks = {resource: MARKET_START for resource in RESOURCES}
        for row in self.conn.execute("SELECT resource,stock FROM wi_market WHERE day=? AND zone=?", (day, zone)):
            if row["resource"] in stocks:
                stocks[row["resource"]] = row["stock"]
        return stocks

    def _offer(self, day, zone, give, get):
        # NPC warehouse prices use local specialization + deterministic daily
        # supply fluctuations. Every accepted trade debits one side and credits
        # the other; goods are noncash and cannot be sent to another user.
        local = ISLANDS[zone][1]
        return 2, 3 if get == local and _seed(day, zone, give, get) % 2 else 2 if get == local else 1

    def _market(self, day, zone, player):
        stocks = self._stocks(day, zone)
        offers = []
        for give in RESOURCES:
            for get in RESOURCES:
                if give == get:
                    continue
                cost, reward = self._offer(day, zone, give, get)
                available = (player[give] >= cost and player[get]+reward <= PLAYER_CAP and
                             stocks[get] >= reward and stocks[give]+cost <= MARKET_CAP)
                offers.append({"give":give,"get":get,"cost":cost,"reward":reward,
                               "available":available})
        return {"stocks": stocks, "offers": offers}

    def _claims(self, day):
        claims = {key: {"sun":0,"moon":0,"owner":"","changes":0} for key in ISLANDS if key != "harbor"}
        for row in self.conn.execute("SELECT zone,sun,moon,owner,changes FROM wi_claim WHERE day=?", (day,)):
            if row["zone"] in claims:
                claims[row["zone"]] = {k:row[k] for k in ("sun","moon","owner","changes")}
        return claims

    def view(self, uid:int, now:float) -> dict:
        day = world_day(now)
        player = self._settle(uid, now)
        zones, routes = self._landscape(day)
        claims = self._claims(day)
        for zone, claim in claims.items():
            zones[zone]["claim"] = claim
        own = None
        market = None
        if player is not None:
            own = {"faction": player["faction"], "zone":player["zone"], "dest":player["dest"],
                   "departed":player["departed"], "arrival":player["arrival"],
                   "inventory":{r:player[r] for r in RESOURCES}, "honor":player["honor"],
                   "gathers_left":max(0,GATHER_LIMIT-player["gathers"]),
                   "trades_left":max(0,TRADE_LIMIT-player["trades"]),
                   "contests_left":max(0,CONTEST_LIMIT-player["contests"]),
                   "gather_ready":player["last_gather"]+GATHER_COOLDOWN,
                   "trade_ready":player["last_trade"]+TRADE_COOLDOWN,
                   "contest_ready":player["last_contest"]+CONTEST_COOLDOWN}
            if not player["dest"]:
                market = self._market(day, player["zone"], player)
        totals = {f:sum(c["owner"]==f for c in claims.values()) for f in FACTIONS}
        return {"title":"浮岛天空世界","revision":player["revision"] if player is not None else 0,
                "day":_date(day),"now":now,"next_day":(day+1)*86400-DAY_OFFSET,
                "zones":list(zones.values()),"routes":routes,
                "own":own,"market":market,"factions":FACTIONS,"resources":RESOURCES,
                "claims":totals,"claim_threshold":CLAIM_THRESHOLD,"contest_cost":{"crystal":2,"grain":1},
                "player_cap":PLAYER_CAP}

    @staticmethod
    def _limited(player, count, last, limit, cooldown, now):
        if player[count] >= limit:
            raise ValueError("今日行动次数已用完")
        if player[last] and now < player[last]+cooldown:
            raise ValueError("行动冷却中，请稍后再试")

    def action(self, uid:int, data:dict, now:float) -> str:
        if type(uid) is not int or not 0 < uid < 2**63 or not isinstance(data, dict):
            raise ValueError("无效玩家或请求")
        kind = data.get("type")
        rev = data.get("revision")
        if type(rev) is not int or rev < 0:
            raise ValueError("无效状态编号，请刷新")
        player = self._settle(uid, now)
        day = world_day(now)
        if player is None:
            if kind != "join" or rev != 0 or data.get("faction") not in tuple(FACTIONS):
                raise ValueError("请先加入一个天空阵营")
            self.conn.execute("""INSERT INTO wi_player(uid,revision,faction,zone,wood,crystal,grain,day)
              VALUES(?,1,?,'harbor',4,4,4,?)""", (uid,data["faction"],day))
            return f"已加入{FACTIONS[data['faction']]}，启航风港"
        if rev != player["revision"]:
            raise ValueError("天空状态已有变化，请刷新后再操作")
        if kind == "join":
            raise ValueError("已加入阵营，不能重复领取初始物资")
        if player["dest"]:
            raise ValueError("飞船航行途中，请等待抵达")
        zone = player["zone"]
        zones, routes = self._landscape(day)
        if kind == "travel":
            dest = data.get("to")
            if dest not in tuple(ISLANDS) or dest == zone:
                raise ValueError("无效目的地")
            route = next((r for r in routes if {r["a"],r["b"]} == {zone,dest}),None)
            if route is None or not route["open"]:
                raise ValueError("今日该航道未开放")
            self.conn.execute("""UPDATE wi_player SET dest=?,departed=?,arrival=?,revision=revision+1
               WHERE uid=?""", (dest,now,now+route["seconds"],uid))
            return f"已启航前往{ISLANDS[dest][0]}，预计{route['seconds']}秒抵达"
        if kind == "gather":
            self._limited(player,"gathers","last_gather",GATHER_LIMIT,GATHER_COOLDOWN,now)
            resource = ISLANDS[zone][1]
            weather = zones[zone]["weather"]
            amount = 2 if weather == "storm" else 4 if weather == "clear" else 3
            if player[resource]+amount > PLAYER_CAP:
                raise ValueError("货舱已满，请先交换物资")
            self.conn.execute(f"""UPDATE wi_player SET {resource}={resource}+?,gathers=gathers+1,
             last_gather=?,revision=revision+1 WHERE uid=?""",(amount,now,uid))
            return f"采集成功，获得{amount}份{RESOURCES[resource]}"
        if kind == "trade":
            give,get = data.get("give"),data.get("get")
            if give not in tuple(RESOURCES) or get not in tuple(RESOURCES) or give==get:
                raise ValueError("无效物资交换")
            self._limited(player,"trades","last_trade",TRADE_LIMIT,TRADE_COOLDOWN,now)
            cost,reward = self._offer(day,zone,give,get)
            stocks = self._stocks(day,zone)
            if player[give]<cost or player[get]+reward>PLAYER_CAP:
                raise ValueError("货舱物资不足或已满")
            if stocks[get]<reward or stocks[give]+cost>MARKET_CAP:
                raise ValueError("公共市场库存不足或已满")
            for r,stock in ((give,stocks[give]+cost),(get,stocks[get]-reward)):
                self.conn.execute("""INSERT INTO wi_market VALUES(?,?,?,?)
                   ON CONFLICT(day,zone,resource) DO UPDATE SET stock=excluded.stock""",(day,zone,r,stock))
            self.conn.execute(f"""UPDATE wi_player SET {give}={give}-?,{get}={get}+?,trades=trades+1,
              last_trade=?,revision=revision+1 WHERE uid=?""",(cost,reward,now,uid))
            return f"交付{cost}份{RESOURCES[give]}，换得{reward}份{RESOURCES[get]}"
        if kind == "contest":
            if zone == "harbor":
                raise ValueError("风港为和平港，不能争夺")
            if not zones[zone]["contest_open"]:
                raise ValueError("今日风暴，岛屿争夺暂停")
            self._limited(player,"contests","last_contest",CONTEST_LIMIT,CONTEST_COOLDOWN,now)
            if player["crystal"]<2 or player["grain"]<1:
                raise ValueError("争夺需要2星晶和1风粮")
            claim = self._claims(day)[zone]
            faction=player["faction"]
            other="moon" if faction=="sun" else "sun"
            points=4 if zones[zone]["weather"]=="clear" else 3
            # Bound occupier score to avoid unbounded integer growth; enough to
            # record meaningful thousands of contributions in a day.
            if claim[faction]>=100_000-points:
                raise ValueError("今日该阵营岛屿贡献已达上限")
            claim[faction]+=points
            previous=claim["owner"]
            if claim[faction]>=CLAIM_THRESHOLD and (
                not previous and claim[faction]>claim[other] or
                previous==other and claim[faction]>=claim[other]+CLAIM_MARGIN):
                claim["owner"]=faction
            captured = claim["owner"]==faction and previous!=faction
            if captured:
                claim["changes"]+=1
            honor = points + (6 if captured else 0)
            self.conn.execute("""INSERT INTO wi_claim(day,zone,sun,moon,owner,changes)
               VALUES(?,?,?,?,?,?) ON CONFLICT(day,zone) DO UPDATE SET
               sun=excluded.sun,moon=excluded.moon,owner=excluded.owner,changes=excluded.changes""",
               (day,zone,claim["sun"],claim["moon"],claim["owner"],claim["changes"]))
            self.conn.execute("""UPDATE wi_player SET crystal=crystal-2,grain=grain-1,
               honor=MIN(?,honor+?),contests=contests+1,last_contest=?,revision=revision+1
               WHERE uid=?""",(HONOR_CAP,honor,now,uid))
            return (f"{FACTIONS[faction]}已占领{ISLANDS[zone][0]}！" if captured else
                    f"已为{FACTIONS[faction]}贡献{points}进度") + f"；荣誉+{honor}"
        raise ValueError("未知天空世界操作")

    def admin_view(self, now) -> dict:
        pace,radius=self._config()
        day=world_day(now)
        _, routes=self._landscape(day)
        text=(f"浮岛天空世界 · {_date(day)}（UTC+8）\n"
              f"航线基准 {PACE[pace]} 秒；航距范围 {RADIUS[radius]}\n"
              f"今日开放航线 {sum(r['open'] for r in routes)}/{len(routes)}\n"
              "调整仅影响下一次启航，已启航的到达时间不变。风暴仍有保底航道，市场及占岛每日轮换。")
        actions=[[f"pace_{key}",f"航速 {seconds}秒"+(" ✓" if pace==key else "")] for key,seconds in PACE.items()]
        actions += [[f"range_{key}",f"航距 {value}"+(" ✓" if radius==key else "")] for key,value in RADIUS.items()]
        return {"text":text,"actions":actions}

    def admin(self,key:str,now:float)->str:
        if key.startswith("pace_") and key[5:] in PACE:
            config,value="pace",key[5:]
            text=f"未来航程基准已设为{PACE[value]}秒"
        elif key.startswith("range_") and key[6:] in RADIUS:
            config,value="radius",key[6:]
            text=f"航距范围已设为{RADIUS[value]}"
        else:
            raise ValueError("未知天空世界设置")
        self.conn.execute("""INSERT INTO wi_config VALUES(?,?) ON CONFLICT(key)
            DO UPDATE SET value=excluded.value""",(config,value))
        return text
