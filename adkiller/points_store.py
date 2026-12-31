"""Durable, group-scoped nonmonetary contribution points; no automatic chat rewards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import secrets
import sqlite3

DEFAULTS = {"enabled": False, "daily": 5, "zone": 480, "reward_mode": "fixed",
            "random_min": 1, "random_max": 10}
MAX_ACTIVE_TASKS = 40
MAX_PENDING_GROUP = 1000
MAX_PENDING_USER = 5


def parse_zone(value: str) -> int:
    if not re.fullmatch(r"[+-]\d{2}:\d{2}", value.strip()):
        raise ValueError("请输入明确 UTC 偏移，例如 +08:00。")
    value = value.strip()
    mins = int(value[1:3]) * 60 + int(value[4:6])
    if value[0] == "-":
        mins = -mins
    if int(value[4:6]) > 59 or not -720 <= mins <= 840:
        raise ValueError("UTC 偏移需为 -12:00 至 +14:00。")
    return mins


def zone_label(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def _local_day(stamp: int, zone: int) -> tuple[str, int, int]:
    dt = datetime.fromtimestamp(stamp, timezone(timedelta(minutes=zone)))
    midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.date().isoformat(), int(midnight.timestamp()), int((midnight + timedelta(days=1)).timestamp())


class PointsStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS ce_points_settings(
            chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
            daily INTEGER NOT NULL DEFAULT 5 CHECK(daily BETWEEN 1 AND 100),
            zone INTEGER NOT NULL DEFAULT 480 CHECK(zone BETWEEN -720 AND 840),
            reward_mode TEXT NOT NULL DEFAULT 'fixed' CHECK(reward_mode IN ('fixed','random')),
            random_min INTEGER NOT NULL DEFAULT 1 CHECK(random_min BETWEEN 1 AND 100),
            random_max INTEGER NOT NULL DEFAULT 10 CHECK(random_max BETWEEN 1 AND 100 AND random_max >= random_min)
        );
        CREATE TABLE IF NOT EXISTS ce_points_ledger(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('checkin','task')), source TEXT NOT NULL,
            amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 1000), created_at INTEGER NOT NULL,
            approved_by INTEGER, UNIQUE(chat_id, user_id, kind, source)
        );
        CREATE INDEX IF NOT EXISTS ce_points_ledger_user ON ce_points_ledger(chat_id, user_id, id);
        CREATE INDEX IF NOT EXISTS ce_points_ledger_scope ON ce_points_ledger(chat_id, id);
        CREATE TABLE IF NOT EXISTS ce_points_tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            title TEXT NOT NULL, details TEXT NOT NULL,
            award INTEGER NOT NULL CHECK(award BETWEEN 1 AND 1000),
            created_at INTEGER NOT NULL, created_by INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS ce_points_task_scope ON ce_points_tasks(chat_id,closed,id);
        CREATE TABLE IF NOT EXISTS ce_points_claims(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected')),
            created_at INTEGER NOT NULL, decided_at INTEGER, decided_by INTEGER,
            UNIQUE(chat_id, task_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS ce_points_claim_scope ON ce_points_claims(chat_id,state,id);
        CREATE INDEX IF NOT EXISTS ce_points_claim_user ON ce_points_claims(chat_id,user_id,state,id);
        CREATE TABLE IF NOT EXISTS ce_points_visibility(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, alias TEXT NOT NULL,
            PRIMARY KEY(chat_id,user_id), UNIQUE(chat_id,alias)
        );
        """)

        # Existing databases keep their fixed reward, zone, enablement and ledger.
        # Serialize additive migrations across connections.
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(ce_points_settings)")}
        additions = {
            "reward_mode": "TEXT NOT NULL DEFAULT 'fixed' CHECK(reward_mode IN ('fixed','random'))",
            "random_min": "INTEGER NOT NULL DEFAULT 1 CHECK(random_min BETWEEN 1 AND 100)",
            "random_max": "INTEGER NOT NULL DEFAULT 10 CHECK(random_max BETWEEN 1 AND 100 AND random_max >= random_min)",
        }
        if not additions.keys() <= columns:
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                columns = {r[1] for r in self.conn.execute("PRAGMA table_info(ce_points_settings)")}
                for name, definition in additions.items():
                    if name not in columns:
                        self.conn.execute(f"ALTER TABLE ce_points_settings ADD COLUMN {name} {definition}")

    def settings(self, chat: int) -> dict:
        r = self.conn.execute(
            "SELECT enabled,daily,zone,reward_mode,random_min,random_max FROM ce_points_settings WHERE chat_id=?",
            (chat,),
        ).fetchone()
        if not r:
            return dict(DEFAULTS)
        return dict(enabled=bool(r[0]), daily=r[1], zone=r[2], reward_mode=r[3],
                    random_min=r[4], random_max=r[5])

    def set(self, chat: int, key: str, value) -> None:
        if key == "enabled":
            if type(value) is not bool:
                raise ValueError("无效的开关状态。")
        elif key == "daily":
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError("签到积分需为 1–100。")
        elif key == "zone":
            if type(value) is not int or not -720 <= value <= 840:
                raise ValueError("时区无效。")
        else:
            raise ValueError("无效设置。")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO ce_points_settings(chat_id) VALUES(?)", (chat,))
            if key == "daily":
                self.conn.execute(
                    "UPDATE ce_points_settings SET daily=?,reward_mode='fixed' WHERE chat_id=?", (value, chat)
                )
            else:
                self.conn.execute(f"UPDATE ce_points_settings SET {key}=? WHERE chat_id=?", (value, chat))

    def set_random(self, chat: int, low: int, high: int) -> None:
        if type(low) is not int or type(high) is not int or not 1 <= low <= high <= 100:
            raise ValueError("随机签到范围需为 1–100 的整数，且最小值不大于最大值。")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO ce_points_settings(chat_id) VALUES(?)", (chat,))
            self.conn.execute(
                "UPDATE ce_points_settings SET reward_mode='random',random_min=?,random_max=? WHERE chat_id=?",
                (low, high, chat),
            )

    def balance(self, chat: int, user: int) -> int:
        return int(self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM ce_points_ledger WHERE chat_id=? AND user_id=?",
            (chat, user),
        ).fetchone()[0])

    def checkin(self, chat: int, user: int, now: int) -> tuple[str, int, int, str]:
        """Exactly once per local date; compare timestamps as well in case zone changes."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            settings = self.settings(chat)
            day, lower, upper = _local_day(now, settings["zone"])
            balance = self.balance(chat, user)
            if not settings["enabled"]:
                return "disabled", 0, balance, day
            already = self.conn.execute(
                "SELECT 1 FROM ce_points_ledger WHERE chat_id=? AND user_id=? AND kind='checkin' "
                "AND (source=? OR (created_at>=? AND created_at<?)) LIMIT 1",
                (chat, user, day, lower, upper),
            ).fetchone()
            if already:
                return "duplicate", 0, balance, day
            award = settings["daily"]
            if settings["reward_mode"] == "random":
                low, high = settings["random_min"], settings["random_max"]
                award = low + secrets.randbelow(high - low + 1)
            self.conn.execute(
                "INSERT INTO ce_points_ledger(chat_id,user_id,kind,source,amount,created_at) VALUES(?,?,'checkin',?,?,?)",
                (chat, user, day, award, now),
            )
            return "awarded", award, balance + award, day

    def history(self, chat: int, user: int, limit: int = 5):
        return self.conn.execute(
            "SELECT l.kind,l.amount,l.source,l.created_at,t.title FROM ce_points_ledger l "
            "LEFT JOIN ce_points_tasks t ON l.kind='task' AND l.chat_id=t.chat_id AND CAST(t.id AS TEXT)=l.source "
            "WHERE l.chat_id=? AND l.user_id=? ORDER BY l.id DESC LIMIT ?",
            (chat, user, min(10, max(1, limit))),
        ).fetchall()

    def recent(self, chat: int, limit: int = 8):
        return self.conn.execute(
            "SELECT * FROM ce_points_ledger WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat, min(20, max(1, limit))),
        ).fetchall()

    def tasks(self, chat: int, offset: int = 0, limit: int = 7):
        return self.conn.execute(
            "SELECT * FROM ce_points_tasks WHERE chat_id=? AND closed=0 ORDER BY id DESC LIMIT ? OFFSET ?",
            (chat, min(40, max(1, limit)), max(0, offset)),
        ).fetchall()

    def task(self, chat: int, task_id: int):
        return self.conn.execute("SELECT * FROM ce_points_tasks WHERE chat_id=? AND id=?", (chat, task_id)).fetchone()

    def add_task(self, chat: int, title: str, details: str, award: int, actor: int, now: int) -> int:
        if not 1 <= len(title.strip()) <= 60 or not 1 <= len(details.strip()) <= 500 or not 1 <= award <= 1000:
            raise ValueError("任务名称、要求或积分超出范围。")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            n = self.conn.execute(
                "SELECT COUNT(*) FROM ce_points_tasks WHERE chat_id=? AND closed=0", (chat,)
            ).fetchone()[0]
            if n >= MAX_ACTIVE_TASKS:
                raise ValueError("开放任务最多 40 项，请先关闭旧任务。")
            return self.conn.execute(
                "INSERT INTO ce_points_tasks(chat_id,title,details,award,created_by,created_at) VALUES(?,?,?,?,?,?)",
                (chat, title.strip(), details.strip(), award, actor, now),
            ).lastrowid

    def close_task(self, chat: int, task_id: int) -> bool:
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_points_tasks SET closed=1 WHERE chat_id=? AND id=? AND closed=0", (chat, task_id)
            ).rowcount == 1

    def request(self, chat: int, task_id: int, user: int, now: int) -> str:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self.settings(chat)["enabled"]:
                return "disabled"
            prior = self.conn.execute(
                "SELECT state FROM ce_points_claims WHERE chat_id=? AND task_id=? AND user_id=?", (chat, task_id, user)
            ).fetchone()
            if prior:
                return prior[0]
            task = self.task(chat, task_id)
            if not task or task["closed"]:
                return "closed"
            if self.pending_count(chat) >= MAX_PENDING_GROUP or self.conn.execute(
                "SELECT COUNT(*) FROM ce_points_claims WHERE chat_id=? AND user_id=? AND state='pending'", (chat, user)
            ).fetchone()[0] >= MAX_PENDING_USER:
                return "full"
            self.conn.execute(
                "INSERT INTO ce_points_claims(chat_id,task_id,user_id,state,created_at) VALUES(?,?,?,'pending',?)",
                (chat, task_id, user, now),
            )
            return "submitted"

    def pending_count(self, chat: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM ce_points_claims WHERE chat_id=? AND state='pending'", (chat,)
        ).fetchone()[0]

    def pending(self, chat: int, offset: int = 0, limit: int = 7):
        return self.conn.execute(
            "SELECT c.*,t.title,t.award,t.details FROM ce_points_claims c JOIN ce_points_tasks t "
            "ON t.id=c.task_id AND t.chat_id=c.chat_id WHERE c.chat_id=? AND c.state='pending' ORDER BY c.id LIMIT ? OFFSET ?",
            (chat, min(max(limit, 1), 40), max(0, offset)),
        ).fetchall()

    def claim(self, chat: int, claim_id: int):
        return self.conn.execute(
            "SELECT c.*,t.title,t.award,t.details FROM ce_points_claims c JOIN ce_points_tasks t "
            "ON t.id=c.task_id AND t.chat_id=c.chat_id WHERE c.chat_id=? AND c.id=?",
            (chat, claim_id),
        ).fetchone()

    def user_claims(self, chat: int, user: int, limit: int = 4):
        return self.conn.execute(
            "SELECT c.state,t.title,t.award FROM ce_points_claims c JOIN ce_points_tasks t "
            "ON t.id=c.task_id AND t.chat_id=c.chat_id WHERE c.chat_id=? AND c.user_id=? ORDER BY c.id DESC LIMIT ?",
            (chat, user, min(max(limit, 1), 10)),
        ).fetchall()

    def decide(self, chat: int, claim_id: int, actor: int, approve: bool, now: int) -> str:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self.settings(chat)["enabled"]:
                return "disabled"
            claim = self.claim(chat, claim_id)
            if not claim or claim["state"] != "pending":
                return "unavailable"
            if approve and actor == claim["user_id"]:
                return "self"
            state = "approved" if approve else "rejected"
            self.conn.execute(
                "UPDATE ce_points_claims SET state=?,decided_at=?,decided_by=? WHERE chat_id=? AND id=? AND state='pending'",
                (state, now, actor, chat, claim_id),
            )
            if approve:
                self.conn.execute(
                    "INSERT INTO ce_points_ledger(chat_id,user_id,kind,source,amount,created_at,approved_by) "
                    "VALUES(?,?,'task',?,?,?,?)",
                    (chat, claim["user_id"], str(claim["task_id"]), claim["award"], now, actor),
                )
            return state

    def alias(self, chat: int, user: int) -> str | None:
        row = self.conn.execute(
            "SELECT alias FROM ce_points_visibility WHERE chat_id=? AND user_id=?", (chat, user)
        ).fetchone()
        return str(row[0]) if row else None

    def opt_in(self, chat: int, user: int) -> str | None:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self.settings(chat)["enabled"]:
                return None
            alias = self.alias(chat, user)
            if alias:
                return alias
            # Random only; never derive the public alias from a user's ID/name.
            for _ in range(10):
                alias = secrets.token_hex(4).upper()
                try:
                    self.conn.execute(
                        "INSERT INTO ce_points_visibility(chat_id,user_id,alias) VALUES(?,?,?)", (chat, user, alias)
                    )
                    return alias
                except sqlite3.IntegrityError:
                    continue
            raise ValueError("暂时无法生成昵称，请稍后重试。")

    def opt_out(self, chat: int, user: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM ce_points_visibility WHERE chat_id=? AND user_id=?", (chat, user))

    def leaderboard(self, chat: int, limit: int = 5):
        # GROUP BY ONLY explicit public aliases; no id/name exposed in view.
        return self.conn.execute(
            "SELECT v.user_id,v.alias,SUM(l.amount) AS points FROM ce_points_visibility v JOIN ce_points_ledger l "
            "ON l.chat_id=v.chat_id AND l.user_id=v.user_id WHERE v.chat_id=? GROUP BY v.user_id,v.alias "
            "ORDER BY points DESC,v.alias LIMIT ?",
            (chat, min(max(1, limit), 10)),
        ).fetchall()

    def leave(self, chat: int, user: int, now: int) -> None:
        # Retain earned points and audit, but no ranking visibility or stale pending claims after departure.
        with self.conn:
            self.conn.execute("DELETE FROM ce_points_visibility WHERE chat_id=? AND user_id=?", (chat, user))
            self.conn.execute(
                "UPDATE ce_points_claims SET state='rejected',decided_at=? "
                "WHERE chat_id=? AND user_id=? AND state='pending'", (now, chat, user)
            )
