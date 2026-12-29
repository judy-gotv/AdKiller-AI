"""Persistent shared fictional planet construction; no monetary economy."""

from __future__ import annotations

import math
from typing import Any


DAY = 86_400
DURATIONS = (7, 30, 90)
GOALS = (24, 60, 120)
EXPLORE_DAILY = 3
EXPLORE_YIELD = 2
CONTRIBUTE_DAILY = 6
BALANCE_CAP = 18
MAX_DONATION = 3
SECTORS = (
    "极昼冰原", "北部高原", "曙光峡谷", "晨雾海盆",
    "赤道沙海", "中央平原", "月影深谷", "银河海岸",
    "南部群山", "回声盆地", "极夜冻土", "远日群岛",
)
STAGES = ("建设大气", "汇聚海洋", "培育森林", "生态养护")


def _timestamp(now: float) -> float:
    if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
        raise ValueError("无效服务器时间")
    return float(now)


def _number(value, low: int, high: int, label: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"无效{label}")
    return value


def _uid(uid: int) -> int:
    return _number(uid, 1, 2**63 - 1, "玩家身份")


class PlanetWorld:
    """Each action runs inside the caller's SQLite transaction.

    All resource ownership/limits, project requirements and deadlines are
    decided here using authenticated player identity and server time.
    """

    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS wp_settings(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                duration_days INTEGER NOT NULL DEFAULT 30,
                goal INTEGER NOT NULL DEFAULT 60
            );
            INSERT OR IGNORE INTO wp_settings(singleton) VALUES(1);
            CREATE TABLE IF NOT EXISTS wp_season(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_at REAL NOT NULL,
                closes_at REAL NOT NULL,
                closed_at REAL,
                goal INTEGER NOT NULL,
                duration_days INTEGER NOT NULL,
                contributions INTEGER NOT NULL DEFAULT 0,
                explorations INTEGER NOT NULL DEFAULT 0,
                participants INTEGER NOT NULL DEFAULT 0,
                advances INTEGER NOT NULL DEFAULT 0,
                maintenance INTEGER NOT NULL DEFAULT 0,
                complete_regions INTEGER,
                atmosphere_regions INTEGER,
                ocean_regions INTEGER
            );
            CREATE UNIQUE INDEX IF NOT EXISTS wp_one_open
                ON wp_season((1)) WHERE closed_at IS NULL;
            CREATE TABLE IF NOT EXISTS wp_region(
                id INTEGER PRIMARY KEY CHECK(id>=0 AND id<12),
                stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 3),
                progress INTEGER NOT NULL DEFAULT 0 CHECK(progress>=0),
                goal INTEGER NOT NULL DEFAULT 0 CHECK(goal>=0),
                maintenance INTEGER NOT NULL DEFAULT 0 CHECK(maintenance>=0),
                explorations INTEGER NOT NULL DEFAULT 0 CHECK(explorations>=0)
            );
            CREATE TABLE IF NOT EXISTS wp_player(
                uid INTEGER PRIMARY KEY,
                day INTEGER NOT NULL,
                balance INTEGER NOT NULL DEFAULT 0 CHECK(balance BETWEEN 0 AND 18),
                explored_today INTEGER NOT NULL DEFAULT 0 CHECK(explored_today BETWEEN 0 AND 3),
                donated_today INTEGER NOT NULL DEFAULT 0 CHECK(donated_today BETWEEN 0 AND 6),
                season_id INTEGER NOT NULL,
                season_contribution INTEGER NOT NULL DEFAULT 0 CHECK(season_contribution>=0),
                season_explorations INTEGER NOT NULL DEFAULT 0 CHECK(season_explorations>=0),
                lifetime_contribution INTEGER NOT NULL DEFAULT 0 CHECK(lifetime_contribution>=0),
                revision INTEGER NOT NULL DEFAULT 0
            );
        """)
        conn.executemany("INSERT OR IGNORE INTO wp_region(id) VALUES(?)",
                         [(i,) for i in range(len(SECTORS))])

    def _latest(self):
        return self.conn.execute("SELECT * FROM wp_season ORDER BY id DESC LIMIT 1").fetchone()

    def _settings(self):
        return self.conn.execute("SELECT * FROM wp_settings WHERE singleton=1").fetchone()

    def _totals(self) -> dict[str, int]:
        row = self.conn.execute("""
            SELECT SUM(stage>=1), SUM(stage>=2), SUM(stage>=3),
                   SUM(stage), SUM(maintenance), MIN(stage)
            FROM wp_region
        """).fetchone()
        return dict(atmosphere=int(row[0]), ocean=int(row[1]),
                    forest=int(row[2]), completed_projects=int(row[3]),
                    maintenance=int(row[4]), global_stage=int(row[5]))

    def tick(self, now: float) -> None:
        """Close at actual deadline once; never silently start/reset a season."""
        now = _timestamp(now)
        s = self._latest()
        if s is None or s["closed_at"] is not None or now < s["closes_at"]:
            return
        t = self._totals()
        self.conn.execute("""
            UPDATE wp_season SET closed_at=closes_at,
                complete_regions=?, atmosphere_regions=?, ocean_regions=?
            WHERE id=? AND closed_at IS NULL
        """, (t["forest"], t["atmosphere"], t["ocean"], s["id"]))

    def _active(self, now: float):
        self.tick(now)
        s = self._latest()
        if s is None or s["closed_at"] is not None or now < s["opened_at"]:
            raise ValueError("赛季尚未开启或已结束，等待所有者开启下一赛季")
        return s

    def _player(self, uid: int, now: float, season_id: int) -> dict[str, int]:
        """Return daily/season counters as of server time without creating mode data."""
        day = int(now // DAY)
        r = self.conn.execute("SELECT * FROM wp_player WHERE uid=?", (uid,)).fetchone()
        if r is None:
            return {
                "uid": uid, "day": day, "balance": 0, "explored_today": 0,
                "donated_today": 0, "season_id": season_id,
                "season_contribution": 0, "season_explorations": 0,
                "lifetime_contribution": 0, "revision": 0,
            }
        p = dict(r)
        # Never grant a second daily allowance because a clock moved backwards.
        if day > p["day"]:
            p.update(day=day, explored_today=0, donated_today=0)
        if season_id != p["season_id"]:
            p.update(season_id=season_id, season_contribution=0, season_explorations=0)
        return p

    def _save_player(self, p):
        fields = ("day", "balance", "explored_today", "donated_today", "season_id",
                  "season_contribution", "season_explorations", "lifetime_contribution", "revision")
        self.conn.execute("""
            INSERT INTO wp_player(uid,day,balance,explored_today,donated_today,
                season_id,season_contribution,season_explorations,lifetime_contribution,revision)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(uid) DO UPDATE SET
                day=excluded.day, balance=excluded.balance,
                explored_today=excluded.explored_today, donated_today=excluded.donated_today,
                season_id=excluded.season_id,
                season_contribution=excluded.season_contribution,
                season_explorations=excluded.season_explorations,
                lifetime_contribution=excluded.lifetime_contribution, revision=excluded.revision
        """, (p["uid"], *(p[key] for key in fields)))

    @staticmethod
    def _public_season(s) -> dict[str, Any]:
        if s is None:
            return {"id": 0, "status": "waiting"}
        return {
            "id": s["id"], "status": "active" if s["closed_at"] is None else "closed",
            "opened_at": s["opened_at"], "closes_at": s["closes_at"],
            "closed_at": s["closed_at"], "goal": s["goal"],
            "duration_days": s["duration_days"],
            "contributions": s["contributions"], "explorations": s["explorations"],
            "participants": s["participants"], "advances": s["advances"],
            "maintenance": s["maintenance"], "complete_regions": s["complete_regions"],
            "atmosphere_regions": s["atmosphere_regions"], "ocean_regions": s["ocean_regions"],
        }

    def view(self, uid: int, now: float) -> dict:
        uid, now = _uid(uid), _timestamp(now)
        self.tick(now)
        s = self._latest()
        current = self._public_season(s)
        p = self._player(uid, now, current["id"])
        totals = self._totals()
        regions = []
        for r in self.conn.execute("SELECT * FROM wp_region ORDER BY id"):
            regions.append({
                "id": r["id"], "name": SECTORS[r["id"]], "stage": r["stage"],
                "stage_name": STAGES[r["stage"]],
                "progress": r["progress"], "goal": r["goal"],
                "maintenance": r["maintenance"], "explorations": r["explorations"],
                "available": r["stage"] == totals["global_stage"],
            })
        history = [self._public_season(r) for r in self.conn.execute(
            "SELECT * FROM wp_season WHERE closed_at IS NOT NULL ORDER BY id DESC LIMIT 8")]
        # The caller's own revision is useful against replays. No uid/names of
        # this or any other player are included in public-world objects.
        own = {k: p[k] for k in (
            "day", "balance", "explored_today", "donated_today", "season_contribution",
            "season_explorations", "lifetime_contribution", "revision",
        )}
        own["explores_left"] = EXPLORE_DAILY - own["explored_today"]
        own["donations_left"] = CONTRIBUTE_DAILY - own["donated_today"]
        return {
            "season": current, "regions": regions, "totals": totals,
            "self": own, "history": history,
            "explore_yield": EXPLORE_YIELD, "balance_cap": BALANCE_CAP,
            "max_donation": MAX_DONATION, "server_now": now,
            "can_play": current["status"] == "active" and now >= current["opened_at"],
        }

    def action(self, uid: int, data: dict, now: float) -> str:
        uid, now = _uid(uid), _timestamp(now)
        if not isinstance(data, dict) or data.get("op") not in ("explore", "contribute"):
            raise ValueError("无效星球操作")
        op = data["op"]
        expected = {"op", "season", "revision", "day", "sector"}
        if op == "contribute":
            expected.update(("stage", "amount"))
        if set(data) != expected:
            raise ValueError("星球操作字段不完整或含有未知字段")
        season = _number(data["season"], 1, 2**63 - 1, "赛季")
        rev = _number(data["revision"], 0, 2**63 - 1, "操作版本")
        day = _number(data["day"], 0, 2**63 - 1, "服务器日期")
        sector = _number(data["sector"], 0, len(SECTORS) - 1, "区域")
        s = self._active(now)
        if s["id"] != season:
            raise ValueError("赛季已更新，请刷新星球")
        p = self._player(uid, now, season)
        if rev != p["revision"] or day != p["day"] or day != int(now // DAY):
            raise ValueError("操作已处理或日期更新，请刷新星球")
        r = self.conn.execute("SELECT * FROM wp_region WHERE id=?", (sector,)).fetchone()
        first = int(p["season_contribution"] == 0 and p["season_explorations"] == 0)
        if op == "explore":
            if p["explored_today"] >= EXPLORE_DAILY:
                raise ValueError("今日探索次数已用完")
            if p["balance"] + EXPLORE_YIELD > BALANCE_CAP:
                raise ValueError("建设物资仓已满，请先参与建设")
            p["balance"] += EXPLORE_YIELD
            p["explored_today"] += 1
            p["season_explorations"] += 1
            self.conn.execute("UPDATE wp_region SET explorations=explorations+1 WHERE id=?", (sector,))
            self.conn.execute("""
                UPDATE wp_season SET explorations=explorations+1,
                    participants=participants+? WHERE id=?
            """, (first, season))
            message = f"探索{SECTORS[sector]}成功，获得 {EXPLORE_YIELD} 建设物资"
        else:
            stage = _number(data["stage"], 0, 3, "建设阶段")
            amount = _number(data["amount"], 1, MAX_DONATION, "建设数量")
            if r["stage"] != stage:
                raise ValueError("本区域建设阶段已经变化，请刷新后再贡献")
            if stage != self._totals()["global_stage"]:
                raise ValueError("等待全服当前阶段全部建成，再开启这个工程")
            if p["balance"] < amount:
                raise ValueError("建设物资不足，先探索获取")
            if p["donated_today"] + amount > CONTRIBUTE_DAILY:
                raise ValueError("超过今日建设贡献上限")
            if stage < 3 and not (0 < amount <= r["goal"] - r["progress"]):
                raise ValueError("贡献数量超过本阶段剩余需求，请刷新")
            p["balance"] -= amount
            p["donated_today"] += amount
            p["season_contribution"] += amount
            p["lifetime_contribution"] += amount
            finished = maintenance = 0
            if stage == 3:
                maintenance = amount
                self.conn.execute("UPDATE wp_region SET maintenance=maintenance+? WHERE id=?", (amount, sector))
                message = f"{SECTORS[sector]}生态养护增加 {amount}"
            elif r["progress"] + amount == r["goal"]:
                finished = 1
                new_stage = stage + 1
                # The next project's goal snapshots the current season preset.
                # Existing unfinished goals and actual work never lose progress.
                self.conn.execute("UPDATE wp_region SET stage=?,progress=0,goal=? WHERE id=?",
                                  (new_stage, s["goal"] if new_stage < 3 else 0, sector))
                message = f"{SECTORS[sector]}：{STAGES[stage]}已建成！进入{STAGES[new_stage]}"
            else:
                self.conn.execute("UPDATE wp_region SET progress=progress+? WHERE id=?", (amount, sector))
                message = f"已向{SECTORS[sector]}的{STAGES[stage]}贡献 {amount} 建设物资"
            self.conn.execute("""
                UPDATE wp_season SET contributions=contributions+?, advances=advances+?,
                    participants=participants+?, maintenance=maintenance+? WHERE id=?
            """, (amount, finished, first, maintenance, season))
        p["revision"] += 1
        self._save_player(p)
        return message

    def admin_view(self, now: float) -> dict:
        now = _timestamp(now)
        self.tick(now)
        s = self._latest()
        cfg = self._settings()
        totals = self._totals()
        status = "尚无赛季" if s is None else (
            f"第 {s['id']} 赛季已结束" if s["closed_at"] is not None else f"第 {s['id']} 赛季进行中")
        text = (
            f"🪐 星球改造计划 · {status}\n"
            f"全服：大气 {totals['atmosphere']}/{len(SECTORS)}，海洋 {totals['ocean']}/{len(SECTORS)}，"
            f"森林 {totals['forest']}/{len(SECTORS)}\n"
            f"下一赛季：{cfg['duration_days']}天，每个新阶段目标 {cfg['goal']} 物资\n"
            "已建成阶段、未完成工程进度以及仓内物资皆会延续。赛季到期只归档本季统计，"
            "不会清空星球。赛季由所有者确认开启。"
        )
        if s is not None and s["closed_at"] is None:
            from datetime import datetime, timezone
            text += f"\n本季结束：{datetime.fromtimestamp(s['closes_at'], timezone.utc):%Y-%m-%d %H:%M} UTC"
        actions = [
            [f"d{x}", ("✅ " if cfg["duration_days"] == x else "") + f"下季时长 {x}天"] for x in DURATIONS
        ] + [
            [f"g{x}", ("✅ " if cfg["goal"] == x else "") + f"下季新工程 {x}物资"] for x in GOALS
        ]
        if s is None or s["closed_at"] is not None:
            actions.append(["start", "开启下一赛季（保留星球）"])
        return {"text": text, "actions": actions, "fence": [s["id"] if s else 0,s["closed_at"] if s else None,cfg["duration_days"],cfg["goal"]]}

    def admin(self, key: str, now: float) -> str:
        now = _timestamp(now)
        self.tick(now)
        if not isinstance(key, str):
            raise ValueError("未知星球管理操作")
        if key in {f"d{x}" for x in DURATIONS}:
            duration = int(key[1:])
            self.conn.execute("UPDATE wp_settings SET duration_days=? WHERE singleton=1", (duration,))
            return f"已保存下季时长 {duration}天"
        if key in {f"g{x}" for x in GOALS}:
            goal = int(key[1:])
            self.conn.execute("UPDATE wp_settings SET goal=? WHERE singleton=1", (goal,))
            return f"已保存下季新工程目标 {goal}物资"
        if key != "start":
            raise ValueError("未知星球管理操作")
        current = self._latest()
        if current is not None and current["closed_at"] is None:
            raise ValueError("当前赛季仍在进行，不可重复开启")
        if current is not None and now < current["closes_at"]:
            raise ValueError("服务器时间异常，不可开启新赛季")
        cfg = self._settings()
        cur = self.conn.execute("""
            INSERT INTO wp_season(opened_at,closes_at,goal,duration_days)
            VALUES(?,?,?,?)
        """, (now, now + cfg["duration_days"] * DAY, cfg["goal"], cfg["duration_days"]))
        self.conn.execute("UPDATE wp_region SET goal=? WHERE stage<3 AND goal=0", (cfg["goal"],))
        return f"第 {cur.lastrowid} 赛季已开启，星球进度完整继承"
