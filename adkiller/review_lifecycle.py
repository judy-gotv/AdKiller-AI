"""Persistent membership epochs and the latest Telegram message revision.

No message bodies are persisted. Auto-review is bound to what Telegram actually
delivered; a newer edit, member-session transition, expired/evicted observation,
or duplicate update invalidates old work. This is not a Telegram CAS operation:
an edit not delivered to the bot cannot be observed, and already sent mutation
requests cannot be withdrawn.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass

from telegram.constants import ChatMemberStatus


REVIEW_RETENTION = 7 * 86400
MAX_REVISIONS = 100_000


def timestamp(value) -> float | None:
    try:
        return float(value.timestamp())
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def actor_of(msg):
    return getattr(msg, "sender_chat", None) or getattr(msg, "from_user", None)


def fingerprint(msg) -> str | None:
    """Digest an exact Telegram observation, not an inferred text match."""
    if not callable(getattr(msg, "to_dict", None)):
        return None
    try:
        blob = json.dumps(msg.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ReviewToken:
    chat_id: int
    message_id: int
    actor_id: int
    revision: str
    session_generation: int


@dataclass(frozen=True)
class ReviewObservation:
    kind: str
    chat_id: int
    object_id: int
    accepted: bool
    token: ReviewToken | None = None
    event_at: float = 0.0
    event_id: int = -1


class ReviewSuperseded(RuntimeError):
    """The current automatic moderation observation is no longer valid."""


class ReviewLifecycle:
    def __init__(self, conn):
        self.conn = conn
        self._prune_at = 0.0
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS review_session_history (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                generation INTEGER NOT NULL, session_clean_count INTEGER NOT NULL,
                first_message_id INTEGER, first_review_status TEXT,
                first_review_revision TEXT NOT NULL DEFAULT '',
                started_at REAL NOT NULL, ended_at REAL NOT NULL,
                PRIMARY KEY(chat_id,user_id,generation)
            );
            CREATE TABLE IF NOT EXISTS review_message_revision (
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL, posted_at REAL NOT NULL,
                original_update_id INTEGER NOT NULL, edited INTEGER NOT NULL,
                edit_at REAL NOT NULL, update_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
                session_generation INTEGER NOT NULL, observed_at REAL NOT NULL,
                membership_state TEXT NOT NULL DEFAULT '',
                credited INTEGER NOT NULL DEFAULT 0, invalidated INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,message_id)
            );
            CREATE INDEX IF NOT EXISTS review_revision_time ON review_message_revision(observed_at);
            CREATE TABLE IF NOT EXISTS review_lifecycle_metrics (
                chat_id INTEGER PRIMARY KEY, session_resets INTEGER NOT NULL DEFAULT 0,
                stale_updates INTEGER NOT NULL DEFAULT 0,
                superseded_reviews INTEGER NOT NULL DEFAULT 0,
                evicted_update_id INTEGER NOT NULL DEFAULT -1,
                evicted_at REAL NOT NULL DEFAULT 0
            );
        """)
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(review_message_revision)")}
        if "membership_state" not in columns:
            self.conn.execute("ALTER TABLE review_message_revision ADD COLUMN membership_state TEXT NOT NULL DEFAULT ''")
        metric_columns = {r[1] for r in self.conn.execute("PRAGMA table_info(review_lifecycle_metrics)")}
        for name, field_type in (("evicted_update_id", "INTEGER NOT NULL DEFAULT -1"),("evicted_at","REAL NOT NULL DEFAULT 0")):
            if name not in metric_columns:
                self.conn.execute(f"ALTER TABLE review_lifecycle_metrics ADD COLUMN {name} {field_type}")
        self._revision_count = self.conn.execute("SELECT COUNT(*) FROM review_message_revision").fetchone()[0]
        self.conn.commit()

    def _count(self, cid, field):
        if field not in {"session_resets", "stale_updates", "superseded_reviews"}:
            raise ValueError("invalid review metric")
        self.conn.execute("INSERT OR IGNORE INTO review_lifecycle_metrics(chat_id) VALUES(?)", (cid,))
        self.conn.execute(f"UPDATE review_lifecycle_metrics SET {field}={field}+1 WHERE chat_id=?", (cid,))

    def summary(self, cid):
        row = self.conn.execute(
            "SELECT session_resets,stale_updates,superseded_reviews FROM review_lifecycle_metrics WHERE chat_id=?", (cid,)
        ).fetchone()
        return dict(row) if row else {"session_resets": 0, "stale_updates": 0, "superseded_reviews": 0}

    @staticmethod
    def _is_member(member):
        if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER):
            return True
        if member.status == ChatMemberStatus.RESTRICTED:
            return bool(getattr(member, "is_member", False))
        if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
            return False
        return None

    def membership(self, cid, uid):
        return self.conn.execute(
            "SELECT session_generation,membership_state,session_join_at,session_join_update_id "
            "FROM user_stats WHERE chat_id=? AND user_id=?", (cid, uid)
        ).fetchone()

    def generation(self, cid, uid):
        row = self.membership(cid, uid)
        return row[0] if row else 0

    def observe_membership(self, cm, update_id) -> tuple[bool, bool] | None:
        """An authentic ChatMemberUpdated provides old and new status; no lookup guess."""
        at = timestamp(getattr(cm, "date", None))
        if at is None or type(update_id) is not int or update_id < 0:
            return None
        old, new = cm.old_chat_member, cm.new_chat_member
        uid = getattr(getattr(new, "user", None), "id", None)
        if uid is None or getattr(new.user, "is_bot", False):
            return None
        old_inside, new_inside = self._is_member(old), self._is_member(new)
        if old_inside is None or new_inside is None:
            return None
        cid = cm.chat.id
        # Status of a member, including admin role, changes the safety fence, but
        # only an actual outside -> inside transition starts a new review epoch.
        state = ("admin" if new.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
                 else "member" if new_inside else "outside")
        with self.conn:
            prior = self.conn.execute("SELECT * FROM user_stats WHERE chat_id=? AND user_id=?", (cid, uid)).fetchone()
            if prior and (at, update_id) <= (prior["membership_event_at"], prior["membership_event_id"]):
                self._count(cid, "stale_updates")
                return False, False
            if not prior:
                self.conn.execute(
                    "INSERT INTO user_stats(chat_id,user_id,first_seen_at) VALUES(?,?,?)",
                    (cid, uid, at),
                )
                prior = self.conn.execute("SELECT * FROM user_stats WHERE chat_id=? AND user_id=?", (cid, uid)).fetchone()
            new_session = not old_inside and new_inside
            if new_session:
                g = prior["session_generation"]
                has_layer = self.conn.execute(
                    "SELECT 1 FROM layered_review_slots WHERE chat_id=? AND user_id=? AND session_generation=? LIMIT 1",
                    (cid, uid, g),
                ).fetchone()
                had_history = bool(g or prior["session_clean_count"] or prior["first_message_id"] is not None or has_layer)
                if had_history:
                    status = prior["first_review_status"]
                    if status == "pending":
                        status = "interrupted"
                    self.conn.execute(
                        "INSERT OR IGNORE INTO review_session_history VALUES(?,?,?,?,?,?,?,?,?)",
                        (cid, uid, g, prior["session_clean_count"], prior["first_message_id"],
                         status, prior["first_review_revision"], prior["session_join_at"] or prior["first_seen_at"], at),
                    )
                    self._count(cid, "session_resets")
                self.conn.execute("""
                    UPDATE user_stats SET session_generation=session_generation+1,
                        session_clean_count=0, first_message_id=NULL, first_review_status=NULL,
                        first_message_reviewed=0, first_review_revision='', session_join_at=?,
                        session_join_update_id=? WHERE chat_id=? AND user_id=?
                    """, (at, update_id, cid, uid))
            elif not new_inside or prior["membership_state"] != state:
                # Pending reviews from a departed or newly promoted/demoted member cannot finish later.
                self.conn.execute("""
                    UPDATE user_stats SET first_review_status='interrupted'
                    WHERE chat_id=? AND user_id=? AND first_review_status='pending'
                    """, (cid, uid))
            self.conn.execute("""
                UPDATE user_stats SET membership_state=?, membership_event_at=?,membership_event_id=?
                WHERE chat_id=? AND user_id=?
                """, (state, at, update_id, cid, uid))
            return True, new_session

    def member_event_current(self, obs):
        row = self.conn.execute(
            "SELECT membership_event_at,membership_event_id FROM user_stats WHERE chat_id=? AND user_id=?",
            (obs.chat_id,obs.object_id),
        ).fetchone()
        return bool(row and tuple(row) == (obs.event_at,obs.event_id))

    def superseded_in_same_session(self, token):
        if not token:
            return False
        row = self.conn.execute("""
            SELECT posted_at,original_update_id,session_generation,edited,revision
            FROM review_message_revision WHERE chat_id=? AND message_id=? AND actor_id=? AND invalidated=0
            """, (token.chat_id,token.message_id,token.actor_id)).fetchone()
        return bool(row and row["edited"] and row["revision"] != token.revision
                    and row["session_generation"] == token.session_generation
                    and self._session_allows(token.chat_id,token.actor_id,token.session_generation,
                                            row["posted_at"],row["original_update_id"]))

    def has_observed_original(self, token):
        row = self.conn.execute(
            "SELECT original_update_id FROM review_message_revision WHERE chat_id=? AND message_id=? AND revision=?",
            (token.chat_id,token.message_id,token.revision),
        ).fetchone()
        return bool(row and row[0] >= 0)

    def _session_allows(self, cid, actor, generation, posted_at, original_update_id, observed_state=None):
        row = self.membership(cid, actor)
        if row is None:
            return generation == 0 and (not observed_state)
        current, state, joined, join_update = tuple(row)
        if current != generation or state == "outside" or (observed_state is not None and state != observed_state):
            return False
        # An edited post from a former membership must never attack a new session.
        if joined and (posted_at < joined or (posted_at == joined and original_update_id <= join_update)):
            return False
        return True

    def _prune(self, now):
        if now - self._prune_at < 60 and self._revision_count < MAX_REVISIONS:
            return
        self._prune_at = now
        self.conn.execute("DELETE FROM review_message_revision WHERE observed_at<?", (now - REVIEW_RETENTION,))
        keep = int(MAX_REVISIONS * 0.9) if self._revision_count >= MAX_REVISIONS else MAX_REVISIONS-1
        # An evicted revision may be redelivered before the normal TTL. Retain
        # only a bounded per-group rejection floor, expiring after the same
        # period (Telegram can restart update IDs after a week of inactivity).
        evicted = self.conn.execute("""
            SELECT chat_id,MAX(update_id) FROM (
                SELECT chat_id,update_id FROM review_message_revision
                ORDER BY observed_at DESC,rowid DESC LIMIT -1 OFFSET ?
            ) GROUP BY chat_id
            """, (keep,)).fetchall()
        for cid, update_id in evicted:
            self.conn.execute("INSERT OR IGNORE INTO review_lifecycle_metrics(chat_id) VALUES(?)",(cid,))
            self.conn.execute("""
                UPDATE review_lifecycle_metrics SET evicted_update_id=CASE WHEN evicted_at<? THEN ?
                     ELSE MAX(evicted_update_id,?) END,evicted_at=? WHERE chat_id=?
                """,(now-REVIEW_RETENTION,update_id,update_id,now,cid))
        self.conn.execute("""
            DELETE FROM review_message_revision WHERE rowid IN
            (SELECT rowid FROM review_message_revision ORDER BY observed_at DESC,rowid DESC LIMIT -1 OFFSET ?)
            """, (keep,))
        self._revision_count = self.conn.execute("SELECT COUNT(*) FROM review_message_revision").fetchone()[0]

    def observe_message(self, msg, edited, update_id) -> ReviewObservation | None:
        posted = timestamp(getattr(msg, "date", None))
        edit_at = timestamp(getattr(msg, "edit_date", None)) if edited else 0.0
        actor = actor_of(msg)
        if type(update_id) is not int or update_id < 0:
            return None  # direct legacy tests or callers without Telegram Update evidence
        cid, mid = msg.chat.id, msg.message_id
        digest = fingerprint(msg)
        if posted is None or edit_at is None or not actor or digest is None:
            with self.conn:
                self._count(cid, "stale_updates")
            return ReviewObservation("message",cid,mid,False)
        actor_id = actor.id
        with self.conn:
            now = time.time()
            if max(posted, edit_at) < now - REVIEW_RETENTION:
                self._count(cid, "stale_updates")
                return ReviewObservation("message", cid, mid, False)
            self._prune(now)
            prior = self.conn.execute(
                "SELECT * FROM review_message_revision WHERE chat_id=? AND message_id=?", (cid, mid)
            ).fetchone()
            if prior is None:
                floor = self.conn.execute(
                    "SELECT evicted_update_id,evicted_at FROM review_lifecycle_metrics WHERE chat_id=?", (cid,)
                ).fetchone()
                if floor and floor[1] >= now - REVIEW_RETENTION and update_id <= floor[0]:
                    self._count(cid,"stale_updates")
                    return ReviewObservation("message",cid,mid,False)
            if prior:
                old = (prior["edited"], prior["edit_at"], prior["update_id"])
                new = (int(edited), edit_at, update_id)
                if actor_id != prior["actor_id"] or posted != prior["posted_at"]:
                    # Ambiguous actor / origin for the same group message: never use either version.
                    self.conn.execute(
                        "UPDATE review_message_revision SET invalidated=1 WHERE chat_id=? AND message_id=?",
                        (cid, mid),
                    )
                    self.conn.execute("""
                        UPDATE user_stats SET first_review_status='interrupted' WHERE chat_id=? AND user_id=?
                          AND first_message_id=? AND first_review_revision=? AND first_review_status='pending'
                        """, (cid,prior["actor_id"],mid,prior["revision"]))
                    self._count(cid, "stale_updates")
                    return ReviewObservation("message", cid, mid, False)
                if new <= old:
                    if new == old and digest != prior["fingerprint"]:
                        self.conn.execute(
                            "UPDATE review_message_revision SET invalidated=1 WHERE chat_id=? AND message_id=?",
                            (cid, mid),
                        )
                        self.conn.execute("""
                            UPDATE user_stats SET first_review_status='interrupted' WHERE chat_id=? AND user_id=?
                              AND first_message_id=? AND first_review_revision=? AND first_review_status='pending'
                            """, (cid,prior["actor_id"],mid,prior["revision"]))
                    self._count(cid, "stale_updates")
                    return ReviewObservation("message", cid, mid, False)
            original_update_id = (prior["original_update_id"] if prior else -1) if edited else update_id
            member = self.membership(cid,actor_id)
            generation, state = (member[0],member[1]) if member else (0,"")
            rev = secrets.token_hex(12)
            credited = prior["credited"] if prior else 0
            # An outstanding first-message ticket is pinned to the original message ID, but
            # the older in-flight verdict must not complete it after a revision is observed.
            if prior and edited:
                self.conn.execute("""
                    UPDATE user_stats SET first_review_status='interrupted'
                    WHERE chat_id=? AND user_id=? AND first_message_id=?
                      AND first_review_status='pending' AND first_review_revision=?
                    """, (cid, actor_id, mid, prior["revision"]))
            self.conn.execute("""
                INSERT INTO review_message_revision(chat_id,message_id,actor_id,posted_at,
                    original_update_id,edited,edit_at,update_id,fingerprint,revision,session_generation,
                    observed_at,membership_state,credited,invalidated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(chat_id,message_id) DO UPDATE SET actor_id=excluded.actor_id,
                    posted_at=excluded.posted_at,original_update_id=excluded.original_update_id,
                    edited=excluded.edited,edit_at=excluded.edit_at,update_id=excluded.update_id,
                    fingerprint=excluded.fingerprint,revision=excluded.revision,
                    session_generation=excluded.session_generation,observed_at=excluded.observed_at,
                    membership_state=excluded.membership_state,credited=excluded.credited,invalidated=0
                """, (cid, mid, actor_id, posted, original_update_id, int(edited), edit_at, update_id,
                       digest, rev, generation, now, state, credited, 0))
            if prior is None:
                self._revision_count += 1
            token = ReviewToken(cid, mid, actor_id, rev, generation)
            if not self._session_allows(cid, actor_id, generation, posted, original_update_id):
                self._count(cid, "stale_updates")
                return ReviewObservation("message", cid, mid, False)
            return ReviewObservation("message", cid, mid, True, token)

    def capture(self, msg):
        digest = fingerprint(msg)
        if digest is None:
            return None
        row = self.conn.execute("SELECT * FROM review_message_revision WHERE chat_id=? AND message_id=?",
                                (msg.chat.id, msg.message_id)).fetchone()
        if not row or row["fingerprint"] != digest:
            return None
        token = ReviewToken(msg.chat.id, msg.message_id, row["actor_id"], row["revision"], row["session_generation"])
        return token if self.current(token) else None

    def current(self, token):
        if not token:
            return False
        row = self.conn.execute("""
            SELECT posted_at,original_update_id,membership_state FROM review_message_revision
            WHERE chat_id=? AND message_id=? AND actor_id=? AND revision=? AND session_generation=?
              AND invalidated=0 AND observed_at>=?
            """, (token.chat_id, token.message_id, token.actor_id, token.revision, token.session_generation,
                   time.time() - REVIEW_RETENTION)).fetchone()
        return bool(row and self._session_allows(token.chat_id, token.actor_id, token.session_generation, *row))

    def count_superseded(self, token):
        if token:
            with self.conn:
                self._count(token.chat_id, "superseded_reviews")

    def extra_current(self, token, mid):
        """Bulk evidence can reference only an observed, unedited original in this session."""
        if not token:
            return True  # explicit sample/manual paths have their own separate proof
        row = self.conn.execute("""
            SELECT revision FROM review_message_revision WHERE chat_id=? AND message_id=? AND actor_id=?
              AND session_generation=? AND edited=0 AND invalidated=0 AND observed_at>=?
            """, (token.chat_id, mid, token.actor_id, token.session_generation, time.time() - REVIEW_RETENTION)).fetchone()
        return bool(row and self.current(ReviewToken(token.chat_id, mid, token.actor_id, row[0], token.session_generation)))
