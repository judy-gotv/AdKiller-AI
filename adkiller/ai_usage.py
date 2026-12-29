"""Private per-group AI attempt limits and durable reservations.

Provider billing cannot be known exactly before sending a request. Requests reserve an
estimate (UTF-8 text bytes plus conservative image/output allowance); provider-reported
usage replaces it after a response. Unknown/failed/crashed attempts retain the estimate.
The request cap is exact; token limits are best-effort admission limits, not a provider
invoice or hard billing cap.
"""
from datetime import datetime, timezone
import time
from .ai_cost import CostStore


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
        self.cost = CostStore(conn)
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS ai_budget_limits (
                chat_id INTEGER PRIMARY KEY, max_requests INTEGER NOT NULL DEFAULT 0,
                max_tokens INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS ai_attempt_daily (
                day TEXT NOT NULL, chat_id INTEGER NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0, charged_tokens INTEGER NOT NULL DEFAULT 0,
                actual_tokens INTEGER NOT NULL DEFAULT 0, unknown_requests INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,chat_id))""")

            # chat_id=0 denotes explicitly global owner/startup activity, not a group.
            conn.execute("""CREATE TABLE IF NOT EXISTS ai_provider_attempt_daily (
                day TEXT NOT NULL, chat_id INTEGER NOT NULL,
                route TEXT NOT NULL, purpose TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, successes INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0, unconfirmed INTEGER NOT NULL DEFAULT 0,
                retries INTEGER NOT NULL DEFAULT 0, image_attempts INTEGER NOT NULL DEFAULT 0,
                image_successes INTEGER NOT NULL DEFAULT 0,
                charged_tokens INTEGER NOT NULL DEFAULT 0, prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
                unknown_usage INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day,chat_id,route,purpose))""")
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

    def reserve(self, chat_id, messages, *, route="primary", purpose="review", retry=False, model=None):
        if route not in {"primary", "backup"} or purpose not in {"review", "probe", "recovery"}:
            raise ValueError("invalid AI attempt attribution")
        day = utc_day()
        estimate = estimate_tokens(messages)
        image = int(any(isinstance(msg.get("content"), list) and
                    any(item.get("type") == "image_url" for item in msg["content"])
                    for msg in messages))
        # A group cap and its attribution must be reserved in the SAME transaction.
        # On rejection no attempted provider request is recorded.
        with self.conn:
            if chat_id is not None:
                self.conn.execute("""INSERT INTO ai_attempt_daily(day,chat_id) VALUES (?,?)
                    ON CONFLICT(day,chat_id) DO NOTHING""", (day,chat_id))
                cur = self.conn.execute("""UPDATE ai_attempt_daily SET requests=requests+1,
                    charged_tokens=charged_tokens+?,unknown_requests=unknown_requests+1
                    WHERE day=? AND chat_id=?
                    AND (COALESCE((SELECT max_requests FROM ai_budget_limits WHERE chat_id=?),0)=0
                         OR requests < (SELECT max_requests FROM ai_budget_limits WHERE chat_id=?))
                    AND (COALESCE((SELECT max_tokens FROM ai_budget_limits WHERE chat_id=?),0)=0
                         OR charged_tokens+? <= (SELECT max_tokens FROM ai_budget_limits WHERE chat_id=?))""",
                    (estimate, day, chat_id, chat_id, chat_id, chat_id, estimate, chat_id))
                if cur.rowcount != 1:
                    raise AIBudgetExceeded("本群今日 AI 请求或 Token 预算不足")
            self.conn.execute("""INSERT INTO ai_provider_attempt_daily
                (day,chat_id,route,purpose,attempts,unconfirmed,retries,image_attempts,charged_tokens,unknown_usage)
                VALUES (?,?,?,?,1,1,?,?,?,1)
                ON CONFLICT(day,chat_id,route,purpose) DO UPDATE SET
                    attempts=attempts+1,unconfirmed=unconfirmed+1,retries=retries+excluded.retries,
                    image_attempts=image_attempts+excluded.image_attempts,
                    charged_tokens=charged_tokens+excluded.charged_tokens,unknown_usage=unknown_usage+1""",
                (day, 0 if chat_id is None else chat_id, route, purpose, int(retry), image, estimate))
            cost_snapshot = self.cost.reserve(chat_id,day,route,model)
        return day, chat_id, estimate, route, purpose, image, cost_snapshot

    def finish(self, reservation, usage=None, *, succeeded, cost_known=True):
        """Settle one completed request; missing usage retains estimate, even on failures.

        A reserved request interrupted by restart/cancellation has no settlement and stays
        unconfirmed. No receipt falsely turns an unknown bill into zero tokens.
        """
        day, chat_id, estimate, route, purpose, image, cost_snapshot = reservation
        prompt, completion, cached = (tuple(max(0, int(x)) for x in usage) if usage else (0, 0, 0))
        actual = prompt + completion
        # Legacy aggregate deliberately uses the same positive-usage test.
        known = int(actual > 0)
        delta = actual - estimate if known else 0
        with self.conn:
            if known and cost_known:
                self.cost.finish(cost_snapshot,prompt,completion)
            if chat_id is not None and known:
                self.conn.execute("""UPDATE ai_attempt_daily
                    SET charged_tokens=charged_tokens+?,actual_tokens=actual_tokens+?,
                        unknown_requests=MAX(unknown_requests-1,0)
                    WHERE day=? AND chat_id=?""", (delta,actual,day,chat_id))
            self.conn.execute("""UPDATE ai_provider_attempt_daily SET
                    successes=successes+?,failures=failures+?,
                    unconfirmed=MAX(unconfirmed-1,0),image_successes=image_successes+?,
                    charged_tokens=charged_tokens+?,prompt_tokens=prompt_tokens+?,
                    completion_tokens=completion_tokens+?,cached_tokens=cached_tokens+?,
                    unknown_usage=MAX(unknown_usage-?,0)
                WHERE day=? AND chat_id=? AND route=? AND purpose=?""",
                (int(succeeded), int(not succeeded), image*int(succeeded), delta,
                 prompt, completion, cached, known, day, 0 if chat_id is None else chat_id, route, purpose))

    def provider_rows(self, chat_id=None, *, days=1):
        """Owner (None) or exact group; no provider attribution invented for legacy requests."""
        from datetime import timedelta
        since = (datetime.now(timezone.utc).date() - timedelta(days=max(1,min(365,int(days)))-1)).isoformat()
        where = "day>=?"
        params = [since]
        if chat_id is not None:
            where += " AND chat_id=?"
            params.append(chat_id)
        columns = ("attempts","successes","failures","unconfirmed","retries","image_attempts",
                   "image_successes","charged_tokens","prompt_tokens","completion_tokens",
                   "cached_tokens","unknown_usage")
        rows = self.conn.execute("SELECT route,purpose," + ",".join(f"SUM({c}) AS {c}" for c in columns)
            + " FROM ai_provider_attempt_daily WHERE " + where + " GROUP BY route,purpose",params).fetchall()
        result = {(row[0],row[1]): dict(zip(columns,row[2:])) for row in rows}
        # Old aggregate is group-only; subtract only matching attributed group records.
        old = self.conn.execute("SELECT COALESCE(SUM(requests),0) FROM ai_attempt_daily WHERE "+where, params).fetchone()[0]
        attributed = self.conn.execute("SELECT COALESCE(SUM(attempts),0) FROM ai_provider_attempt_daily WHERE "
            +where+" AND chat_id<>0", params).fetchone()[0]
        return result, max(0,old-attributed)

    def provider_report(self, chat_id=None, *, days=1):
        rows, legacy = self.provider_rows(chat_id, days=days)
        lines = [f"📊 主备模型分项用量 · 最近 {days} 个 UTC 日",
                 "按实际 API 尝试计数；重试包含同模型复核、降级及首次故障转备用。"]
        for route,label in (("primary","主模型"),("backup","备用模型")):
            for purpose,kind in (("review","审核"),("probe","手动/启动自检"),("recovery","恢复自检")):
                r=rows.get((route,purpose))
                if not r:
                    continue
                lines.append(f"• {label}/{kind}：{r['attempts']} 次；成功 {r['successes']} / 失败 {r['failures']} / 未确认 {r['unconfirmed']}；重试 {r['retries']}")
                lines.append(f"  带图 {r['image_attempts']} / 有效带图响应 {r['image_successes']}；Token 输入 {r['prompt_tokens']} / 输出 {r['completion_tokens']} / 缓存 {r['cached_tokens']}；预留/结算 {r['charged_tokens']}（用量未知 {r['unknown_usage']}）")
        if not rows:
            lines.append("• 此期间尚无新版分项记录。")
        if legacy:
            lines.append(f"• 旧版未分主备的群级尝试：{legacy} 次（不能归属具体服务商）。")
        if chat_id is None:
            lines.append("• 全局含主人私聊、启动、全局自检与各群；升级前全局尝试未统计。")
        lines.append("• 未确认含在途/进程中断；Token 预留并非服务商账单。")
        return "\n".join(lines)
