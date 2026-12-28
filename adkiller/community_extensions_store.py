"""Group-scoped persistence for optional Telegram community features."""

from __future__ import annotations
from .group_migration import unheld_sql

import json
import sqlite3

SETTINGS = {
    "resources": False, "onboarding": False, "events": False,
    "announcements": False, "badges": False, "transparency": False, "welcome": False,
    "ack": False, "links": False, "welcome_title": "", "welcome_body": "",
    "welcome_photo": "", "welcome_palette": "blue", "welcome_buttons": True,
    "welcome_rules": True, "welcome_faq": True, "welcome_contact": True,
    "transparency_contact": "", "onboarding_rules": "",
}


class ExtensionStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS ce_settings(
            chat_id INTEGER PRIMARY KEY, config TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ce_resources(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            category TEXT NOT NULL, label TEXT NOT NULL, content TEXT NOT NULL,
            keyword TEXT NOT NULL, cooldown INTEGER NOT NULL, fired_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS ce_resource_scope ON ce_resources(chat_id, id);
        CREATE UNIQUE INDEX IF NOT EXISTS ce_resource_keyword
            ON ce_resources(chat_id, keyword) WHERE keyword != '';
        CREATE TABLE IF NOT EXISTS ce_onboarding(
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            joined_at INTEGER NOT NULL, accepted_at INTEGER, PRIMARY KEY(chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS ce_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            title TEXT NOT NULL, details TEXT NOT NULL, starts_at INTEGER NOT NULL,
            timezone TEXT NOT NULL, capacity INTEGER NOT NULL, wait_seconds INTEGER NOT NULL,
            remind_seconds INTEGER NOT NULL, created_by INTEGER NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS ce_event_scope ON ce_events(chat_id, starts_at);
        CREATE TABLE IF NOT EXISTS ce_event_users(
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            state TEXT NOT NULL, until_at INTEGER, reminded INTEGER NOT NULL DEFAULT 0,
            UNIQUE(event_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS ce_event_queue ON ce_event_users(event_id, state, id);
        CREATE TABLE IF NOT EXISTS ce_notices(
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL,
            attendee_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            kind TEXT NOT NULL, deadline INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
            UNIQUE(attendee_id, kind)
        );
        CREATE INDEX IF NOT EXISTS ce_notice_due ON ce_notices(state, id);
        CREATE TABLE IF NOT EXISTS ce_announcements(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, thread_id INTEGER,
            content TEXT NOT NULL, send_at INTEGER NOT NULL, deadline INTEGER NOT NULL,
            unpin_at INTEGER NOT NULL, timezone TEXT NOT NULL, created_by INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', message_id INTEGER,
            pinned INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS ce_announcement_scope ON ce_announcements(chat_id, id);
        CREATE INDEX IF NOT EXISTS ce_announcement_due ON ce_announcements(state, send_at);
        CREATE TABLE IF NOT EXISTS ce_badges(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            label TEXT NOT NULL, reason TEXT NOT NULL, given_by INTEGER NOT NULL, created_at INTEGER NOT NULL,
            UNIQUE(chat_id, user_id, label)
        );
        CREATE INDEX IF NOT EXISTS ce_badge_scope ON ce_badges(chat_id, id);
        """)

    def settings(self, chat: int) -> dict:
        row = self.conn.execute("SELECT config FROM ce_settings WHERE chat_id=?", (chat,)).fetchone()
        return {**SETTINGS, **(json.loads(row[0]) if row else {})}

    def set(self, chat: int, key: str, value) -> None:
        if key not in SETTINGS:
            raise ValueError("unknown setting")
        with self.conn:
            values = self.settings(chat)
            values[key] = value
            self.conn.execute(
                "INSERT INTO ce_settings(chat_id,config) VALUES (?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET config=excluded.config",
                (chat, json.dumps(values, ensure_ascii=False)),
            )

    def resources(self, chat: int):
        return self.conn.execute("SELECT * FROM ce_resources WHERE chat_id=? ORDER BY category,id", (chat,)).fetchall()

    def add_resource(self, chat: int, category: str, label: str, content: str, keyword: str, cooldown: int):
        with self.conn:
            if len(self.resources(chat)) >= 36:
                raise ValueError("每群最多 36 项资料，请先删除旧条目。")
            try:
                cur = self.conn.execute(
                    "INSERT INTO ce_resources(chat_id,category,label,content,keyword,cooldown) VALUES (?,?,?,?,?,?)",
                    (chat, category, label, content, keyword, cooldown),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("这个自动回复关键词已存在。") from exc
            return cur.lastrowid

    def save_resource(self, chat: int, item: int, category: str, label: str, content: str, keyword: str, cooldown: int):
        with self.conn:
            try:
                cur = self.conn.execute(
                    "UPDATE ce_resources SET category=?,label=?,content=?,keyword=?,cooldown=?,fired_at=NULL "
                    "WHERE chat_id=? AND id=?",
                    (category, label, content, keyword, cooldown, chat, item),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("这个自动回复关键词已存在。") from exc
            return cur.rowcount == 1

    def claim_keyword(self, chat: int, item: int, now: int) -> bool:
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_resources SET fired_at=? WHERE chat_id=? AND id=? "
                "AND keyword != '' AND (fired_at IS NULL OR fired_at+cooldown<=?)",
                (now, chat, item, now),
            ).rowcount == 1

    def joined(self, chat: int, user: int, now: int, *, needs_ack=True) -> bool:
        with self.conn:
            return self.conn.execute(
                "INSERT OR IGNORE INTO ce_onboarding(chat_id,user_id,joined_at,accepted_at) VALUES (?,?,?,?)",
                (chat, user, now, None if needs_ack else now),
            ).rowcount == 1

    def leave(self, chat: int, user: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM ce_onboarding WHERE chat_id=? AND user_id=?", (chat, user))
            self.conn.execute(
                "UPDATE ce_event_users SET state='cancelled',until_at=NULL WHERE user_id=? "
                "AND state IN ('going','waiting','offered') AND event_id IN "
                "(SELECT id FROM ce_events WHERE chat_id=?)",
                (user, chat),
            )

    def accepts(self, chat: int, user: int) -> bool:
        row = self.conn.execute(
            "SELECT accepted_at FROM ce_onboarding WHERE chat_id=? AND user_id=?", (chat, user)
        ).fetchone()
        return row is None or row[0] is not None

    def accept(self, chat: int, user: int, now: int) -> bool:
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_onboarding SET accepted_at=? WHERE chat_id=? AND user_id=? AND accepted_at IS NULL",
                (now, chat, user),
            ).rowcount == 1

    def events(self, chat: int, now: int):
        return self.conn.execute(
            "SELECT * FROM ce_events WHERE chat_id=? AND starts_at>? AND cancelled=0 ORDER BY starts_at,id LIMIT 40",
            (chat, now),
        ).fetchall()

    def event(self, chat: int, item: int):
        return self.conn.execute("SELECT * FROM ce_events WHERE chat_id=? AND id=?", (chat, item)).fetchone()

    def add_event(self, chat: int, title: str, details: str, starts: int, zone: str,
                  capacity: int, wait_seconds: int, remind_seconds: int, author: int, now: int) -> int:
        with self.conn:
            if len(self.events(chat, now)) >= 40:
                raise ValueError("本群最多 40 个待开始活动。")
            cur = self.conn.execute(
                "INSERT INTO ce_events(chat_id,title,details,starts_at,timezone,capacity,wait_seconds,"
                "remind_seconds,created_by) VALUES (?,?,?,?,?,?,?,?,?)",
                (chat, title, details, starts, zone, capacity, wait_seconds, remind_seconds, author),
            )
            return cur.lastrowid

    def cancel_event(self, chat: int, id_: int, now: int) -> bool:
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_events SET cancelled=1 WHERE id=? AND chat_id=? AND cancelled=0 AND starts_at>?",
                (id_, chat, now),
            ).rowcount == 1

    def counts(self, item: int) -> dict[str, int]:
        return dict(self.conn.execute(
            "SELECT state, COUNT(*) FROM ce_event_users WHERE event_id=? GROUP BY state", (item,)
        ).fetchall())

    def event_user(self, item: int, user: int):
        return self.conn.execute(
            "SELECT * FROM ce_event_users WHERE event_id=? AND user_id=?", (item, user),
        ).fetchone()

    def _advance_queue(self, ev, now: int) -> None:
        item = ev["id"]
        if ev["cancelled"] or ev["starts_at"] <= now:
            return
        self.conn.execute(
            "UPDATE ce_event_users SET state='expired',until_at=NULL WHERE event_id=? "
            "AND state='offered' AND until_at<=?", (item, now),
        )
        counts = self.counts(item)
        vacancies = ev["capacity"] - counts.get("going", 0) - counts.get("offered", 0)
        if vacancies <= 0:
            return
        queue = self.conn.execute(
            "SELECT * FROM ce_event_users WHERE event_id=? AND state='waiting' ORDER BY id LIMIT ?",
            (item, vacancies),
        )
        for row in queue.fetchall():
            deadline = min(now + ev["wait_seconds"], ev["starts_at"])
            self.conn.execute(
                "UPDATE ce_event_users SET state='offered',until_at=? WHERE id=?", (deadline, row["id"]),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO ce_notices(event_id,attendee_id,user_id,kind,deadline) "
                "VALUES (?,?,?,'offer',?)", (item, row["id"], row["user_id"], deadline),
            )

    def rsvp(self, chat: int, item: int, user: int, action: str, now: int) -> str:
        with self.conn:
            ev = self.event(chat, item)
            if ev is None or ev["cancelled"] or ev["starts_at"] <= now:
                return "closed"
            self._advance_queue(ev, now)
            entry = self.event_user(item, user)
            if action == "cancel":
                if entry:
                    self.conn.execute(
                        "UPDATE ce_event_users SET state='cancelled',until_at=NULL WHERE id=?", (entry["id"],),
                    )
                    self._advance_queue(ev, now)
                return "cancelled"
            if action == "accept":
                if entry and entry["state"] == "offered":
                    self.conn.execute(
                        "UPDATE ce_event_users SET state='going',until_at=NULL WHERE id=?", (entry["id"],),
                    )
                    return "going"
                return entry["state"] if entry else "closed"
            if action != "join":
                raise ValueError("unknown action")
            if entry and entry["state"] in ("going", "waiting", "offered"):
                return entry["state"]
            counts = self.counts(item)
            next_state = "waiting" if counts.get("going", 0) + counts.get("offered", 0) >= ev["capacity"] else "going"
            if next_state == "waiting" and counts.get("waiting", 0) >= 300:
                return "full"
            if entry:
                self.conn.execute("DELETE FROM ce_event_users WHERE id=?", (entry["id"],))
            self.conn.execute(
                "INSERT INTO ce_event_users(event_id,user_id,state) VALUES (?,?,?)", (item, user, next_state),
            )
            return next_state

    def active_events(self, now: int):
        return self.conn.execute(
            "SELECT * FROM ce_events WHERE cancelled=0 AND starts_at>? AND EXISTS "
            "(SELECT 1 FROM ce_event_users WHERE event_id=ce_events.id AND state IN ('waiting','offered','going')) "
            "ORDER BY starts_at,id", (now,),
        ).fetchall()

    def prepare_notices(self, ev, now: int) -> None:
        with self.conn:
            self._advance_queue(ev, now)
            if not ev["remind_seconds"] or ev["starts_at"] - ev["remind_seconds"] > now:
                return
            self.conn.execute(
                "INSERT OR IGNORE INTO ce_notices(event_id,attendee_id,user_id,kind,deadline) "
                "SELECT event_id,id,user_id,'reminder',? FROM ce_event_users "
                "WHERE event_id=? AND state='going' AND reminded=0",
                (ev["starts_at"], ev["id"]),
            )
            self.conn.execute(
                "UPDATE ce_event_users SET reminded=1 WHERE event_id=? AND state='going'", (ev["id"],),
            )

    def notices(self, now: int):
        with self.conn:
            self.conn.execute("UPDATE ce_notices SET state='expired' WHERE state='queued' AND deadline<=?", (now,))
            self.conn.execute("UPDATE ce_notices SET state='unknown' WHERE state='sending' AND deadline<=?", (now,))
        return self.conn.execute(
            "SELECT n.*,e.chat_id,e.title,e.starts_at,e.timezone,e.cancelled,u.state AS user_state "
            "FROM ce_notices n JOIN ce_events e ON n.event_id=e.id "
            "LEFT JOIN ce_event_users u ON n.attendee_id=u.id "
            "WHERE n.state='queued' AND deadline>?" + unheld_sql(self.conn, "e.chat_id")
            + " ORDER BY n.id LIMIT 25", (now,),
        ).fetchall()

    def notice_state(self, notice: int, state: str, expected: str = "queued") -> bool:
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_notices SET state=? WHERE id=? AND state=?", (state, notice, expected),
            ).rowcount == 1

    def add_announcement(self, chat: int, thread_id, text: str, send_at: int, deadline: int,
                         unpin_at: int, timezone: str, author: int):
        with self.conn:
            queued = self.conn.execute(
                "SELECT COUNT(*) FROM ce_announcements WHERE chat_id=? AND state='queued'", (chat,),
            ).fetchone()[0]
            if queued >= 30:
                raise ValueError("本群最多安排 30 条待发公告。")
            return self.conn.execute(
                "INSERT INTO ce_announcements(chat_id,thread_id,content,send_at,deadline,unpin_at,timezone,created_by) "
                "VALUES (?,?,?,?,?,?,?,?)", (chat, thread_id, text, send_at, deadline, unpin_at, timezone, author),
            ).lastrowid

    def announcements(self, chat: int):
        return self.conn.execute(
            "SELECT * FROM ce_announcements WHERE chat_id=? ORDER BY (state='queued') DESC,id DESC LIMIT 40",
            (chat,),
        ).fetchall()

    def cancel_announcement(self, chat: int, id_: int):
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_announcements SET state='cancelled' WHERE chat_id=? AND id=? AND state='queued'",
                (chat, id_),
            ).rowcount == 1

    def due_announcements(self, now: int):
        with self.conn:
            self.conn.execute(
                "UPDATE ce_announcements SET state='expired' WHERE state='queued' AND deadline<=?",
                (now,),
            )
            self.conn.execute(
                "UPDATE ce_announcements SET state='unknown' WHERE state='sending' AND deadline<=?",
                (now,),
            )
        return self.conn.execute(
            "SELECT * FROM ce_announcements WHERE state='queued' AND send_at<=? AND deadline>? "
            + unheld_sql(self.conn, "ce_announcements.chat_id") + " ORDER BY send_at,id LIMIT 20", (now, now),
        ).fetchall()

    def announcement_state(self, id_: int, state: str, expected: str, message_id=None):
        with self.conn:
            return self.conn.execute(
                "UPDATE ce_announcements SET state=?,message_id=COALESCE(?,message_id) WHERE id=? AND state=?",
                (state, message_id, id_, expected),
            ).rowcount == 1

    def due_unpins(self, now: int):
        return self.conn.execute(
            "SELECT * FROM ce_announcements WHERE pinned=1 AND unpin_at>0 AND unpin_at<=?"
            + unheld_sql(self.conn, "ce_announcements.chat_id") + " LIMIT 20", (now,),
        ).fetchall()

    def set_pin_result(self, id_: int, value: int):
        with self.conn:
            self.conn.execute("UPDATE ce_announcements SET pinned=? WHERE id=?", (value, id_))

    def badges(self, chat: int, user=None):
        if user is not None:
            return self.conn.execute(
                "SELECT * FROM ce_badges WHERE chat_id=? AND user_id=? ORDER BY id DESC LIMIT 20", (chat, user),
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM ce_badges WHERE chat_id=? ORDER BY id DESC LIMIT 100", (chat,),
        ).fetchall()

    def award(self, chat: int, user: int, label: str, reason: str, author: int, now: int) -> bool:
        with self.conn:
            if self.conn.execute("SELECT COUNT(*) FROM ce_badges WHERE chat_id=?", (chat,)).fetchone()[0] >= 100:
                raise ValueError("本群已颁发 100 枚徽章，请先清理旧徽章。")
            return self.conn.execute(
                "INSERT OR IGNORE INTO ce_badges(chat_id,user_id,label,reason,given_by,created_at) VALUES(?,?,?,?,?,?)",
                (chat, user, label, reason, author, now),
            ).rowcount == 1

    def remove(self, chat: int, table: str, item: int) -> bool:
        if table == "resources":
            query = "DELETE FROM ce_resources WHERE chat_id=? AND id=?"
        elif table == "badges":
            query = "DELETE FROM ce_badges WHERE chat_id=? AND id=?"
        else:
            raise ValueError("unknown table")
        with self.conn:
            return self.conn.execute(query, (chat, item)).rowcount == 1
