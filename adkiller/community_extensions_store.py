"""Group-scoped persistence for optional Telegram community features."""

from __future__ import annotations
from .group_migration import held_in_conn, unheld_sql

import hashlib
import json
import re
import secrets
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
        CREATE TABLE IF NOT EXISTS ce_attendance_config(
            event_id INTEGER PRIMARY KEY, opens_at INTEGER NOT NULL, closes_at INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS ce_attendance_entries(
            event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, signup_id INTEGER NOT NULL,
            code_digest TEXT NOT NULL DEFAULT '', issued_at INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('issued','revoked','checked')),
            checked_at INTEGER, checked_by INTEGER,
            PRIMARY KEY(event_id,user_id)
        );
        CREATE INDEX IF NOT EXISTS ce_attendance_history ON ce_attendance_entries(event_id,state,checked_at,user_id);
        CREATE INDEX IF NOT EXISTS ce_attendance_pending ON ce_attendance_entries(state,user_id) WHERE state='issued';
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
            if key == "events" and not value:
                self.conn.execute(
                    "UPDATE ce_attendance_entries SET state='revoked',code_digest='' WHERE state='issued' "
                    "AND event_id IN (SELECT id FROM ce_events WHERE chat_id=?)", (chat,),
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
            self.conn.execute(
                "UPDATE ce_attendance_entries SET state='revoked',code_digest='' WHERE user_id=? "
                "AND state='issued' AND event_id IN (SELECT id FROM ce_events WHERE chat_id=?)",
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
            changed = self.conn.execute(
                "UPDATE ce_events SET cancelled=1 WHERE id=? AND chat_id=? AND cancelled=0 AND starts_at>?",
                (id_, chat, now),
            ).rowcount == 1
            if changed:
                self.conn.execute(
                    "UPDATE ce_attendance_entries SET state='revoked',code_digest='' WHERE event_id=? AND state='issued'",
                    (id_,),
                )
            return changed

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
                    self.conn.execute(
                        "UPDATE ce_attendance_entries SET state='revoked',code_digest='' "
                        "WHERE event_id=? AND user_id=? AND state='issued'", (item, user),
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

    # Event attendance: code digests bind the recipient, exact RSVP and original group.
    # Raw random codes are delivered only in a member's Bot DM, never stored.
    @staticmethod
    def _attendance_digest(chat: int, item: int, user: int, signup: int, code: str) -> str:
        return hashlib.sha256(f"{chat}:{item}:{user}:{signup}:{code.lower()}".encode("ascii")).hexdigest()

    def attendance(self, chat: int, item: int):
        return self.conn.execute(
            "SELECT a.*,e.title,e.timezone,e.starts_at,e.cancelled FROM ce_attendance_config a "
            "JOIN ce_events e ON e.id=a.event_id WHERE e.chat_id=? AND e.id=?",
            (chat, item),
        ).fetchone()

    def attendance_events(self, chat: int, now: int, *, admin=False, offset=0):
        where = "" if admin else " AND a.enabled=1 AND e.cancelled=0 AND a.closes_at>?"
        return self.conn.execute(
            "SELECT e.*,a.enabled AS attendance_enabled,a.opens_at,a.closes_at "
            "FROM ce_attendance_config a JOIN ce_events e ON e.id=a.event_id "
            "WHERE e.chat_id=?" + where + " ORDER BY e.starts_at " + ("DESC" if admin else "ASC")
            + ",e.id LIMIT 7 OFFSET ?",
            (chat, offset) if admin else (chat, now, offset),
        ).fetchall()

    def setup_attendance(self, chat: int, item: int, before: int, after: int, now: int) -> None:
        if not (0 <= before <= 120 and 1 <= after <= 1440):
            raise ValueError("活动前 0–120 分钟、活动后 1–1440 分钟。")
        with self.conn:
            ev = self.event(chat, item)
            if held_in_conn(self.conn, chat) or not ev or ev["cancelled"] or ev["starts_at"] <= now:
                raise ValueError("活动已开始、取消或不可用，不能设置核销。")
            current = self.attendance(chat, item)
            # Once a configured window has opened, do not move its boundaries or
            # reopen it (including after disable). The event and prior checks survive.
            if current and current["opens_at"] <= now:
                raise ValueError("原核销窗口已开始，不可修改或重新开启；仍可查看记录。")
            opens, closes = ev["starts_at"] - before * 60, ev["starts_at"] + after * 60
            self.conn.execute(
                "INSERT INTO ce_attendance_config(event_id,opens_at,closes_at,enabled) VALUES(?,?,?,1) "
                "ON CONFLICT(event_id) DO UPDATE SET opens_at=excluded.opens_at,closes_at=excluded.closes_at,enabled=1",
                (item, opens, closes),
            )

    def disable_attendance(self, chat: int, item: int) -> bool:
        with self.conn:
            if held_in_conn(self.conn, chat) or not self.event(chat, item):
                return False
            changed = self.conn.execute(
                "UPDATE ce_attendance_config SET enabled=0 WHERE event_id=? AND enabled=1", (item,)
            ).rowcount == 1
            if changed:
                self.conn.execute(
                    "UPDATE ce_attendance_entries SET state='revoked',code_digest='' WHERE event_id=? AND state='issued'",
                    (item,),
                )
            return changed

    def attendance_open(self, chat: int, item: int, now: int):
        if held_in_conn(self.conn, chat) or not self.settings(chat)["events"]:
            return None
        cfg = self.attendance(chat, item)
        return cfg if cfg and cfg["enabled"] and not cfg["cancelled"] and cfg["opens_at"] <= now < cfg["closes_at"] else None

    def attendance_entry(self, item: int, user: int):
        return self.conn.execute(
            "SELECT * FROM ce_attendance_entries WHERE event_id=? AND user_id=?", (item, user),
        ).fetchone()

    def attendance_counts(self, item: int) -> dict:
        return dict(self.conn.execute(
            "SELECT state,COUNT(*) FROM ce_attendance_entries WHERE event_id=? GROUP BY state", (item,),
        ).fetchall())

    def expire_attendance(self, now: int):
        with self.conn:
            # Expired codes are invalid regardless of this cleanup; the worker
            # also erases their digests, preserving confirmed attendance.
            self.conn.execute(
                "UPDATE ce_attendance_entries SET state='revoked',code_digest='' "
                "WHERE state='issued' AND EXISTS "
                "(SELECT 1 FROM ce_attendance_config a JOIN ce_events e ON e.id=a.event_id "
                "WHERE a.event_id=ce_attendance_entries.event_id AND (a.closes_at<=? OR a.enabled=0 OR e.cancelled=1)"
                + unheld_sql(self.conn, "e.chat_id") + ")", (now,),
            )

    def attendance_history(self, chat: int, item: int, offset=0):
        return self.conn.execute(
            "SELECT a.user_id,a.checked_at,a.checked_by FROM ce_attendance_entries a JOIN ce_events e "
            "ON e.id=a.event_id WHERE e.chat_id=? AND e.id=? AND a.state='checked' "
            "ORDER BY a.checked_at DESC,a.user_id LIMIT 7 OFFSET ?", (chat, item, offset),
        ).fetchall()

    def issue_attendance(self, chat: int, item: int, user: int, now: int):
        # Requests and callbacks may execute concurrently; all checks + digest
        # rotation happen synchronously in one transaction.
        if self.conn.in_transaction:
            return "busy", None
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            cfg = self.attendance_open(chat, item, now)
            if not cfg:
                return "closed", None
            old = self.attendance_entry(item, user)
            if old and old["state"] == "checked":
                return "checked", None
            rsvp = self.event_user(item, user)
            if not rsvp or rsvp["state"] != "going":
                return "ineligible", None
            if old and old["state"] == "issued" and now - old["issued_at"] < 30:
                return "cooldown", None
            code = secrets.token_hex(12).upper()
            digest = self._attendance_digest(chat, item, user, rsvp["id"], code)
            self.conn.execute(
                "INSERT INTO ce_attendance_entries(event_id,user_id,signup_id,code_digest,issued_at,state) "
                "VALUES(?,?,?,?,?,'issued') ON CONFLICT(event_id,user_id) DO UPDATE SET "
                "signup_id=excluded.signup_id, code_digest=excluded.code_digest, "
                "issued_at=excluded.issued_at,state='issued' WHERE ce_attendance_entries.state!='checked'",
                (item, user, rsvp["id"], digest, now),
            )
            return "issued", code

    def revoke_attendance(self, chat: int, item: int, user: int, *, expected_digest=None) -> bool:
        """Revoke an outstanding code, without altering confirmed attendance."""
        if held_in_conn(self.conn, chat) or not self.event(chat, item):
            return False
        with self.conn:
            where = " AND code_digest=?" if expected_digest is not None else ""
            args = (item, user, expected_digest) if expected_digest is not None else (item, user)
            return self.conn.execute(
                "UPDATE ce_attendance_entries SET state='revoked',code_digest='' "
                "WHERE event_id=? AND user_id=? AND state='issued'" + where, args,
            ).rowcount == 1

    def redeem_attendance(self, chat: int, item: int, user: int, code: str, admin: int, now: int):
        """Single-use atomic consume after the handler's live member/admin checks."""
        if not re.fullmatch(r"[A-Fa-f0-9]{24}", code):
            return "invalid"
        if self.conn.in_transaction:
            return "busy"
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            cfg = self.attendance_open(chat, item, now)
            if not cfg:
                return "closed"
            prev = self.attendance_entry(item, user)
            if prev and prev["state"] == "checked":
                return "checked"
            rsvp = self.event_user(item, user)
            if not rsvp or rsvp["state"] != "going" or not prev or prev["signup_id"] != rsvp["id"]:
                return "invalid"
            digest = self._attendance_digest(chat, item, user, rsvp["id"], code)
            changed = self.conn.execute(
                "UPDATE ce_attendance_entries SET state='checked',code_digest='',checked_by=?,checked_at=? "
                "WHERE event_id=? AND user_id=? AND signup_id=? AND state='issued' AND code_digest=?",
                (admin, now, item, user, rsvp["id"], digest),
            ).rowcount
            return "ok" if changed == 1 else "invalid"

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
