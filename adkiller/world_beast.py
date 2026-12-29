"""One installation-wide, free, server-authoritative festival boss raid."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

UTC8 = timezone(timedelta(hours=8))
# Verified Gregorian/lunar conversion, Hong Kong Observatory's 2027 and 2028
# calendar tables. No approximated lunar calendar or automatic new event.
FESTIVAL_EVES = ((2027, 2, 5), (2028, 1, 25))
HP_PRESETS = (1200, 12000, 40000)
TURN_PRESETS = (20, 40, 60)
MAX_WARD = 25
MAX_PLAYERS = 20_000
WAIT_SECONDS = 900
JOIN_COOLDOWN = 20
PREP_QUOTA = 3
FINAL_QUOTA = 6
HISTORY_LIMIT = 12
ACTIVE = {"scheduled", "prep", "final"}
PHASE_LABELS = {
    "idle": "尚未开战", "scheduled": "已安排·等待开场", "prep": "年兽攻城·备战",
    "final": "除夕·总决战", "won": "年兽已被击退", "lost": "城门未守住", "cancelled": "活动已结束（取消）",
}


def festival_window(now: float, excluded=()):
    for y, m, d in FESTIVAL_EVES:
        eve = datetime(y, m, d, 20, tzinfo=UTC8)
        end = eve.replace(hour=0) + timedelta(days=1)
        if now < end.timestamp() and eve.timestamp() not in excluded:
            start = (eve.replace(hour=0) - timedelta(days=7)).timestamp()
            return start, eve.timestamp(), end.timestamp()
    return None


def local_day(now):
    return int((now + 8 * 3600) // 86400)


def date_label(ts):
    return datetime.fromtimestamp(ts, UTC8).strftime("%Y-%m-%d %H:%M")


def phase_label(e):
    if e["preset"] == "training" and e["phase"] == "final":
        return "演练·总决战"
    return PHASE_LABELS[e["phase"]]


def floor_hp(max_hp):
    return (max_hp * 40 + 99) // 100


class BeastWorld:
    """All mutations use the caller's transaction. No IO besides SQLite."""

    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
          CREATE TABLE IF NOT EXISTS beast_world_config (
            id INTEGER PRIMARY KEY CHECK(id=1), max_hp INTEGER NOT NULL,
            turn_seconds INTEGER NOT NULL);
          INSERT OR IGNORE INTO beast_world_config VALUES(1,12000,40);
          CREATE TABLE IF NOT EXISTS beast_world_event (
            id INTEGER PRIMARY KEY CHECK(id=1), event_id INTEGER NOT NULL,
            preset TEXT NOT NULL, phase TEXT NOT NULL, starts REAL NOT NULL,
            finale REAL NOT NULL, ends REAL NOT NULL, hp INTEGER NOT NULL,
            max_hp INTEGER NOT NULL, turn_seconds INTEGER NOT NULL,
            ward INTEGER NOT NULL DEFAULT 0, active_ticket INTEGER NOT NULL DEFAULT 0,
            until REAL NOT NULL DEFAULT 0, actions INTEGER NOT NULL DEFAULT 0,
            damage INTEGER NOT NULL DEFAULT 0, couplets INTEGER NOT NULL DEFAULT 0,
            participants INTEGER NOT NULL DEFAULT 0, finished REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS beast_world_players (
            uid INTEGER PRIMARY KEY, day INTEGER NOT NULL,
            prep_used INTEGER NOT NULL DEFAULT 0, final_used INTEGER NOT NULL DEFAULT 0,
            actions INTEGER NOT NULL DEFAULT 0, damage INTEGER NOT NULL DEFAULT 0,
            couplets INTEGER NOT NULL DEFAULT 0, last_join REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS beast_world_queue (
            ticket INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL UNIQUE,
            joined REAL NOT NULL);
          CREATE INDEX IF NOT EXISTS beast_world_queue_join_idx ON beast_world_queue(joined);
          CREATE TABLE IF NOT EXISTS beast_world_festival_used (
            finale REAL PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS beast_world_history (
            event_id INTEGER PRIMARY KEY, preset TEXT NOT NULL, result TEXT NOT NULL,
            max_hp INTEGER NOT NULL, hp INTEGER NOT NULL, actions INTEGER NOT NULL,
            damage INTEGER NOT NULL, couplets INTEGER NOT NULL, participants INTEGER NOT NULL,
            started REAL NOT NULL, finale REAL NOT NULL, finished REAL NOT NULL);
        """)

    def _event(self):
        return self.conn.execute("SELECT * FROM beast_world_event WHERE id=1").fetchone()

    def _next_festival(self, now):
        used = {r[0] for r in self.conn.execute("SELECT finale FROM beast_world_festival_used")}
        return festival_window(now, used)

    def _config(self):
        return self.conn.execute("SELECT * FROM beast_world_config WHERE id=1").fetchone()

    def _player(self, uid):
        return self.conn.execute("SELECT * FROM beast_world_players WHERE uid=?", (uid,)).fetchone()

    def _ticket(self, uid):
        return self.conn.execute("SELECT * FROM beast_world_queue WHERE uid=?", (uid,)).fetchone()

    def _queue_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM beast_world_queue").fetchone()[0]

    def _clear_queue(self):
        self.conn.execute("DELETE FROM beast_world_queue")
        self.conn.execute("UPDATE beast_world_event SET active_ticket=0,until=0 WHERE id=1")

    @staticmethod
    def _queue_limit(e):
        return min(64, WAIT_SECONDS // e["turn_seconds"])

    @staticmethod
    def _prepared(e):
        return e["phase"] == "prep" and e["hp"] <= floor_hp(e["max_hp"]) and e["ward"] >= MAX_WARD

    def _finish(self, result, now):
        self._clear_queue()
        self.conn.execute("UPDATE beast_world_event SET phase=?,finished=? WHERE id=1", (result, now))
        self.conn.execute("""INSERT OR IGNORE INTO beast_world_history
            SELECT event_id,preset,phase,max_hp,hp,actions,damage,couplets,participants,
                   starts,finale,finished FROM beast_world_event WHERE id=1""")
        self.conn.execute("""DELETE FROM beast_world_history WHERE event_id NOT IN
            (SELECT event_id FROM beast_world_history ORDER BY event_id DESC LIMIT ?)""", (HISTORY_LIMIT,))

    def tick(self, now):
        """Advance durable phases and grant at most one fresh turn. Offline turns
        are not replayed or awarded. Expired queue tickets simply disappear.
        """
        if not math.isfinite(now):
            raise ValueError("无效活动时间")
        e = self._event()
        if e is None or e["phase"] not in ACTIVE:
            return
        if e["preset"] == "festival" and e["phase"] == "scheduled" and now >= e["starts"]:
            self.conn.execute("INSERT OR IGNORE INTO beast_world_festival_used(finale) VALUES(?)", (e["finale"],))
        if now >= e["ends"]:
            self._finish("won" if e["hp"] == 0 else "lost", now)
            return
        if now < e["starts"]:
            return
        phase = "final" if now >= e["finale"] else "prep"
        if phase != e["phase"]:
            # An old preparation ticket never becomes a finale ticket. Keep the
            # rest of the unexpired FIFO queue; no retroactive turns after restart.
            if e["active_ticket"]:
                self.conn.execute("DELETE FROM beast_world_queue WHERE ticket=?", (e["active_ticket"],))
            self.conn.execute("UPDATE beast_world_event SET phase=?,active_ticket=0,until=0 WHERE id=1", (phase,))
            e = self._event()
        if self._prepared(e):
            self._clear_queue()
            return
        # The current ticket expires independently of when it first entered FIFO.
        if e["active_ticket"]:
            if now >= e["until"]:
                self.conn.execute("DELETE FROM beast_world_queue WHERE ticket=?", (e["active_ticket"],))
                self.conn.execute("UPDATE beast_world_event SET active_ticket=0,until=0 WHERE id=1")
                e = self._event()
            elif self.conn.execute("SELECT 1 FROM beast_world_queue WHERE ticket=?", (e["active_ticket"],)).fetchone() is None:
                self.conn.execute("UPDATE beast_world_event SET active_ticket=0,until=0 WHERE id=1")
                e = self._event()
        self.conn.execute("DELETE FROM beast_world_queue WHERE joined<=? AND ticket<>?", (now - WAIT_SECONDS, e["active_ticket"]))
        if not e["active_ticket"]:
            queued = self.conn.execute("SELECT ticket FROM beast_world_queue ORDER BY ticket LIMIT 1").fetchone()
            if queued is not None:
                deadline = e["finale"] if phase == "prep" else e["ends"]
                self.conn.execute("UPDATE beast_world_event SET active_ticket=?,until=? WHERE id=1",
                                  (queued["ticket"], min(deadline, now + e["turn_seconds"])))

    def _used(self, p, phase, now):
        if p is None or p["day"] != local_day(now):
            return 0
        return p["final_used" if phase == "final" else "prep_used"]

    @staticmethod
    def _quota(phase):
        return FINAL_QUOTA if phase == "final" else PREP_QUOTA

    def _damage(self, e, op):
        final = e["phase"] == "final"
        if op == "couplet":
            new_ward = min(MAX_WARD, e["ward"] + 1)
            raw = 35 if final else 10
        else:
            new_ward = e["ward"]
            raw = (70 + 4 * e["ward"]) if final else (25 + e["ward"])
        minimum = 0 if final else floor_hp(e["max_hp"])
        return min(raw, max(0, e["hp"] - minimum)), new_ward

    def action(self, uid: int, data: dict, now: float) -> str:
        if type(uid) is not int or not 1 <= uid < 2**63 or not isinstance(data, dict):
            raise ValueError("无效操作")
        op = data.get("op")
        if not isinstance(op, str) or op not in ("join", "leave", "firecracker", "couplet"):
            raise ValueError("未知年兽操作")
        allowed = {"op", "event_id"} if op == "join" else {"op", "event_id", "ticket"}
        if set(data) != allowed or type(data.get("event_id")) is not int:
            raise ValueError("请刷新活动面板后操作")
        self.tick(now)
        e = self._event()
        if e is None or e["event_id"] != data["event_id"]:
            raise ValueError("活动已更换，请刷新")
        if e["phase"] not in {"prep", "final"}:
            raise ValueError("当前不在迎战时段")
        if self._prepared(e):
            raise ValueError("备战已完成，请等待除夕决战")
        q = self._ticket(uid)
        p = self._player(uid)
        if op == "join":
            if q:
                return "已在队列中，请等待你的回合"
            if self._used(p, e["phase"], now) >= self._quota(e["phase"]):
                raise ValueError("今天该阶段的迎战次数已用完")
            if p and now < p["last_join"] + JOIN_COOLDOWN:
                raise ValueError("刚刚离开或完成回合，请稍后再排队")
            if self._queue_count() >= self._queue_limit(e):
                raise ValueError("城门排队已满，请稍后再来")
            if p is None:
                if self.conn.execute("SELECT COUNT(*) FROM beast_world_players").fetchone()[0] >= MAX_PLAYERS:
                    raise ValueError("本期参与规模已达上限")
                self.conn.execute("INSERT INTO beast_world_players(uid,day,last_join) VALUES(?,?,?)",
                                  (uid, local_day(now), now))
            else:
                self.conn.execute("UPDATE beast_world_players SET last_join=? WHERE uid=?", (now, uid))
            self.conn.execute("INSERT INTO beast_world_queue(uid,joined) VALUES(?,?)", (uid, now))
            self.tick(now)
            return "已登上迎战队列"
        if type(data.get("ticket")) is not int or q is None or q["ticket"] != data["ticket"]:
            raise ValueError("队列票已失效，请刷新")
        if op == "leave":
            self.conn.execute("DELETE FROM beast_world_queue WHERE ticket=?", (q["ticket"],))
            self.conn.execute("UPDATE beast_world_players SET last_join=? WHERE uid=?", (now, uid))
            self.tick(now)
            return "已退出队列"
        if q["ticket"] != e["active_ticket"] or now >= e["until"]:
            raise ValueError("还没轮到你，或本回合已超时")
        if self._used(p, e["phase"], now) >= self._quota(e["phase"]):
            raise ValueError("今天该阶段的迎战次数已用完")
        dmg, new_ward = self._damage(e, op)
        if dmg == 0 and new_ward == e["ward"]:
            raise ValueError("该行动已无效果，请选择其他迎战方式")
        is_couplet = int(op == "couplet")
        first = int(p["actions"] == 0)
        if p["day"] != local_day(now):
            self.conn.execute("UPDATE beast_world_players SET day=?,prep_used=0,final_used=0 WHERE uid=?", (local_day(now), uid))
        phase = e["phase"]
        counter = "final_used" if phase == "final" else "prep_used"
        self.conn.execute(f"""UPDATE beast_world_players SET {counter}={counter}+1,actions=actions+1,
            damage=damage+?,couplets=couplets+?,last_join=? WHERE uid=?""", (dmg, is_couplet, now, uid))
        self.conn.execute("""UPDATE beast_world_event SET hp=hp-?,ward=?,actions=actions+1,
            damage=damage+?,couplets=couplets+?,participants=participants+?,active_ticket=0,until=0 WHERE id=1""",
                          (dmg, new_ward, dmg, is_couplet, first))
        self.conn.execute("DELETE FROM beast_world_queue WHERE ticket=?", (q["ticket"],))
        if e["hp"] - dmg == 0:
            self._finish("won", now)
            return "🎉 全服齐心击退年兽！"
        self.tick(now)
        if is_couplet:
            return f"已贴上虚拟春联，削弱值 +{new_ward-e['ward']}，年兽生命 -{dmg}"
        return f"虚拟鞭炮庆典完成，年兽生命 -{dmg}"

    def view(self, uid: int, now: float) -> dict:
        self.tick(now)
        cfg = self._config()
        e = self._event()
        history = [dict(r) for r in self.conn.execute("SELECT * FROM beast_world_history ORDER BY event_id DESC LIMIT 5")]
        if e is None:
            return {"phase":"idle", "phase_label":PHASE_LABELS["idle"], "event_id":0,
                    "hp":cfg["max_hp"], "max_hp":cfg["max_hp"], "ward":0, "max_ward":MAX_WARD,
                    "now":now,"history":history,"self":{"ticket":0,"position":0,"your_turn":False},
                    "queue_count":0,"queue_limit":0,"actions":0,"damage":0,"couplets":0,"participants":0,
                    "can_join":False,"can_firecracker":False,"can_couplet":False}
        p = self._player(uid)
        q = self._ticket(uid)
        phase = e["phase"]
        ticket = q["ticket"] if q else 0
        position = self.conn.execute("SELECT COUNT(*) FROM beast_world_queue WHERE ticket<=?", (ticket,)).fetchone()[0] if q else 0
        used, quota = self._used(p, phase, now), self._quota(phase)
        count = self._queue_count()
        live = phase in {"prep", "final"} and not self._prepared(e)
        your_turn = bool(q and live and q["ticket"] == e["active_ticket"] and now < e["until"])
        fire, _ = self._damage(e, "firecracker")
        couplet, ward = self._damage(e, "couplet")
        state = {k: e[k] for k in ("event_id","preset","phase","starts","finale","ends","hp","max_hp","ward",
                                  "actions","damage","couplets","participants","finished","turn_seconds")}
        state.update({"phase_label":phase_label(e), "now":now,"max_ward":MAX_WARD,
                      "prep_floor":floor_hp(e["max_hp"]), "prepared":self._prepared(e),
                      "queue_count":count,"queue_limit":self._queue_limit(e),"active_until":e["until"],
                      "active":bool(e["active_ticket"]), "history":history,
                      "self":{"ticket":ticket,"position":position,"your_turn":your_turn,
                              "used":used,"quota":quota,"actions":p["actions"] if p else 0,
                              "damage":p["damage"] if p else 0,"couplets":p["couplets"] if p else 0,
                              "join_after":p["last_join"]+JOIN_COOLDOWN if p else 0},
                      "can_join":bool(live and not q and used<quota and count<self._queue_limit(e)
                                      and (not p or now>=p["last_join"]+JOIN_COOLDOWN)),
                      "can_firecracker":bool(your_turn and used<quota and fire>0),
                      "can_couplet":bool(your_turn and used<quota and (couplet>0 or ward>e["ward"])),
                      "firecracker_damage":fire,"couplet_damage":couplet,"couplet_weakening":ward-e["ward"]})
        return state

    def admin_view(self, now: float) -> dict:
        self.tick(now)
        e = self._event()
        cfg = self._config()
        text = ["🏮 全服年兽·活动管理（全实例）", f"下期生命值：{cfg['max_hp']}；回合：{cfg['turn_seconds']}秒"]
        acts = []
        if e:
            text += [f"第 {e['event_id']} 期：{phase_label(e)}，生命 {e['hp']}/{e['max_hp']}，参与 {e['participants']} 人",
                     f"开场 {date_label(e['starts'])}\n决战 {date_label(e['finale'])}\n结束 {date_label(e['ends'])}（UTC+8）"]
        if e and e["phase"] in ACTIVE:
            acts.append(["cancel", "取消本期（不奖励）"])
            text.append("活动已安排或正在进行。需先结束活动，才能切换新一期设置。")
        else:
            acts.extend([[f"hp_{hp}", f"{'✓ ' if hp==cfg['max_hp'] else ''}下期生命 {hp}"] for hp in HP_PRESETS])
            acts.extend([[f"turn_{sec}", f"{'✓ ' if sec==cfg['turn_seconds'] else ''}单回合 {sec} 秒"] for sec in TURN_PRESETS])
            window = self._next_festival(now)
            if window:
                text += [f"下一次已知除夕：{date_label(window[1])}；正式活动提前七日备战。"]
                acts.append(["start_festival", "安排除夕正式活动"])
            else:
                text.append("内置农历日期仅覆盖 2027、2028 除夕，后续请更新日期表；短期演练可随时举行。")
            acts.append(["start_training", "启动演练（10分钟备战+30分钟决战）"])
        text.append("免费虚拟协作，只有荣誉统计，无下注、兑奖或充值。")
        return {"text":"\n".join(text), "actions":acts, "fence":[e["event_id"] if e else 0,e["phase"] if e else "idle",cfg["max_hp"],cfg["turn_seconds"]]}

    def admin(self, key: str, now: float) -> str:
        self.tick(now)
        e = self._event()
        live = e is not None and e["phase"] in ACTIVE
        if key == "cancel":
            if not live:
                raise ValueError("目前没有可取消的年兽活动")
            self._finish("cancelled", now)
            return "本期已取消；保留本期汇总，不发放任何奖励"
        if live:
            raise ValueError("活动正在进行或已安排，请勿覆盖现有活动")
        if key in {f"hp_{hp}" for hp in HP_PRESETS}:
            self.conn.execute("UPDATE beast_world_config SET max_hp=? WHERE id=1", (int(key[3:]),))
            return "下期生命值已保存，启动下一期时生效"
        if key in {f"turn_{sec}" for sec in TURN_PRESETS}:
            self.conn.execute("UPDATE beast_world_config SET turn_seconds=? WHERE id=1", (int(key[5:]),))
            return "下期回合时限已保存，启动下一期时生效"
        if key == "start_festival":
            window = self._next_festival(now)
            if window is None:
                raise ValueError("暂无下一次已核准的除夕日期，请更新日期表")
            starts, finale, ends = window
            preset = "festival"
        elif key == "start_training":
            starts, finale, ends = now, now+600, now+2400
            preset = "training"
        else:
            raise ValueError("未知活动管理操作")
        next_id = (e["event_id"] + 1) if e else 1
        cfg = self._config()
        self.conn.execute("DELETE FROM beast_world_players")
        self.conn.execute("DELETE FROM beast_world_queue")
        self.conn.execute("DELETE FROM beast_world_event")
        self.conn.execute("""INSERT INTO beast_world_event
            (id,event_id,preset,phase,starts,finale,ends,hp,max_hp,turn_seconds)
            VALUES(1,?,?,?,?,?,?,?,?,?)""", (next_id,preset,"scheduled",starts,finale,ends,cfg["max_hp"],cfg["max_hp"],cfg["turn_seconds"]))
        self.tick(now)
        return f"第 {next_id} 期年兽活动已安排，决战时间：{date_label(finale)}（UTC+8）"
