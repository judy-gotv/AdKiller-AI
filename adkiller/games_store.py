"""Bounded, group-scoped free games. No wallet, stake, prize or point transfers."""
from __future__ import annotations

import importlib
import json
import secrets
import time

KINDS = {
    "landlord": ("斗地主", 3, "game_cards"),
    "sichuan": ("四川麻将", 4, "game_mahjong"),
    "guangdong": ("广东麻将", 4, "game_mahjong"),
    "guandan": ("掼蛋", 4, "game_cards"),
    "paodekuai": ("跑得快", 3, "game_cards"),
    "tractor": ("升级（拖拉机）", 4, "game_tractor"),
}
TURN_SECONDS = (25, 40, 60, 90)
ROOM_LIMIT = 12
GLOBAL_LIMIT = 100
WAIT_TTL = 1800
PLAY_TTL = 14400
HISTORY_TTL = 604800
HISTORY_LIMIT = 100
GLOBAL_HISTORY_LIMIT = 2000


def engine_for(kind):
    if kind not in KINDS:
        raise ValueError("未知游戏")
    return importlib.import_module("." + KINDS[kind][2], "adkiller")


def safe_name(name):
    return "".join(c for c in str(name) if c.isprintable())[:48].strip() or "群成员"


def encode(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(data.encode()) > 250_000:
        raise ValueError("对局状态超出安全限制")
    return data


class GamesStore:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS game_settings(
            chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,
            modes TEXT NOT NULL DEFAULT '[]', seconds INTEGER NOT NULL DEFAULT 40,
            disabled_modes TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS game_gd_rules(
            chat_id INTEGER PRIMARY KEY, rules TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS game_rooms(
            id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, kind TEXT NOT NULL,
            phase TEXT NOT NULL, host INTEGER NOT NULL, revision INTEGER NOT NULL,
            created REAL NOT NULL, touched REAL NOT NULL, deadline REAL NOT NULL,
            state TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
            started REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS game_room_chat_idx ON game_rooms(chat_id,phase,touched);
        CREATE INDEX IF NOT EXISTS game_room_deadline_idx ON game_rooms(phase,deadline);
        CREATE TABLE IF NOT EXISTS game_seats(
            room_id TEXT NOT NULL, seat INTEGER NOT NULL, user_id INTEGER NOT NULL,
            name TEXT NOT NULL, PRIMARY KEY(room_id,seat), UNIQUE(room_id,user_id));
        CREATE INDEX IF NOT EXISTS game_seat_user_idx ON game_seats(user_id,room_id);
        CREATE TABLE IF NOT EXISTS game_rank_visibility(
            chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL, visible INTEGER NOT NULL,
            PRIMARY KEY(chat_id,user_id));
        """)
        # v0.3.5: legacy rows kept only an enabled list; omissions could be
        # unconfigured rather than explicitly disabled. New rows track opt-outs
        # so subsequent game additions automatically start enabled.
        with self.conn:
            if "disabled_modes" not in {r[1] for r in self.conn.execute("PRAGMA table_info(game_settings)")}:
                self.conn.execute("ALTER TABLE game_settings ADD COLUMN disabled_modes TEXT NOT NULL DEFAULT '[]'")

    def settings(self, cid):
        row = self.conn.execute("SELECT * FROM game_settings WHERE chat_id=?", (cid,)).fetchone()
        return (True, set(KINDS), 40) if row is None else (
            bool(row["enabled"]), set(KINDS)-set(json.loads(row["disabled_modes"])), row["seconds"])

    def configure(self, cid, *, enabled=None, kind=None, seconds=None, kind_enabled=None):
        if cid >= 0 or (kind is not None and kind not in KINDS) or (
                seconds is not None and seconds not in TURN_SECONDS) or (
                kind_enabled is not None and (kind is None or type(kind_enabled) is not bool)):
            raise ValueError("无效设置")
        on, modes, delay = self.settings(cid)
        if kind is not None:
            if kind_enabled is None:modes.symmetric_difference_update({kind})
            elif kind_enabled:modes.add(kind)
            else:modes.discard(kind)
        if enabled is not None:
            on = bool(enabled)
        if seconds is not None:
            delay = seconds
        with self.conn:
            self.conn.execute("""INSERT INTO game_settings(chat_id,enabled,modes,seconds,disabled_modes) VALUES(?,?,?,?,?)
                ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled,
                modes=excluded.modes, seconds=excluded.seconds, disabled_modes=excluded.disabled_modes""",
                (cid, on, encode(sorted(modes)), delay, encode(sorted(set(KINDS)-modes))))
        return on, modes, delay

    def gd_rules(self,cid):
        from .game_mahjong import validate_gd_rules
        row=self.conn.execute("SELECT rules FROM game_gd_rules WHERE chat_id=?",(cid,)).fetchone()
        return validate_gd_rules(json.loads(row[0]) if row else None)

    def set_gd_rules(self,cid,rules):
        from .game_mahjong import validate_gd_rules
        rules=validate_gd_rules(rules)
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO game_gd_rules VALUES(?,?)",(cid,encode(rules)))

    def visible(self, cid, uid):
        r = self.conn.execute("SELECT visible FROM game_rank_visibility WHERE chat_id=? AND user_id=?",
                              (cid, uid)).fetchone()
        return bool(r and r[0])

    def set_visible(self, cid, uid, visible):
        if type(visible) is not bool:
            raise ValueError("无效公开设置")
        with self.conn:
            if visible:
                if not self.visible(cid,uid) and (self.conn.execute("SELECT COUNT(*) FROM game_rank_visibility WHERE chat_id=?",(cid,)).fetchone()[0]>=2000 or self.conn.execute("SELECT COUNT(*) FROM game_rank_visibility").fetchone()[0]>=50000):
                    raise ValueError("排行榜公开名额已满")
                self.conn.execute("INSERT OR REPLACE INTO game_rank_visibility VALUES(?,?,1)", (cid, uid))
            else:
                self.conn.execute("DELETE FROM game_rank_visibility WHERE chat_id=? AND user_id=?", (cid, uid))

    def room(self, cid, rid):
        return self.conn.execute("SELECT * FROM game_rooms WHERE chat_id=? AND id=?", (cid, rid)).fetchone()

    def seats(self, rid):
        return self.conn.execute("SELECT * FROM game_seats WHERE room_id=? ORDER BY seat", (rid,)).fetchall()

    def active(self, cid, uid):
        return self.conn.execute("""SELECT r.* FROM game_rooms r JOIN game_seats s ON r.id=s.room_id
            WHERE r.chat_id=? AND s.user_id=? AND r.phase IN ('waiting','playing') LIMIT 1""", (cid, uid)).fetchone()

    def list_rooms(self, cid, modes):
        result = []
        for r in self.conn.execute("""SELECT * FROM game_rooms WHERE chat_id=? AND phase='waiting'
                                  ORDER BY created LIMIT ?""", (cid, ROOM_LIMIT)):
            if r["kind"] not in modes:
                continue
            seats = self.seats(r["id"])
            host = next((s["name"] for s in seats if s["user_id"] == r["host"]), "群成员")
            result.append({"id": r["id"], "kind": r["kind"], "count": len(seats),
                           "capacity": KINDS[r["kind"]][1], "phase": r["phase"], "host": host,
                           "created": r["created"]})
        return result

    def create(self, cid, uid, name, kind, now):
        on, modes, _ = self.settings(cid)
        if not on or kind not in modes:
            raise ValueError("本群未开放此游戏")
        if self.active(cid, uid):
            raise ValueError("你已有进行中的房间，请先返回")
        if self.conn.execute("SELECT COUNT(*) FROM game_rooms WHERE chat_id=? AND phase IN ('waiting','playing')",
                             (cid,)).fetchone()[0] >= ROOM_LIMIT:
            raise ValueError("本群房间已满")
        if self.conn.execute("SELECT COUNT(*) FROM game_rooms WHERE phase IN ('waiting','playing')").fetchone()[0] >= GLOBAL_LIMIT:
            raise ValueError("服务器房间已满，请稍后")
        rid = secrets.token_hex(12)
        with self.conn:
            self.conn.execute("""INSERT INTO game_rooms(id,chat_id,kind,phase,host,revision,created,touched,deadline)
                                VALUES(?,?,?,'waiting',?,1,?,?,?)""", (rid, cid, kind, uid, now, now, now + WAIT_TTL))
            self.conn.execute("INSERT INTO game_seats VALUES(?,?,?,?)", (rid, 0, uid, safe_name(name)))
        return self.room(cid, rid)

    def join(self, cid, rid, uid, name, now):
        r = self.room(cid, rid)
        on, modes, _ = self.settings(cid)
        if not r or r["phase"] != "waiting" or r["deadline"] <= now or not on or r["kind"] not in modes:
            raise ValueError("房间不存在、已开局或已关闭")
        a = self.active(cid, uid)
        if a:
            if a["id"] == rid:
                return r
            raise ValueError("你已有进行中的房间")
        seats = self.seats(rid)
        if len(seats) >= KINDS[r["kind"]][1]:
            raise ValueError("房间已满")
        with self.conn:
            self.conn.execute("INSERT INTO game_seats VALUES(?,?,?,?)", (rid, len(seats), uid, safe_name(name)))
            self.conn.execute("UPDATE game_rooms SET revision=revision+1,touched=?,deadline=? WHERE id=?",
                              (now, now+WAIT_TTL, rid))
        return self.room(cid, rid)

    def leave(self, cid, rid, uid, now):
        r = self.room(cid, rid)
        if not r or r["phase"] != "waiting":
            raise ValueError("对局进行中；关闭牌桌也可重新连接，超时将托管")
        seats = self.seats(rid)
        if not any(s["user_id"] == uid for s in seats):
            raise ValueError("你不在房间中")
        rest = [s for s in seats if s["user_id"] != uid]
        with self.conn:
            self.conn.execute("DELETE FROM game_seats WHERE room_id=?", (rid,))
            if not rest:
                self.conn.execute("DELETE FROM game_rooms WHERE id=?", (rid,))
            else:
                for i, s in enumerate(rest):
                    self.conn.execute("INSERT INTO game_seats VALUES(?,?,?,?)", (rid,i,s["user_id"],s["name"]))
                host = rest[0]["user_id"] if r["host"] == uid else r["host"]
                self.conn.execute("UPDATE game_rooms SET host=?,revision=revision+1,touched=?,deadline=? WHERE id=?",
                                  (host,now,now+WAIT_TTL,rid))

    def start(self, cid, rid, uid, rev, now):
        r = self.room(cid, rid)
        on,modes,delay = self.settings(cid)
        if not r or r["host"] != uid or r["phase"] != "waiting" or not on or r["kind"] not in modes:
            raise ValueError("仅当前房主可开始已开放的游戏")
        if rev != r["revision"] or r["deadline"] <= now:
            raise ValueError("房间信息已变化，请刷新")
        if len(self.seats(rid)) != KINDS[r["kind"]][1]:
            raise ValueError("人数未满")
        plugin=engine_for(r["kind"])
        state = plugin.new_game(r["kind"],rules=self.gd_rules(cid)) if r["kind"]=="guangdong" else plugin.new_game(r["kind"])
        self._validate_state(state, r["kind"])
        if state["finished"]:
            raise ValueError("开局状态异常")
        with self.conn:
            result = self.conn.execute("""UPDATE game_rooms SET phase='playing',revision=revision+1,state=?,
                         touched=?,deadline=?,started=? WHERE id=? AND revision=? AND phase='waiting'""",
                         (encode(state), now, now+delay, now, rid, rev))
            if result.rowcount != 1:
                raise ValueError("房间信息已变化")
        return self.room(cid,rid)

    def _validate_state(self, state, kind):
        if not isinstance(state,dict) or type(state.get("finished")) is not bool or not isinstance(state.get("phase"),str):
            raise ValueError("对局引擎状态异常")
        if not state["finished"] and (type(state.get("turn")) is not int or not 0 <= state["turn"] < KINDS[kind][1]):
            raise ValueError("回合状态异常")
        if state["finished"]:
            result = state.get("result")
            if not isinstance(result,dict) or not isinstance(result.get("winners"),list) or any(
                    type(s) is not int or not 0 <= s < KINDS[kind][1] for s in result["winners"]):
                raise ValueError("结算状态异常")

    def _transition(self, r, state, now):
        self._validate_state(state, r["kind"])
        result = encode(state.get("result")) if state["finished"] else ""
        phase = "finished" if state["finished"] else "playing"
        delay = self.settings(r["chat_id"])[2]
        # Completed rooms retain result only: never preserve other players' hand state.
        data = "" if state["finished"] else encode(state)
        with self.conn:
            upd = self.conn.execute("""UPDATE game_rooms SET revision=revision+1,phase=?,state=?,result=?,
                touched=?,deadline=? WHERE id=? AND revision=? AND phase='playing'""",
                (phase,data,result,now,0 if state["finished"] else now+delay,r["id"],r["revision"]))
            if upd.rowcount != 1:
                raise ValueError("回合已更新，请刷新")
        return self.room(r["chat_id"],r["id"])

    def move(self, cid, rid, uid, rev, action, now):
        r = self.room(cid,rid)
        on,modes,_ = self.settings(cid)
        if not r or r["phase"] != "playing" or not on or r["kind"] not in modes:
            raise ValueError("对局未进行或已暂停")
        if rev != r["revision"] or r["deadline"] <= now:
            raise ValueError("回合已更新或超时，请刷新")
        player = next((s for s in self.seats(rid) if s["user_id"] == uid),None)
        if not player:
            raise ValueError("你不在本桌")
        state = json.loads(r["state"])
        if state["turn"] != player["seat"]:
            raise ValueError("还没轮到你")
        if not isinstance(action,dict) or not isinstance(action.get("type"),str):
            raise ValueError("无效操作")
        return self._transition(r, engine_for(r["kind"]).apply(state,player["seat"],action),now)

    def timeout(self, r, now):
        if r["phase"] != "playing" or r["deadline"] > now:
            return
        state = json.loads(r["state"])
        return self._transition(r,engine_for(r["kind"]).auto(state),now)

    def cancel(self, r, now, reason):
        with self.conn:
            self.conn.execute("""UPDATE game_rooms SET phase='finished',revision=revision+1,state='',result=?,
                touched=?,deadline=0 WHERE id=? AND phase IN ('waiting','playing')""",
                (encode({"winners":[],"summary":reason,"cancelled":True}),now,r["id"]))

    def due(self, now):
        return self.conn.execute("""SELECT * FROM game_rooms WHERE phase IN ('waiting','playing')
              AND (deadline<=? OR (phase='playing' AND started<=?)) ORDER BY deadline LIMIT 100""",
              (now,now-PLAY_TTL)).fetchall()

    def cleanup(self, now):
        with self.conn:
            # Age limit and bounded global storage, independently of group access.
            self.conn.execute("DELETE FROM game_rooms WHERE phase='finished' AND touched<?", (now-HISTORY_TTL,))
            self.conn.execute("""DELETE FROM game_rooms WHERE phase='finished' AND id IN (
                SELECT id FROM game_rooms WHERE phase='finished' ORDER BY touched DESC,id LIMIT -1 OFFSET ?)""",
                (GLOBAL_HISTORY_LIMIT,))
            self.conn.execute("""DELETE FROM game_rooms WHERE phase='finished' AND id IN (
                SELECT id FROM (SELECT id,ROW_NUMBER() OVER (PARTITION BY chat_id ORDER BY touched DESC,id) n
                  FROM game_rooms WHERE phase='finished') WHERE n>?)""",(HISTORY_LIMIT,))
            self.conn.execute("DELETE FROM game_seats WHERE NOT EXISTS(SELECT 1 FROM game_rooms WHERE id=room_id)")

    def history(self,cid,uid):
        return [{"id":r["id"],"kind":r["kind"],"at":r["touched"],
                 "result":json.loads(r["result"]), "won":r["seat"] in json.loads(r["result"]).get("winners",[])}
                for r in self.conn.execute("""SELECT r.*,s.seat FROM game_rooms r JOIN game_seats s
                    ON s.room_id=r.id WHERE r.chat_id=? AND s.user_id=? AND r.phase='finished'
                    ORDER BY r.touched DESC LIMIT 20""",(cid,uid))]

    def leaderboard(self,cid):
        ranks = {}
        for r in self.conn.execute("""SELECT r.result,s.seat,s.name,s.user_id FROM game_rooms r JOIN game_seats s ON s.room_id=r.id
                JOIN game_rank_visibility v ON v.chat_id=r.chat_id AND v.user_id=s.user_id AND v.visible=1
                WHERE r.chat_id=? AND r.phase='finished' ORDER BY r.touched DESC LIMIT 400""",(cid,)):
            result = json.loads(r["result"])
            if result.get("cancelled"):
                continue
            a = ranks.setdefault(r["user_id"],{"name":r["name"],"played":0,"wins":0})
            a["played"]+=1
            a["wins"]+=int(r["seat"] in result.get("winners",[]))
        return sorted(ranks.values(),key=lambda a:(-a["wins"],-a["played"],a["name"]))[:20]

    def public_room(self,r,uid):
        seats = self.seats(r["id"])
        me=next((s for s in seats if s["user_id"]==uid),None)
        if not me:
            raise ValueError("仅房间成员可查看牌桌")
        game = None
        if r["phase"]=="playing":
            game=engine_for(r["kind"]).view(json.loads(r["state"]),me["seat"])
        elif r["phase"]=="finished":
            result=json.loads(r["result"])
            game={"phase":"finished","status":result.get("summary","对局结束"),"turn":None,"finished":True,
                  "hand":[],"players":[],"table":[],"actions":[],"result":result}
        return {"id":r["id"],"kind":r["kind"],"chat_id":str(r["chat_id"]),"revision":r["revision"],
                "phase":r["phase"],"seat":me["seat"],"host":r["host"]==uid,"capacity":KINDS[r["kind"]][1],
                "players":[{"seat":s["seat"],"name":s["name"]} for s in seats],"deadline":r["deadline"],"game":game}
