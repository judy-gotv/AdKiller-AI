"""SQLite ledger and exact-message fingerprints for the moderation workbench."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime

from .appeals import MAX_AGE

PENDING_TTL = 15 * 60
DUP_TTL = 12 * 3600
MAX_BATCH = 8
PAGE = 5


def now() -> int:
    return int(time.time())


def _ts(value) -> int:
    if isinstance(value, datetime):
        return int(value.timestamp())
    return int(value or 0)


def _sig(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def snapshot(msg):
    """Use exact visible content + embedded links + media identity, never a guessed match."""
    txt = getattr(msg, "text", None)
    caption = getattr(msg, "caption", None)
    ents = getattr(msg, "entities", None) or getattr(msg, "caption_entities", None) or ()
    hidden = [(e.offset, e.length, e.url) for e in ents if getattr(e, "url", None)]
    media_ids = []
    for kind in ("photo", "animation", "audio", "document", "video", "voice", "video_note", "sticker",
                 "contact", "location", "poll", "dice"):
        value = getattr(msg, kind, None)
        if not value:
            continue
        if kind == "photo":
            value = value[-1]
        media_ids.append((kind, getattr(value, "file_unique_id", None) or "present"))
    snap = _sig((txt or caption or "", hidden, media_ids))
    # Only exact primary text (or an exact message consisting of a link). No quoted,
    # forwarded or file/caption-based messages and no fuzzy similarity matching.
    duplicate = snap if (txt and not media_ids and (len(txt.strip()) >= 12 or hidden)
                         and not getattr(msg, "reply_to_message", None) and not getattr(msg, "forward_origin", None)
                         and not getattr(msg, "is_automatic_forward", False)) else None
    return snap, duplicate


def _preview(msg) -> str:
    txt = getattr(msg, "text", None) or getattr(msg, "caption", None) or "[非文字消息]"
    return " ".join(str(txt).split())[:240]


def _target(msg) -> int:
    if getattr(msg, "sender_chat", None):
        return int(msg.sender_chat.id)
    user = getattr(msg, "from_user", None)
    return int(user.id) if user and not getattr(user, "is_bot", False) else 0


class WorkbenchStore:
    def __init__(self, conn):
        self.conn = conn
        self._pruned = 0
        self.group_available = None
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS wb_queue (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, target INTEGER NOT NULL,
                snapshot TEXT NOT NULL, fingerprint TEXT, preview TEXT NOT NULL, reason TEXT NOT NULL,
                source TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'open', notified INTEGER NOT NULL DEFAULT 0,
                last_notice INTEGER NOT NULL DEFAULT 0, resolved_by INTEGER,
                PRIMARY KEY(chat_id, mid)
            );
            CREATE INDEX IF NOT EXISTS wb_queue_state ON wb_queue(chat_id, state, updated DESC);
            CREATE TABLE IF NOT EXISTS wb_reporters (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, reporter INTEGER NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(chat_id, mid, reporter)
            );
            CREATE INDEX IF NOT EXISTS wb_report_budget ON wb_reporters(chat_id, reporter, created);
            CREATE TABLE IF NOT EXISTS wb_seen (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, uid INTEGER NOT NULL,
                fingerprint TEXT, version INTEGER NOT NULL, posted INTEGER NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
                evidence_preview TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(chat_id, mid)
            );
            CREATE INDEX IF NOT EXISTS wb_seen_fingerprint ON wb_seen(chat_id, fingerprint, posted);
            CREATE TABLE IF NOT EXISTS wb_penalty (
                chat_id INTEGER NOT NULL, uid INTEGER NOT NULL, kind TEXT NOT NULL,
                expires INTEGER NOT NULL, reason TEXT NOT NULL, token TEXT NOT NULL, updated INTEGER NOT NULL,
                PRIMARY KEY(chat_id, uid, kind)
            );
            CREATE INDEX IF NOT EXISTS wb_penalty_uid ON wb_penalty(uid, updated DESC);
            CREATE TABLE IF NOT EXISTS wb_batches (
                token TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'preview', created INTEGER NOT NULL, expires INTEGER NOT NULL,
                proposer INTEGER NOT NULL, approver INTEGER, result TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS wb_batch_state ON wb_batches(chat_id, state, created DESC);
            CREATE TABLE IF NOT EXISTS wb_false_positives (
                chat_id INTEGER NOT NULL, log_id INTEGER NOT NULL, admin_id INTEGER NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(chat_id, log_id)
            );
        """)
        if "evidence_preview" not in {row[1] for row in conn.execute("PRAGMA table_info(wb_seen)")}:
            with conn:
                conn.execute("ALTER TABLE wb_seen ADD COLUMN evidence_preview TEXT NOT NULL DEFAULT ''")

    def prune(self, at: int):
        if at - self._pruned < 300:
            return
        self._pruned = at
        with self.conn:
            self.conn.execute("DELETE FROM wb_seen WHERE posted<?", (at - DUP_TTL,))
            self.conn.execute("DELETE FROM wb_queue WHERE updated<?", (at - MAX_AGE,))
            self.conn.execute("DELETE FROM wb_reporters WHERE created<?", (at - MAX_AGE,))
            self.conn.execute("DELETE FROM wb_batches WHERE created<?", (at - MAX_AGE,))
            self.conn.execute("DELETE FROM wb_penalty WHERE expires>0 AND expires<?", (at - MAX_AGE,))
            self.conn.execute("DELETE FROM wb_false_positives WHERE created<?", (at - MAX_AGE,))

    def queue_review(self, msg, trigger: str, reason: str):
        """Record a moderator-only candidate; the score has no authority to execute actions."""
        cid, mid, target = msg.chat.id, msg.message_id, _target(msg)
        if (not target or target == cid or (self.group_available and not self.group_available(cid))):
            return
        clip, fp = snapshot(msg)
        at = now()
        self.prune(at)
        with self.conn:
            self.conn.execute(
                """INSERT INTO wb_queue(chat_id,mid,target,snapshot,fingerprint,preview,reason,source,created,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,mid) DO NOTHING""",
                (cid, mid, target, clip, fp, _preview(msg), f"{trigger}：{reason}"[:300], "review", at, at),
            )

    def submit_report(self, msg, reporter: int, at: int) -> str:
        cid, mid, target = msg.chat.id, msg.message_id, _target(msg)
        if not target or target == cid or target == reporter:
            return "invalid"
        clip, fp = snapshot(msg)
        self.prune(at)
        with self.conn:
            row = self.get_queue(cid, mid)
            if row and (row["state"] != "open" or row["snapshot"] != clip):
                return "closed"
            existing = self.conn.execute(
                "SELECT 1 FROM wb_reporters WHERE chat_id=? AND mid=? AND reporter=?",
                (cid, mid, reporter),
            ).fetchone()
            if existing:
                return "duplicate"
            if self.conn.execute("SELECT COUNT(*) FROM wb_reporters WHERE chat_id=? AND reporter=? AND created>=?",
                                 (cid, reporter, at - 86400)).fetchone()[0] >= 5:
                return "limited"
            self.conn.execute(
                """INSERT INTO wb_queue(chat_id,mid,target,snapshot,fingerprint,preview,reason,source,created,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,mid)
                   DO UPDATE SET source='report'""",
                (cid, mid, target, clip, fp, _preview(msg), "成员举报", "report", at, at),
            )
            self.conn.execute("INSERT INTO wb_reporters VALUES(?,?,?,?)", (cid, mid, reporter, at))
            return "accepted"

    def get_queue(self, cid: int, mid: int):
        return self.conn.execute(
            """SELECT w.*, (SELECT COUNT(*) FROM wb_reporters r WHERE r.chat_id=w.chat_id AND r.mid=w.mid) AS reports
               FROM wb_queue w WHERE chat_id=? AND mid=?""", (cid, mid),
        ).fetchone()

    def get_reports(self, cid: int, offset: int = 0):
        return self.conn.execute(
            """SELECT * FROM wb_queue WHERE chat_id=? AND state='open' AND updated>=?
               ORDER BY updated DESC, mid DESC LIMIT ? OFFSET ?""", (cid, now() - MAX_AGE, PAGE + 1, offset),
        ).fetchall()

    def claim_notice(self, cid: int, mid: int, at: int) -> bool:
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_queue SET last_notice=? WHERE chat_id=? AND mid=? AND state='open'
                   AND notified=0 AND last_notice<?""", (at, cid, mid, at - 60),
            ).rowcount == 1

    def note_notice(self, cid: int, mid: int):
        with self.conn:
            self.conn.execute("UPDATE wb_queue SET notified=1 WHERE chat_id=? AND mid=?", (cid, mid))

    def transition(self, cid: int, mid: int, src: str, dst: str, admin: int, clip: str) -> bool:
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_queue SET state=?, updated=?, resolved_by=?
                   WHERE chat_id=? AND mid=? AND state=? AND snapshot=?""",
                (dst, now(), admin, cid, mid, src, clip),
            ).rowcount == 1

    def observe_message(self, msg, *, spam: bool = False, track: bool | None = None):
        cid, mid, uid = msg.chat.id, msg.message_id, _target(msg)
        if self.group_available and not self.group_available(cid):
            return
        at = now()
        self.prune(at)
        row = self.get_queue(cid, mid)
        if track is None:  # For guard engine hook, honor the same group opt-in as observer.
            track = bool(self.conn.execute(
                "SELECT 1 FROM moderation_options WHERE chat_id=? AND option='v22_dupes' AND enabled=1", (cid,)
            ).fetchone())
        if not track and not row:
            return
        clip, fp = snapshot(msg)
        version = _ts(getattr(msg, "edit_date", None) or getattr(msg, "date", None)) or at
        posted = _ts(getattr(msg, "date", None)) or at
        version = version * 2 + int(bool(getattr(msg, "edit_date", None)))
        if row and row["snapshot"] != clip and getattr(msg, "edit_date", None):
            self.transition(cid, mid, "open", "edited", 0, row["snapshot"])
        if not track or uid <= 0 or posted < at - DUP_TTL:
            return
        if not fp and not self.conn.execute("SELECT 1 FROM wb_seen WHERE chat_id=? AND mid=?", (cid, mid)).fetchone():
            return
        with self.conn:
            self.conn.execute(
                """INSERT INTO wb_seen(chat_id,mid,uid,fingerprint,version,posted,confirmed,evidence_preview)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id,mid) DO UPDATE SET
                     fingerprint=excluded.fingerprint, version=excluded.version,
                     confirmed=CASE WHEN wb_seen.fingerprint IS excluded.fingerprint
                                    THEN MAX(wb_seen.confirmed,excluded.confirmed) ELSE excluded.confirmed END,
                     evidence_preview=CASE WHEN excluded.confirmed=1 THEN excluded.evidence_preview
                                          WHEN wb_seen.fingerprint IS excluded.fingerprint
                                          THEN wb_seen.evidence_preview ELSE '' END
                   WHERE excluded.version>=wb_seen.version""",
                (cid, mid, uid, fp, version, posted, int(spam and bool(fp)), _preview(msg) if spam and fp else ""),
            )
            if mid % 31 == 0:
                self.conn.execute(
                    """DELETE FROM wb_seen WHERE chat_id=? AND mid IN
                       (SELECT mid FROM wb_seen WHERE chat_id=? ORDER BY posted DESC,mid DESC LIMIT -1 OFFSET 1500)""",
                    (cid, cid),
                )

    def confirm_snapshot(self, report):
        if not report["fingerprint"] or report["target"] <= 0:
            return
        with self.conn:
            self.conn.execute(
                """INSERT INTO wb_seen(chat_id,mid,uid,fingerprint,version,posted,confirmed,removed,evidence_preview)
                   VALUES(?,?,?,?,?,?,1,1,?) ON CONFLICT(chat_id,mid) DO UPDATE SET
                     confirmed=1,removed=1,evidence_preview=excluded.evidence_preview
                   WHERE wb_seen.fingerprint=excluded.fingerprint""",
                (report["chat_id"], report["mid"], report["target"], report["fingerprint"],
                 report["created"] * 2, report["created"], report["preview"]),
            )

    def duplicates(self, cid: int):
        return self.conn.execute(
            """SELECT a.fingerprint,COUNT(*) AS n, MIN(a.mid) AS mid FROM wb_seen a
               WHERE a.chat_id=? AND a.posted>=? AND a.removed=0 AND a.fingerprint IS NOT NULL
               AND EXISTS (SELECT 1 FROM wb_seen b WHERE b.chat_id=a.chat_id AND b.fingerprint=a.fingerprint
                   AND b.confirmed=1 AND b.posted>=?)
               GROUP BY a.fingerprint ORDER BY MAX(a.posted) DESC LIMIT 8""",
            (cid, now() - DUP_TTL, now() - DUP_TTL),
        ).fetchall()

    def recent_copies(self, cid: int, ref: int):
        source = self.conn.execute(
            "SELECT fingerprint FROM wb_seen WHERE chat_id=? AND mid=? AND posted>=?", (cid, ref, now() - DUP_TTL),
        ).fetchone()
        if not source or source[0] is None:
            return []
        return [dict(r) for r in self.conn.execute(
            """SELECT a.mid,a.uid,a.fingerprint,a.version FROM wb_seen a
               WHERE a.chat_id=? AND a.fingerprint=? AND a.removed=0 AND a.posted>=?
                 AND EXISTS (SELECT 1 FROM wb_seen b WHERE b.chat_id=a.chat_id AND b.fingerprint=a.fingerprint
                             AND b.confirmed=1 AND b.posted>=?)
               ORDER BY a.mid LIMIT ?""",
            (cid, source[0], now() - DUP_TTL, now() - DUP_TTL, MAX_BATCH),
        )]

    def confirmed_preview(self, cid: int, fingerprint: str) -> str:
        row = self.conn.execute(
            """SELECT evidence_preview FROM wb_seen WHERE chat_id=? AND fingerprint=? AND confirmed=1
                   AND posted>=? AND evidence_preview<>'' ORDER BY posted DESC LIMIT 1""",
            (cid, fingerprint, now() - DUP_TTL),
        ).fetchone()
        return row["evidence_preview"] if row else ""

    def match_copy(self, cid: int, item: dict) -> bool:
        return self.conn.execute(
            """SELECT 1 FROM wb_seen a WHERE a.chat_id=? AND a.mid=? AND a.uid=? AND a.fingerprint=?
               AND a.version=? AND a.posted>=? AND a.removed=0
               AND EXISTS (SELECT 1 FROM wb_seen b WHERE b.chat_id=a.chat_id AND b.fingerprint=a.fingerprint
                           AND b.confirmed=1 AND b.posted>=?)""",
            (cid, item["mid"], item["uid"], item["fingerprint"], item["version"], now() - DUP_TTL, now() - DUP_TTL),
        ).fetchone() is not None

    def clear_message(self, cid: int, mid: int):
        with self.conn:
            self.conn.execute("UPDATE wb_seen SET removed=1 WHERE chat_id=? AND mid=?", (cid, mid))

    def record_penalty(self, cid: int, uid: int, kind: str, expires: int, reason: str):
        if uid <= 0 or kind not in {"ban", "mute"}:
            return
        with self.conn:
            if kind == "ban":
                self.conn.execute("DELETE FROM wb_penalty WHERE chat_id=? AND uid=? AND kind='mute'", (cid, uid))
            self.conn.execute(
                """INSERT INTO wb_penalty VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id,uid,kind) DO UPDATE SET expires=excluded.expires,
                      reason=excluded.reason, token=excluded.token, updated=excluded.updated""",
                (cid, uid, kind, int(expires), reason[:160], secrets.token_hex(8), now()),
            )

    def penalty(self, cid: int, uid: int, kind: str):
        return self.conn.execute(
            "SELECT * FROM wb_penalty WHERE chat_id=? AND uid=? AND kind=?", (cid, uid, kind),
        ).fetchone()

    def clear_penalty(self, cid: int, uid: int, kind: str, token: str | None = None):
        with self.conn:
            self.conn.execute(
                "DELETE FROM wb_penalty WHERE chat_id=? AND uid=? AND kind=? AND (? IS NULL OR token=?)",
                (cid, uid, kind, token, token),
            )

    def own_status(self, uid: int):
        return self.conn.execute(
            """SELECT w.*,g.chat_title FROM wb_penalty w JOIN group_settings g ON g.chat_id=w.chat_id
               WHERE uid=? AND (expires=0 OR expires>?) ORDER BY updated DESC LIMIT 25""", (uid, now()),
        ).fetchall()

    def new_batch(self, cid: int, kind: str, payload, proposer: int):
        at = now()
        self.prune(at)
        token = secrets.token_hex(8)
        with self.conn:
            self.conn.execute(
                """INSERT INTO wb_batches(token,chat_id,kind,payload,created,expires,proposer)
                   VALUES(?,?,?,?,?,?,?)""",
                (token, cid, kind, json.dumps(payload), at, at + PENDING_TTL, proposer),
            )
        return self.batch(cid, token)

    def batch(self, cid: int, token: str):
        return self.conn.execute("SELECT * FROM wb_batches WHERE chat_id=? AND token=?", (cid, token)).fetchone()

    def active_batches(self, cid: int):
        return self.conn.execute(
            """SELECT * FROM wb_batches WHERE chat_id=? AND state<>'preview'
               ORDER BY created DESC, rowid DESC LIMIT 8""", (cid,),
        ).fetchall()

    def remove_batch_item(self, row, uid: int, expected_count: int, index: int) -> bool:
        payload = json.loads(row["payload"])
        minimum = 2 if row["kind"] in {"ban", "allow"} else 1
        if (row["kind"] == "reset" or len(payload) != expected_count or len(payload) <= minimum
                or not 0 <= index < len(payload)):
            return False
        payload.pop(index)
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_batches SET payload=? WHERE token=? AND proposer=? AND state='preview'
                   AND expires>? AND payload=?""",
                (json.dumps(payload), row["token"], uid, now(), row["payload"]),
            ).rowcount == 1

    def request_batch(self, row, uid: int):
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_batches SET state='pending' WHERE token=? AND proposer=? AND state='preview'
                                                        AND expires>?""", (row["token"], uid, now()),
            ).rowcount == 1

    def acquire_batch(self, row, uid: int):
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_batches SET state='executing',approver=? WHERE token=? AND proposer<>?
                      AND state='pending' AND expires>?""", (uid, row["token"], uid, now()),
            ).rowcount == 1

    def finish_batch(self, row, result: str, state: str):
        with self.conn:
            self.conn.execute(
                "UPDATE wb_batches SET state=?,result=? WHERE token=? AND state='executing'",
                (state, result[:1000], row["token"]),
            )

    def cancel_batch(self, row, uid: int):
        with self.conn:
            return self.conn.execute(
                """UPDATE wb_batches SET state='cancelled' WHERE token=? AND proposer=?
                   AND state IN ('preview','pending')""", (row["token"], uid),
            ).rowcount == 1

    def mark_false(self, cid: int, lid: int, uid: int):
        with self.conn:
            return self.conn.execute(
                """INSERT INTO wb_false_positives SELECT chat_id,id,?,? FROM action_logs WHERE chat_id=? AND id=?
                   ON CONFLICT(chat_id,log_id) DO NOTHING""", (uid, now(), cid, lid),
            ).rowcount == 1
