"""Group-specific estimates from actual provider-reported tokens, never a bill."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

CURRENCIES = {"CNY", "USD", "EUR", "JPY", "HKD"}
MAX_RATE = Decimal(100000)
MAX_BUDGET = Decimal(100000000)


def amount(text, limit=MAX_RATE):
    try:
        n = Decimal(str(text))
        if not n.is_finite() or not 0 <= n <= limit or n.as_tuple().exponent < -6:
            raise ValueError("金额不合规")
        return int(n * 1000000)
    except (InvalidOperation, TypeError, OverflowError):
        raise ValueError("金额不合规") from None


def fmt(n):
    return f"{Decimal(n)/1000000:.6f}".rstrip("0").rstrip(".") or "0"


class CostStore:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS ai_cost_settings(
                chat_id INTEGER PRIMARY KEY, currency TEXT NOT NULL DEFAULT 'CNY',
                daily INTEGER NOT NULL DEFAULT 0, monthly INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS ai_cost_rates(
                chat_id INTEGER NOT NULL, route TEXT NOT NULL, model TEXT NOT NULL,
                input_rate INTEGER NOT NULL, output_rate INTEGER NOT NULL,
                PRIMARY KEY(chat_id,route,model));
            CREATE TABLE IF NOT EXISTS ai_cost_daily(
                chat_id INTEGER NOT NULL, day TEXT NOT NULL, route TEXT NOT NULL, model TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, priced INTEGER NOT NULL DEFAULT 0,
                unpriced INTEGER NOT NULL DEFAULT 0, unknown INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                estimate INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,day,route,model));
            CREATE TABLE IF NOT EXISTS ai_cost_notices(
                chat_id INTEGER NOT NULL, period TEXT NOT NULL, PRIMARY KEY(chat_id,period));
        """)

    def settings(self,cid):
        row=self.conn.execute("SELECT currency,daily,monthly FROM ai_cost_settings WHERE chat_id=?",(cid,)).fetchone()
        return tuple(row) if row else ("CNY",0,0)

    def set_limit(self,cid,field,value):
        if field not in {"daily","monthly"} or not 0 <= value <= int(MAX_BUDGET*1000000):
            raise ValueError("预算无效")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO ai_cost_settings(chat_id) VALUES(?)",(cid,))
            self.conn.execute(f"UPDATE ai_cost_settings SET {field}=? WHERE chat_id=?",(value,cid))

    def set_currency(self,cid,currency):
        if currency not in CURRENCIES:
            raise ValueError("币种无效")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO ai_cost_settings(chat_id) VALUES(?)",(cid,))
            # No reinterpretation of prior priced history, including in-flight use.
            if currency != self.settings(cid)[0] and (
                self.conn.execute("SELECT 1 FROM ai_cost_rates WHERE chat_id=?",(cid,)).fetchone()
                or self.conn.execute("SELECT 1 FROM ai_cost_daily WHERE chat_id=? AND priced>0",(cid,)).fetchone()
            ):
                raise ValueError("已设单价或已有计价历史，不能变更币种")
            self.conn.execute("UPDATE ai_cost_settings SET currency=? WHERE chat_id=?",(currency,cid))

    def set_rate(self,cid,route,model,ir,orr):
        if route not in {"primary","backup"} or not model or len(model)>200 or not all(0<=x<=int(MAX_RATE*1000000) for x in (ir,orr)):
            raise ValueError("单价或模型无效")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO ai_cost_settings(chat_id) VALUES(?)",(cid,))
            if (not self.rate(cid,route,model) and self.conn.execute(
                "SELECT COUNT(*) FROM ai_cost_rates WHERE chat_id=?",(cid,)).fetchone()[0]>=100):
                raise ValueError("单价条目已满")
            self.conn.execute("""INSERT INTO ai_cost_rates VALUES(?,?,?,?,?) ON CONFLICT(chat_id,route,model)
                DO UPDATE SET input_rate=excluded.input_rate,output_rate=excluded.output_rate""",(cid,route,model,ir,orr))

    def rate(self,cid,route,model):
        row=self.conn.execute("SELECT input_rate,output_rate FROM ai_cost_rates WHERE chat_id=? AND route=? AND model=?",(cid,route,model)).fetchone()
        return tuple(row) if row else None

    def reserve(self,cid,day,route,model):
        if cid is None or not model or len(model)>200:
            return None
        rates=self.rate(cid,route,model)
        self.conn.execute("""INSERT INTO ai_cost_daily(chat_id,day,route,model,attempts,unknown)
            VALUES(?,?,?,?,1,1) ON CONFLICT(chat_id,day,route,model) DO UPDATE SET
            attempts=attempts+1,unknown=unknown+1""",(cid,day,route,model))
        return cid,day,route,model,rates

    def finish(self,snapshot,prompt,completion):
        if snapshot is None or not (prompt+completion>0):
            return
        cid,day,route,model,rates=snapshot
        # Micro-unit estimate rounded half-up per attempt, no floating point.
        estimated = (prompt*rates[0]+completion*rates[1]+500000)//1000000 if rates is not None else 0
        self.conn.execute("""UPDATE ai_cost_daily SET unknown=MAX(unknown-1,0),
            priced=priced+?,unpriced=unpriced+?,input_tokens=input_tokens+?,output_tokens=output_tokens+?,
            estimate=estimate+? WHERE chat_id=? AND day=? AND route=? AND model=?""",
            (int(rates is not None),int(rates is None),prompt,completion,estimated,cid,day,route,model))

    def rows(self,cid,period):
        return self.conn.execute("""SELECT route,model,SUM(attempts),SUM(priced),SUM(unpriced),SUM(unknown),
            SUM(input_tokens),SUM(output_tokens),SUM(estimate) FROM ai_cost_daily
            WHERE chat_id=? AND day LIKE ? GROUP BY route,model ORDER BY SUM(attempts) DESC""",
            (cid,period+"%")).fetchall()

    def total(self,cid,period):
        return self.conn.execute("SELECT COALESCE(SUM(estimate),0) FROM ai_cost_daily WHERE chat_id=? AND day LIKE ?",(cid,period+"%")).fetchone()[0]

    def over_limits(self,day=None):
        day=day or datetime.now(timezone.utc).date().isoformat()
        for cid,currency,daily,monthly in self.conn.execute("SELECT chat_id,currency,daily,monthly FROM ai_cost_settings WHERE daily>0 OR monthly>0").fetchall():
            for period,limit in ((day,daily),(day[:7],monthly)):
                if limit and self.total(cid,period)>=limit and not self.conn.execute(
                        "SELECT 1 FROM ai_cost_notices WHERE chat_id=? AND period=?",(cid,period)).fetchone():
                    yield cid,period

    def claim_notice(self,cid,period):
        with self.conn:
            return bool(self.conn.execute("INSERT OR IGNORE INTO ai_cost_notices VALUES(?,?)",(cid,period)).rowcount)

    def report(self,cid,period):
        currency,daily,monthly=self.settings(cid)
        rows=self.rows(cid,period)
        lines=[f"💰 AI 费用估算 · {period} UTC · {currency}",
               f"合计（仅可计价实际用量）：{fmt(self.total(cid,period))}",
               f"日预警 {fmt(daily)} / 月预警 {fmt(monthly)}（0=关闭）"]
        for route,model,attempts,priced,unpriced,unknown,inp,out,estimated in rows[:12]:
            safe="".join(c for c in model if c.isprintable())[:70]
            lines.append(f"{'主' if route=='primary' else '备'} · {safe}: {fmt(estimated)}；尝试 {attempts}，已计价 {priced}，未定价 {unpriced}，用量未知 {unknown}；输入 {inp} / 输出 {out}")
        if len(rows)>12:
            lines.append(f"另有 {len(rows)-12} 个模型（已含在合计）")
        lines.append("仅新版实际 API 尝试；旧记录、未定价、未知或未结算用量不计入金额。配置单价后仅影响新尝试；缓存按普通输入费率估算。非账单、非硬扣费上限；预警不停止审核。")
        return "\n".join(lines)
