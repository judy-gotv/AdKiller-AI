"""Co-op farm → restaurant supply chain. Only server state determines goods and time.

This module is shared by the eligible groups of ONE bot deployment. Every action is
inside the caller's SQLite transaction. All resources are virtual in-game goods.
"""

from __future__ import annotations

import sqlite3

CROPS = {
    "carrot": {"label": "胡萝卜", "icon": "🥕", "seconds": 60, "yield": 3},
    "tomato": {"label": "番茄", "icon": "🍅", "seconds": 90, "yield": 4},
    "wheat": {"label": "小麦", "icon": "🌾", "seconds": 120, "yield": 5},
}
RECIPES = {
    "salad": {"label": "田园沙拉", "icon": "🥗", "seconds": 25,
              "ingredients": {"carrot": 2, "tomato": 1}, "seeds": 2},
    "noodles": {"label": "番茄面", "icon": "🍝", "seconds": 40,
                "ingredients": {"tomato": 2, "wheat": 2}, "seeds": 3},
    "flatbread": {"label": "蔬菜烤饼", "icon": "🥙", "seconds": 55,
                  "ingredients": {"carrot": 2, "tomato": 1, "wheat": 2}, "seeds": 4},
}
PACES = {"fast": (1, 2, "快速"), "normal": (1, 1, "标准"), "relaxed": (2, 1, "慢节奏")}
DAILY_LIMITS = (24, 36, 60)
DAILY_SEEDS = 6
SEED_CAP = 240
PANTRY_CAP = 200
INVENTORY_CAP = 40
PLAYER_CAP = 20000
PLOT_COUNT = 6
KITCHEN_COUNT = 2
DELIVERY_CAP = 10
COUNTER_CAP = 2**52
ROLES = {"farm": "农场队", "restaurant": "餐厅队"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS wf_world (
    id INTEGER PRIMARY KEY CHECK(id=1), pace TEXT NOT NULL DEFAULT 'normal',
    daily_limit INTEGER NOT NULL DEFAULT 36, seeds INTEGER NOT NULL DEFAULT 12,
    carrot INTEGER NOT NULL DEFAULT 0, tomato INTEGER NOT NULL DEFAULT 0,
    wheat INTEGER NOT NULL DEFAULT 0,
    planted INTEGER NOT NULL DEFAULT 0, harvested INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0, cooked INTEGER NOT NULL DEFAULT 0,
    served INTEGER NOT NULL DEFAULT 0,
    day INTEGER NOT NULL DEFAULT -1, today_delivered INTEGER NOT NULL DEFAULT 0,
    today_served INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO wf_world(id) VALUES (1);
CREATE TABLE IF NOT EXISTS wf_player (
    uid INTEGER PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('farm','restaurant')),
    revision INTEGER NOT NULL, day INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
    seed_today INTEGER NOT NULL DEFAULT 6, carrot INTEGER NOT NULL DEFAULT 0,
    tomato INTEGER NOT NULL DEFAULT 0, wheat INTEGER NOT NULL DEFAULT 0,
    harvested INTEGER NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0,
    served INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS wf_role_idx ON wf_player(role);
CREATE TABLE IF NOT EXISTS wf_plot (
    uid INTEGER NOT NULL REFERENCES wf_player(uid) ON DELETE CASCADE,
    slot INTEGER NOT NULL CHECK(slot BETWEEN 0 AND 5), crop TEXT NOT NULL
        CHECK(crop IN ('carrot','tomato','wheat')),
    planted REAL NOT NULL, ready REAL NOT NULL, PRIMARY KEY(uid, slot)
);
CREATE TABLE IF NOT EXISTS wf_kitchen (
    uid INTEGER NOT NULL REFERENCES wf_player(uid) ON DELETE CASCADE,
    slot INTEGER NOT NULL CHECK(slot BETWEEN 0 AND 1), recipe TEXT NOT NULL
        CHECK(recipe IN ('salad','noodles','flatbread')),
    started REAL NOT NULL, ready REAL NOT NULL, PRIMARY KEY(uid, slot)
);
"""


def _day(now: float) -> int:
    # A fixed UTC boundary prevents changing the device clock to reset quotas.
    return int(now // 86400)


def _checked_int(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"无效{label}")
    return value


def _checked_key(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"无效{label}")
    return value


def _shape(data, required):
    if not isinstance(data, dict) or set(data) != set(required) | {"type", "revision"}:
        raise ValueError("操作参数有误，请刷新世界")


class FarmWorld:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript(SCHEMA)

    def _world(self):
        return self.conn.execute("SELECT * FROM wf_world WHERE id=1").fetchone()

    def _player(self, uid):
        return self.conn.execute("SELECT * FROM wf_player WHERE uid=?", (uid,)).fetchone()

    @staticmethod
    def _daily(player, now):
        # Backward system-clock correction must not reset the daily budget.
        if _day(now) <= player["day"]:
            return player["day"], player["used"], player["seed_today"]
        return _day(now), 0, DAILY_SEEDS

    @staticmethod
    def _duration(world, seconds):
        num, den, _ = PACES[world["pace"]]
        return seconds * num // den

    @staticmethod
    def _stock(row):
        return {crop: row[crop] for crop in CROPS}

    def _counts(self):
        counts = dict.fromkeys(ROLES, 0)
        for r in self.conn.execute("SELECT role,count(*) AS n FROM wf_player GROUP BY role"):
            counts[r["role"]] = r["n"]
        return counts

    @staticmethod
    def _level(served):
        for target, name, next_target in (
            (100, "丰收美食广场", None),
            (35, "繁忙餐厅街", 100),
            (10, "热闹的合作小馆", 35),
            (0, "初创小农庄", 10),
        ):
            if served >= target:
                return {"name": name, "start": target, "next": next_target}
        raise AssertionError("negative served")

    def _slots(self, table, kind, count, uid, now):
        # table/kind are only module constants, never client inputs.
        slots = [None] * count
        for row in self.conn.execute(f"SELECT * FROM {table} WHERE uid=? ORDER BY slot", (uid,)):
            slots[row["slot"]] = {
                kind: row[kind],
                "remaining": max(0, int(row["ready"] - now + 0.999)),
                "ready": now >= row["ready"],
            }
        return slots

    def view(self, uid: int, now: float) -> dict:
        world = self._world()
        player = self._player(uid)
        counts = self._counts()
        today = _day(now) <= world["day"]
        if player:
            _, used, personal = self._daily(player, now)
            revision, role = player["revision"], player["role"]
            own = {
                "used": used,
                "personal_seeds": personal if role == "farm" else None,
                "stock": self._stock(player),
                "harvested": player["harvested"], "delivered": player["delivered"],
                "served": player["served"],
                "plots": self._slots("wf_plot", "crop", PLOT_COUNT, uid, now)
                    if role == "farm" else [],
                "kitchen": self._slots("wf_kitchen", "recipe", KITCHEN_COUNT, uid, now)
                    if role == "restaurant" else [],
            }
        else:
            role, revision, own = None, 0, None
        return {
            "role": role, "revision": revision, "own": own,
            "shared": {
                "seeds": world["seeds"], "pantry": self._stock(world), "teams": counts,
                "planted": world["planted"], "harvested": world["harvested"],
                "delivered": world["delivered"], "cooked": world["cooked"],
                "served": world["served"], "level": self._level(world["served"]),
                "today_delivered": world["today_delivered"] if today else 0,
                "today_served": world["today_served"] if today else 0,
            },
            "crops": {k: {**v, "seconds": self._duration(world, v["seconds"])}
                      for k, v in CROPS.items()},
            "recipes": {k: {**v, "seconds": self._duration(world, v["seconds"])}
                        for k, v in RECIPES.items()},
            "daily_limit": world["daily_limit"], "pace": PACES[world["pace"]][2],
            "seed_cap": SEED_CAP, "pantry_cap": PANTRY_CAP, "inventory_cap": INVENTORY_CAP,
            "delivery_cap": DELIVERY_CAP, "daily_seed_grant": DAILY_SEEDS,
        }

    def tick(self, now: float) -> None:
        # Growth/cooking becomes ready from server timestamps, without polling
        # every user's storage. No work or goods awarded until a valid action.
        pass

    def action(self, uid: int, data: dict, now: float) -> str:
        _checked_int(uid, 1, 2**63 - 1, "玩家")
        if not isinstance(data, dict):
            raise ValueError("操作格式无效")
        op = data.get("type")
        if not isinstance(op, str):
            raise ValueError("操作格式无效")
        world = self._world()
        player = self._player(uid)
        revision = _checked_int(data.get("revision"), 0, COUNTER_CAP, "操作版本")
        if revision != (player["revision"] if player else 0):
            raise ValueError("操作已过期或已执行，请刷新")
        if op == "join":
            _shape(data, {"role"})
            if player:
                raise ValueError("你已经加入队伍")
            role = _checked_key(data["role"], ROLES, "队伍")
            if self.conn.execute("SELECT count(*) FROM wf_player").fetchone()[0] >= PLAYER_CAP:
                raise ValueError("本世界玩家名额已满")
            self.conn.execute(
                "INSERT INTO wf_player(uid,role,revision,day) VALUES(?,?,1,?)",
                (uid, role, _day(now)))
            return f"已加入{ROLES[role]}，欢迎共同经营！"
        if not player:
            raise ValueError("请先选择队伍")
        day, used, personal = self._daily(player, now)
        if used >= world["daily_limit"]:
            raise ValueError("今日操作次数已用完，UTC 零点恢复")
        expected_roles = {
            "plant": "farm", "harvest": "farm", "deliver": "farm",
            "cook": "restaurant", "serve": "restaurant",
        }
        if op not in expected_roles:
            raise ValueError("未知经营操作")
        if player["role"] != expected_roles[op]:
            raise ValueError("该操作属于另一支队伍")

        # Validate all preconditions before applying resource changes. All writes
        # live within the caller's transaction, including the revision bump.
        if op == "plant":
            _shape(data, {"slot", "crop"})
            slot = _checked_int(data["slot"], 0, PLOT_COUNT - 1, "农田")
            crop = _checked_key(data["crop"], CROPS, "作物")
            if self.conn.execute("SELECT 1 FROM wf_plot WHERE uid=? AND slot=?", (uid, slot)).fetchone():
                raise ValueError("这块农田已有作物")
            if personal == 0 and world["seeds"] < 1:
                raise ValueError("没有种子，请等待餐厅回补或每日种子恢复")
            if personal:
                personal -= 1
            else:
                self.conn.execute("UPDATE wf_world SET seeds=seeds-1 WHERE id=1")
            self.conn.execute("INSERT INTO wf_plot VALUES(?,?,?,?,?)",
                              (uid, slot, crop, now, now + self._duration(world, CROPS[crop]["seconds"])))
            self.conn.execute("UPDATE wf_world SET planted=min(?,planted+1) WHERE id=1",
                              (COUNTER_CAP,))
            notice = f"已种下{CROPS[crop]['label']}，成熟后收获"
        elif op == "harvest":
            _shape(data, {"slot"})
            slot = _checked_int(data["slot"], 0, PLOT_COUNT - 1, "农田")
            plot = self.conn.execute("SELECT * FROM wf_plot WHERE uid=? AND slot=?", (uid, slot)).fetchone()
            if not plot:
                raise ValueError("农田没有作物")
            if now < plot["ready"]:
                raise ValueError("作物尚未成熟")
            crop = plot["crop"]
            amount = CROPS[crop]["yield"]
            if player[crop] + amount > INVENTORY_CAP:
                raise ValueError("个人仓库空间不足，请先送货")
            self.conn.execute(f"UPDATE wf_player SET {crop}={crop}+?,harvested=min(?,harvested+?) WHERE uid=?",
                              (amount, COUNTER_CAP, amount, uid))
            self.conn.execute("DELETE FROM wf_plot WHERE uid=? AND slot=?", (uid, slot))
            self.conn.execute("UPDATE wf_world SET harvested=min(?,harvested+?) WHERE id=1",
                              (COUNTER_CAP, amount))
            notice = f"收获{amount}份{CROPS[crop]['label']}，已入个人仓库"
        elif op == "deliver":
            _shape(data, {"crop", "amount"})
            crop = _checked_key(data["crop"], CROPS, "作物")
            amount = _checked_int(data["amount"], 1, DELIVERY_CAP, "配送数量")
            if player[crop] < amount:
                raise ValueError("个人仓库货物不足")
            if world[crop] + amount > PANTRY_CAP:
                raise ValueError("餐厅仓库空间不足，请等待餐厅使用库存")
            self.conn.execute(f"UPDATE wf_player SET {crop}={crop}-?,delivered=min(?,delivered+?) WHERE uid=?",
                              (amount, COUNTER_CAP, amount, uid))
            self.conn.execute(f"UPDATE wf_world SET {crop}={crop}+?,delivered=min(?,delivered+?) WHERE id=1",
                              (amount, COUNTER_CAP, amount))
            self._today(now, "today_delivered", amount)
            notice = f"运输完成：{CROPS[crop]['label']} × {amount} 已进入餐厅共用仓库"
        elif op == "cook":
            _shape(data, {"slot", "recipe"})
            slot = _checked_int(data["slot"], 0, KITCHEN_COUNT - 1, "料理台")
            recipe = _checked_key(data["recipe"], RECIPES, "菜品")
            item = RECIPES[recipe]
            if self.conn.execute("SELECT 1 FROM wf_kitchen WHERE uid=? AND slot=?", (uid, slot)).fetchone():
                raise ValueError("此料理台正在工作")
            if any(world[crop] < amount for crop, amount in item["ingredients"].items()):
                raise ValueError("共用仓库食材不足，请等待农场队送货")
            for crop, amount in item["ingredients"].items():
                self.conn.execute(f"UPDATE wf_world SET {crop}={crop}-? WHERE id=1", (amount,))
            self.conn.execute("INSERT INTO wf_kitchen VALUES(?,?,?,?,?)",
                              (uid, slot, recipe, now, now + self._duration(world, item["seconds"])))
            self.conn.execute("UPDATE wf_world SET cooked=min(?,cooked+1) WHERE id=1", (COUNTER_CAP,))
            notice = f"开始烹饪{item['label']}，食材已扣除"
        else:  # serve
            _shape(data, {"slot"})
            slot = _checked_int(data["slot"], 0, KITCHEN_COUNT - 1, "料理台")
            job = self.conn.execute("SELECT * FROM wf_kitchen WHERE uid=? AND slot=?", (uid, slot)).fetchone()
            if not job:
                raise ValueError("料理台没有菜品")
            if now < job["ready"]:
                raise ValueError("菜品尚未完成")
            item = RECIPES[job["recipe"]]
            returned = min(item["seeds"], SEED_CAP - world["seeds"])
            self.conn.execute("DELETE FROM wf_kitchen WHERE uid=? AND slot=?", (uid, slot))
            self.conn.execute("UPDATE wf_player SET served=min(?,served+1) WHERE uid=?",
                              (COUNTER_CAP, uid))
            self.conn.execute("UPDATE wf_world SET seeds=seeds+?,served=min(?,served+1) WHERE id=1",
                              (returned, COUNTER_CAP))
            self._today(now, "today_served", 1)
            notice = f"{item['label']} 已出餐，合作种子 +{returned}"

        self.conn.execute("UPDATE wf_player SET revision=revision+1, day=?, used=?, seed_today=? WHERE uid=?",
                          (day, used + 1, personal, uid))
        return notice

    def _today(self, now, column, amount):
        # Only called with constant internal column names.
        self.conn.execute(
            "UPDATE wf_world SET today_delivered=0,today_served=0,day=? WHERE id=1 AND day<?",
            (_day(now), _day(now)))
        self.conn.execute(f"UPDATE wf_world SET {column}=min(?,{column}+?) WHERE id=1",
                          (COUNTER_CAP, amount))

    def admin_view(self, now: float) -> dict:
        world = self._world()
        counts = self._counts()
        return {
            "text": (
                "🌱 农场 + 餐厅合作世界\n"
                f"农场队 {counts['farm']} 人 · 餐厅队 {counts['restaurant']} 人\n"
                f"累计配送 {world['delivered']} 份 · 累计出餐 {world['served']} 道\n"
                f"生产节奏：{PACES[world['pace']][2]} · 每人每日 {world['daily_limit']} 次操作\n"
                f"共用种子 {world['seeds']}/{SEED_CAP} · 每位农民每日 {DAILY_SEEDS} 粒基础种子\n"
                f"餐厅仓库：{'、'.join(v['label']+' '+str(world[k])+'/'+str(PANTRY_CAP) for k,v in CROPS.items())}\n"
                "配置只影响后续种植/烹饪或每日额度，不删除玩家、仓库和现有生产任务。"
            ),
            "actions": [
                [f"pace_{k}", f"{'✅ ' if world['pace']==k else ''}生产速度：{v[2]}"]
                for k, v in PACES.items()
            ] + [
                [f"limit_{n}", f"{'✅ ' if world['daily_limit']==n else ''}每日额度：{n} 次"]
                for n in DAILY_LIMITS
            ],
        }

    def admin(self, key: str, now: float) -> str:
        if not isinstance(key, str):
            raise ValueError("无效经营配置")
        if key.startswith("pace_") and key[5:] in PACES:
            pace = key[5:]
            self.conn.execute("UPDATE wf_world SET pace=? WHERE id=1", (pace,))
            return f"生产速度已设置为{PACES[pace][2]}，现有任务成熟时间不变"
        if key in {f"limit_{n}" for n in DAILY_LIMITS}:
            limit = int(key[6:])
            self.conn.execute("UPDATE wf_world SET daily_limit=? WHERE id=1", (limit,))
            return f"每人每日操作上限已设为{limit}次"
        raise ValueError("无效经营配置")
