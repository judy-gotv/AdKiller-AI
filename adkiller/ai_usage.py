"""Private per-group AI attempt limits and durable reservations.

Provider billing cannot be known exactly before sending a request. Requests reserve an
estimate (UTF-8 text bytes plus conservative image/output allowance); provider-reported
usage replaces it after a response. Unknown/failed/crashed attempts retain the estimate.
The request cap is exact; token limits are best-effort admission limits, not a provider
invoice or hard billing cap.
"""
from datetime import datetime, timezone
import time


class AIBudgetExceeded(RuntimeError):
    pass


def utc_day():
    return datetime.now(timezone.utc).date().isoformat()


def estimate_tokens(messages):
    # Never tokenize or store the raw image bytes; vision costs vary by provider.
    chars = 0
    images = 0
    for msg in messages:
        value = msg.get("content")
        if isinstance(value, str):
            chars += len(value.encode("utf-8"))
        elif isinstance(value, list):
            for item in value:
                if item.get("type") == "image_url":
                    images += 1
                elif isinstance(item.get("text"), str):
                    chars += len(item["text"].encode("utf-8"))
    return max(1, chars + images * 4096 + 1024)


class AIUsageStore:
    def __init__(self, conn):
        self.conn = conn
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS ai_budget_limits (
                chat_id INTEGER PRIMARY KEY, max_requests INTEGER NOT NULL DEFAULT 0,
                max_tokens INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS ai_attempt_daily (
                day TEXT NOT NULL, chat_id INTEGER NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0, charged_tokens INTEGER NOT NULL DEFAULT 0,
                actual_tokens INTEGER NOT NULL DEFAULT 0, unknown_requests INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,chat_id))""")

            conn.execute("""CREATE TABLE IF NOT EXISTS ai_safety_reviews (
                chat_id INTEGER NOT NULL, mid INTEGER NOT NULL, reason TEXT NOT NULL,
                created INTEGER NOT NULL, PRIMARY KEY(chat_id,mid))""")

    def record_review(self, chat_id, mid, reason):
        now = int(time.time())
        with self.conn:
            self.conn.execute("""INSERT INTO ai_safety_reviews VALUES (?,?,?,?)
                ON CONFLICT(chat_id,mid) DO UPDATE SET reason=excluded.reason,created=excluded.created""",
                (chat_id,mid,reason,now))
            self.conn.execute("DELETE FROM ai_safety_reviews WHERE created<?",(now-30*86400,))

    def recent_reviews(self, chat_id, limit=10):
        return self.conn.execute("""SELECT mid,reason,created FROM ai_safety_reviews
            WHERE chat_id=? AND created>=? ORDER BY created DESC,mid DESC LIMIT ?""",
            (chat_id,int(time.time())-30*86400,limit)).fetchall()

    def limits(self, chat_id):
        row = self.conn.execute("SELECT max_requests,max_tokens FROM ai_budget_limits WHERE chat_id=?",
                                (chat_id,)).fetchone()
        return tuple(row) if row else (0, 0)

    def set_limits(self, chat_id, requests, tokens):
        if not 0 <= requests <= 1000000 or not 0 <= tokens <= 1000000000:
            raise ValueError("invalid AI budget")
        with self.conn:
            self.conn.execute("""INSERT INTO ai_budget_limits VALUES (?,?,?)
                ON CONFLICT(chat_id) DO UPDATE SET max_requests=excluded.max_requests,
                max_tokens=excluded.max_tokens""", (chat_id, requests, tokens))

    def today(self, chat_id, day=None):
        row = self.conn.execute("""SELECT requests,charged_tokens,actual_tokens,unknown_requests
            FROM ai_attempt_daily WHERE day=? AND chat_id=?""", (day or utc_day(),chat_id)).fetchone()
        return tuple(row) if row else (0, 0, 0, 0)

    def reserve(self, chat_id, messages):
        day = utc_day()
        estimate = estimate_tokens(messages)
        # Single atomic SQLite update, so concurrent coroutines can't overspend.
        with self.conn:
            self.conn.execute("""INSERT INTO ai_attempt_daily(day,chat_id) VALUES (?,?)
                ON CONFLICT(day,chat_id) DO NOTHING""", (day,chat_id))
            cur = self.conn.execute("""UPDATE ai_attempt_daily SET requests=requests+1,
                charged_tokens=charged_tokens+?,unknown_requests=unknown_requests+1
                WHERE day=? AND chat_id=?
                AND (COALESCE((SELECT max_requests FROM ai_budget_limits WHERE chat_id=?),0)=0
                     OR requests < (SELECT max_requests FROM ai_budget_limits WHERE chat_id=?))
                AND (COALESCE((SELECT max_tokens FROM ai_budget_limits WHERE chat_id=?),0)=0
                     OR charged_tokens+? <= (SELECT max_tokens FROM ai_budget_limits WHERE chat_id=?))""",
                (estimate, day, chat_id, chat_id,chat_id,chat_id,estimate,chat_id))
            if cur.rowcount != 1:
                raise AIBudgetExceeded("本群今日 AI 请求或 Token 预算不足")
        return day, chat_id, estimate

    def settle(self, reservation, actual):
        if actual <= 0:  # missing usage: retain conservative estimate
            return
        day,chat_id,estimate = reservation
        with self.conn:
            self.conn.execute("""UPDATE ai_attempt_daily
                SET charged_tokens=charged_tokens+?-?,actual_tokens=actual_tokens+?,
                    unknown_requests=MAX(unknown_requests-1,0)
                WHERE day=? AND chat_id=?""", (actual,estimate,actual,day,chat_id))
