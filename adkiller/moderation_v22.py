"""Optional, per-chat moderation safety tools. Never fetch decoded image URLs."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError

from .module_roles import module_allowed
from .rules import evaluate_basic_rules
from .text_evidence import FLAGS as TEXT_FLAGS, LABELS as TEXT_LABELS
from .xray import MessageXRay, normalize_and_detect_obfuscation

log = logging.getLogger(__name__)
MAX_SAMPLES = 16
MAX_SAMPLE_LEN = 350
JOIN_STATE_TTL = 2 * 3600
_MV22_PATTERN = re.compile(r"mv22:(-\d{1,19}):([a-z0-9_]{1,24})\Z")
_CONFIG = {
    "raid": (0, 0, 1),
    "join_count": (8, 3, 100),
    "join_window": (60, 10, 600),
    "raid_seconds": (900, 60, 3600),
    "escalation": (0, 0, 1),
    "high_risk_direct": (0, 0, 1),
    "strike_hours": (48, 1, 336),
    "mute_minutes": (30, 1, 1440),
    "ban_after": (3, 3, 10),
    "ocr": (0, 0, 1),
    "qr": (0, 0, 1),
    "image_sim": (0, 0, 1),
    "document_scan": (0, 0, 1),
    **{flag: (0, 0, 1) for flag in TEXT_FLAGS},
}
_MEDIUM_CASES = {
    "ai_text", "ai_vision", "edited_ai", "basic_rules", "spam_cache",
    "repeat_escalation", "gray_zone", "gray_basic", "anti_flood_review",
    "anti_flood_repeat", "anti_flood_spam",
}


def pilot_moderation(engine, cid: int) -> bool:
    try:
        from .ops_v22 import pilot_enabled
    except ImportError:
        return False
    return pilot_enabled(engine, cid, "moderation")


@dataclass(frozen=True)
class OutageNotice:
    mode: str
    waiting: float
    changed: bool


class ModerationV22:
    """Uses the app's single SQLite connection. No transaction spans an await."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.pending: dict[tuple[int, int], tuple[int, str, float, int | None]] = {}
        self.sample_runs: set[int] = set()
        self._next_probe_at = 0.0
        self._probe_busy = False
        self._misses = 0
        self._reported_outages: set[int] = set()
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS mv22_settings(
                chat INTEGER NOT NULL, key TEXT NOT NULL, value INTEGER NOT NULL,
                PRIMARY KEY(chat, key)
            );
            CREATE TABLE IF NOT EXISTS mv22_raid(
                chat INTEGER PRIMARY KEY, until_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mv22_joins(
                chat INTEGER NOT NULL, uid INTEGER NOT NULL, joined_at REAL NOT NULL,
                PRIMARY KEY(chat, uid)
            );
            CREATE INDEX IF NOT EXISTS mv22_joins_time ON mv22_joins(chat, joined_at);
            CREATE TABLE IF NOT EXISTS mv22_shadow_raid(
                chat INTEGER PRIMARY KEY, until_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mv22_shadow_joins(
                chat INTEGER NOT NULL, uid INTEGER NOT NULL, joined_at REAL NOT NULL,
                PRIMARY KEY(chat, uid)
            );
            CREATE INDEX IF NOT EXISTS mv22_shadow_joins_time ON mv22_shadow_joins(chat, joined_at);
            CREATE TABLE IF NOT EXISTS mv22_strikes(
                chat INTEGER NOT NULL, uid INTEGER NOT NULL, mid INTEGER NOT NULL,
                occurred REAL NOT NULL, action TEXT NOT NULL,
                PRIMARY KEY(chat, uid, mid)
            );
            CREATE INDEX IF NOT EXISTS mv22_strikes_uid ON mv22_strikes(chat, uid, occurred);
            CREATE TABLE IF NOT EXISTS mv22_shadow_review(
                chat INTEGER NOT NULL, uid INTEGER NOT NULL, mid INTEGER NOT NULL, reviewed REAL NOT NULL,
                PRIMARY KEY(chat, uid, mid)
            );
            CREATE INDEX IF NOT EXISTS mv22_shadow_time ON mv22_shadow_review(reviewed);
            CREATE TABLE IF NOT EXISTS mv22_samples(
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
                sample TEXT NOT NULL, label INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mv22_sample_runs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
                model TEXT NOT NULL, cutoff INTEGER NOT NULL, snapshot TEXT NOT NULL,
                ran_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS mv22_runs_chat ON mv22_sample_runs(chat, id);
        """)
        shadow_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(mv22_shadow_review)")}
        if "session_generation" not in shadow_cols:
            self.conn.execute("ALTER TABLE mv22_shadow_review ADD COLUMN session_generation INTEGER NOT NULL DEFAULT 0")
        # Existing 0.2.7 rows record a decision made before Telegram response,
        # NOT evidence of successful punishment. Preserve them for audit/dedup;
        # never treat them as confirmed strikes upon upgrade.
        strike_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(mv22_strikes)")}
        for col, ddl in {
            "outcome": "TEXT NOT NULL DEFAULT 'legacy'",
            "warning_state": "TEXT NOT NULL DEFAULT 'not_sent'",
            "deletion_state": "TEXT NOT NULL DEFAULT 'not_sent'",
            "punishment_state": "TEXT NOT NULL DEFAULT 'not_sent'",
            "finished_at": "REAL",
        }.items():
            if col not in strike_cols:
                self.conn.execute(f"ALTER TABLE mv22_strikes ADD COLUMN {col} {ddl}")
        self.conn.commit()
        self.recover_tier_reservations()

    def settings(self, cid: int) -> dict[str, int]:
        config = {key: v[0] for key, v in _CONFIG.items()}
        for key, value in self.conn.execute("SELECT key,value FROM mv22_settings WHERE chat=?", (cid,)):
            if key in config:
                config[key] = int(value)
        return config

    def set(self, cid: int, key: str, value: int) -> None:
        _, low, high = _CONFIG[key]
        if not low <= value <= high:
            raise ValueError(f"{key} requires {low}–{high}")
        with self.conn:
            self.conn.execute(
                "INSERT INTO mv22_settings(chat,key,value) VALUES (?,?,?) "
                "ON CONFLICT(chat,key) DO UPDATE SET value=excluded.value", (cid, key, value),
            )
            if key == "raid" and not value:
                self.clear_raid(cid)

    def active_raid(self, cid: int, now: float | None = None, *, shadow: bool = False) -> float:
        table = "mv22_shadow_raid" if shadow else "mv22_raid"
        row = self.conn.execute(f"SELECT until_at FROM {table} WHERE chat=?", (cid,)).fetchone()
        return float(row[0]) if row and row[0] > (time.time() if now is None else now) else 0

    def clear_raid(self, cid: int) -> None:
        with self.conn:
            for table in ("mv22_raid", "mv22_joins", "mv22_shadow_raid", "mv22_shadow_joins"):
                self.conn.execute(f"DELETE FROM {table} WHERE chat=?", (cid,))

    def note_join(self, cid: int, uid: int, config: dict[str, int], *, now: float,
                  observed_at: float | None = None, shadow: bool = False) -> bool:
        """Return True when a new raid starts; Telegram update replays cannot extend it."""
        joins = "mv22_shadow_joins" if shadow else "mv22_joins"
        raid = "mv22_shadow_raid" if shadow else "mv22_raid"
        joined = min(now, observed_at) if observed_at is not None else int(now)
        if joined < now - config["join_window"]:
            return False
        with self.conn:
            self.conn.execute(f"DELETE FROM {joins} WHERE chat=? AND joined_at<?", (cid, now - JOIN_STATE_TTL))
            cursor = self.conn.execute(
                f"INSERT INTO {joins}(chat,uid,joined_at) VALUES (?,?,?) "
                f"ON CONFLICT(chat,uid) DO UPDATE SET joined_at=excluded.joined_at "
                f"WHERE excluded.joined_at>{joins}.joined_at", (cid, uid, joined),
            )
            if cursor.rowcount != 1 or self.active_raid(cid, now, shadow=shadow):
                return False
            count = self.conn.execute(
                f"SELECT COUNT(*) FROM {joins} WHERE chat=? AND joined_at>=?",
                (cid, now - config["join_window"]),
            ).fetchone()[0]
            if count < config["join_count"]:
                return False
            self.conn.execute(
                f"INSERT INTO {raid}(chat,until_at) VALUES (?,?) "
                "ON CONFLICT(chat) DO UPDATE SET until_at=excluded.until_at", (cid, now + config["raid_seconds"]),
            )
            return True

    def newcomer_under_raid(self, cid: int, uid: int, config: dict[str, int],
                            now: float, *, shadow: bool = False) -> bool:
        until_at = self.active_raid(cid, now, shadow=shadow)
        if not until_at:
            return False
        joins = "mv22_shadow_joins" if shadow else "mv22_joins"
        started = until_at - config["raid_seconds"]
        return self.conn.execute(
            f"SELECT 1 FROM {joins} WHERE chat=? AND uid=? AND joined_at>=?",
            (cid, uid, started - config["join_window"]),
        ).fetchone() is not None

    @staticmethod
    def tier_participates(trigger: str, config: dict[str, int]) -> bool:
        return bool(config.get("escalation") and trigger in _MEDIUM_CASES)

    def tier(self, cid: int, uid: int, mid: int, trigger: str, proposed: str,
             config: dict[str, int], *, dry: bool, now: float, confirmed_high_risk: bool = False) -> str:
        if not self.tier_participates(trigger, config):
            return proposed
        min_time = now - config["strike_hours"] * 3600
        with self.conn:
            existing = self.conn.execute(
                "SELECT action FROM mv22_strikes WHERE chat=? AND uid=? AND mid=?",
                (cid, uid, mid),
            ).fetchone()
            if existing:
                return existing[0] if dry else "skip"
            # While a different exact message is in progress, do not choose a
            # second concurrent punishment using stale count or send two first
            # warnings which could race straight into the ban tier.
            if not dry and self.conn.execute(
                "SELECT 1 FROM mv22_strikes WHERE chat=? AND uid=? AND outcome='pending' LIMIT 1",
                (cid, uid),
            ).fetchone():
                return "busy"
            # Count only COMPLETE confirmed Telegram actions. A failed warning,
            # interrupted request, partial delete/restrict, or legacy unproven
            # strike does not move a different message to a higher tier.
            count = self.conn.execute(
                "SELECT COUNT(*) FROM mv22_strikes WHERE chat=? AND uid=? AND occurred>=? AND outcome='confirmed'",
                (cid, uid, min_time),
            ).fetchone()[0] + 1
            # Preserve the independent, explicitly opted-in, raw high-risk bypass.
            direct = (config.get("high_risk_direct") and confirmed_high_risk and proposed == "ban"
                      and trigger in {"ai_text", "ai_vision", "edited_ai", "spam_cache"})
            action = ("ban" if direct else "warn" if count == 1 else
                      ("ban" if proposed == "ban" and count >= config["ban_after"] else "mute_review"))
            if not dry:
                self.conn.execute("DELETE FROM mv22_strikes WHERE chat=? AND uid=? AND occurred<? AND outcome<>'pending'",
                                  (cid, uid, now - _CONFIG["strike_hours"][2] * 3600))
                self.conn.execute(
                    "INSERT INTO mv22_strikes(chat,uid,mid,occurred,action,outcome) VALUES (?,?,?,?,?,'pending')",
                    (cid, uid, mid, now, action),
                )
            return action

    def note_tier_effect(self, cid: int, uid: int, mid: int, effect: str, state: str) -> None:
        """Persist an exact mutation boundary; no transaction spans Telegram awaits.

        Before dispatch the effect is uncertain. A later success/definite rejection
        settles it; cancellation/process interruption never fabricates success.
        Only the caller's newly reserved row may be updated.
        """
        cols = {"warning": "warning_state", "deletion": "deletion_state", "punishment": "punishment_state"}
        if effect not in cols or state not in {"uncertain", "confirmed", "failed"}:
            raise ValueError("invalid tier effect")
        col = cols[effect]
        with self.conn:
            self.conn.execute(
                f"UPDATE mv22_strikes SET {col}=? WHERE chat=? AND uid=? AND mid=? AND outcome='pending'",
                (state, cid, uid, mid),
            )

    def finish_tier(self, cid: int, uid: int, mid: int) -> str | None:
        """Classify actual effects once. A partially completed action never advances."""
        with self.conn:
            row = self.conn.execute(
                "SELECT action,warning_state,deletion_state,punishment_state FROM mv22_strikes "
                "WHERE chat=? AND uid=? AND mid=? AND outcome='pending'",
                (cid, uid, mid),
            ).fetchone()
            if row is None:
                return None
            action, warning, deletion, punishment = row
            required = ((warning,) if action == "warn" else (deletion,) if action == "delete_only"
                        else (deletion, punishment))
            if all(state == "confirmed" for state in required):
                outcome = "confirmed"
            elif "confirmed" in required:
                outcome = "partial"
            elif "uncertain" in required:
                outcome = "uncertain"
            else:
                outcome = "failed"
            self.conn.execute(
                "UPDATE mv22_strikes SET outcome=?,finished_at=? WHERE chat=? AND uid=? AND mid=? AND outcome='pending'",
                (outcome, time.time(), cid, uid, mid),
            )
            return outcome

    def recover_tier_reservations(self) -> None:
        """Single-bot startup only: settle persisted effects, never replay actions."""
        rows = self.conn.execute("SELECT chat,uid,mid FROM mv22_strikes WHERE outcome='pending'").fetchall()
        for cid, uid, mid in rows:
            self.finish_tier(cid, uid, mid)

    def tier_stats(self, cid: int, *, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        start = now - self.settings(cid)["strike_hours"] * 3600
        stats = dict.fromkeys(("confirmed", "failed", "uncertain", "partial", "pending", "legacy"), 0)
        for key, count in self.conn.execute(
            "SELECT outcome,COUNT(*) FROM mv22_strikes WHERE chat=? AND (occurred>=? OR outcome='pending') GROUP BY outcome",
            (cid, start),
        ):
            if key in stats:
                stats[key] = int(count)
        return stats

    def tier_receipts(self, cid: int):
        return self.conn.execute(
            "SELECT uid,mid,occurred,action,outcome,warning_state,deletion_state,punishment_state "
            "FROM mv22_strikes WHERE chat=? ORDER BY occurred DESC,mid DESC LIMIT 8",
            (cid,),
        ).fetchall()

    def shadow_review(self, cid: int, uid: int, mid: int, limit: int, *, generation: int = 0) -> bool:
        now = time.time()
        with self.conn:
            self.conn.execute("DELETE FROM mv22_shadow_review WHERE reviewed<?", (now - 7 * 86400,))
            return bool(self.conn.execute(
                "INSERT OR IGNORE INTO mv22_shadow_review(chat,uid,mid,reviewed,session_generation) "
                "SELECT ?,?,?,?,? WHERE (SELECT COUNT(*) FROM mv22_shadow_review WHERE chat=? AND uid=? AND session_generation=?)<?",
                (cid, uid, mid, now, generation, cid, uid, generation, limit),
            ).rowcount)

    def clear_ai_backoff(self) -> None:
        self._misses = 0
        self._probe_busy = False
        self._next_probe_at = 0

    def try_ai(self, now: float) -> bool:
        if self._misses and (self._next_probe_at > now or self._probe_busy):
            return False
        if self._misses:
            self._probe_busy = True
        return True

    def ai_failure(self, cid: int, now: float, *, attempted: bool) -> OutageNotice:
        if attempted:
            self._misses += 1
            self._next_probe_at = max(self._next_probe_at, now + min(300, 30 * (2 ** min(4, self._misses - 1))))
        if attempted:
            self._probe_busy = False
        changed = cid not in self._reported_outages
        if changed and len(self._reported_outages) >= 2000:
            self._reported_outages.pop()
        self._reported_outages.add(cid)
        return OutageNotice("down", max(0.0, self._next_probe_at - now), changed)

    def ai_available(self, cid: int) -> OutageNotice:
        self._misses = 0
        self._next_probe_at = 0
        self._probe_busy = False
        changed = cid in self._reported_outages
        self._reported_outages.discard(cid)
        return OutageNotice("up", 0, changed)

    def release_probe(self) -> None:
        self._probe_busy = False

    def selected_samples(self, cid: int):
        return self.conn.execute(
            "SELECT id,sample,label FROM mv22_samples WHERE chat=? ORDER BY id", (cid,),
        ).fetchall()

    def add_sample(self, cid: int, text: str, label: int) -> bool:
        prepared = text.strip()
        if not prepared or len(prepared) > MAX_SAMPLE_LEN or label not in (0, 1):
            raise ValueError("invalid sample")
        with self.conn:
            if len(self.selected_samples(cid)) >= MAX_SAMPLES:
                return False
            if self.conn.execute(
                "SELECT 1 FROM mv22_samples WHERE chat=? AND sample=?", (cid, prepared)
            ).fetchone():
                raise ValueError("duplicate sample")
            self.conn.execute("INSERT INTO mv22_samples(chat,sample,label) VALUES (?,?,?)", (cid, prepared, label))
        return True

    def delete_sample(self, cid: int, sample_id: int) -> bool:
        with self.conn:
            return bool(self.conn.execute(
                "DELETE FROM mv22_samples WHERE chat=? AND id=?", (cid, sample_id),
            ).rowcount)

    def sample_history(self, cid: int):
        return self.conn.execute(
            "SELECT model,cutoff,snapshot,ran_at FROM mv22_sample_runs WHERE chat=? ORDER BY id DESC LIMIT 2", (cid,),
        ).fetchall()

    def save_run(self, cid: int, model: str, cutoff: int, data: list) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO mv22_sample_runs(chat,model,cutoff,snapshot,ran_at) VALUES (?,?,?,?,?)",
                (cid, model, cutoff, json.dumps(data), time.time()),
            )
            self.conn.execute(
                "DELETE FROM mv22_sample_runs WHERE chat=? AND id NOT IN ("
                "SELECT id FROM mv22_sample_runs WHERE chat=? ORDER BY id DESC LIMIT 2)", (cid, cid),
            )


@dataclass(frozen=True)
class ExtractedImage:
    text: str = ""
    qr: str = ""


def media_support() -> tuple[bool, bool]:
    return shutil.which("tesseract") is not None, shutil.which("zbarimg") is not None


async def _extract_command(*args: str) -> str:
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        # A 768px normalized JPEG has bounded output; still do not buffer unbounded tool output.
        chunks: list[bytes] = []
        total = 0
        async with asyncio.timeout(4):
            while chunk := await proc.stdout.read(1024):
                total += len(chunk)
                if total <= 4096:
                    chunks.append(chunk)
                else:
                    proc.kill()
                    break
            await proc.wait()
        return b"".join(chunks).decode("utf-8", errors="replace").replace("\0", "").strip()
    except (FileNotFoundError, PermissionError, TimeoutError):
        return ""
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain pipe after kill so asyncio transport can finish.
            await proc.communicate()


async def extract_image_signals(data_url: str, *, ocr: bool, qr: bool) -> ExtractedImage:
    """Decode normalized Telegram JPEG in a temporary directory. No shell, no URL fetching."""
    if not data_url.startswith("data:image/jpeg;base64,") or len(data_url) > 2_000_000:
        return ExtractedImage()
    try:
        data = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    except binascii.Error:
        return ExtractedImage()
    if not data.startswith(b"\xff\xd8\xff"):
        return ExtractedImage()
    avail_ocr, avail_qr = media_support()
    if not ((ocr and avail_ocr) or (qr and avail_qr)):
        return ExtractedImage()
    # One recognizer invocation at a time per group-message worker is already capped by GuardEngine.
    with tempfile.TemporaryDirectory(prefix="adkiller-scan-") as td:
        image = str(Path(td) / "scan.jpg")
        Path(image).write_bytes(data)
        text = ""
        if ocr and avail_ocr:
            languages = set((await _extract_command("tesseract", "--list-langs")).splitlines())
            preferred = "+".join(x for x in ("chi_sim", "eng") if x in languages)
            if preferred:
                text = await _extract_command("tesseract", image, "stdout", "-l", preferred, "--psm", "11")
        qrs = (await _extract_command("zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", image)) if qr and avail_qr else ""
        return ExtractedImage(text[:600], qrs[:600])


def _draft(store: ModerationV22, sender: int, chat: int, cid: int, action: str,
           prompt_id: int | None = None) -> None:
    now = time.time()
    store.pending = {key: state for key, state in store.pending.items() if state[2] > now}
    if len(store.pending) >= 1000:
        store.pending.pop(next(iter(store.pending)))
    store.pending[(chat, sender)] = (cid, action, now + 300, prompt_id)


def _home(engine, cid: int, bot, note: str = ""):
    gs = engine.get_group_settings(cid)
    opts = engine.mod_v22.settings(cid)
    active = pilot_moderation(engine, cid)
    remaining = max(0, int(engine.mod_v22.active_raid(cid, shadow=gs.dry_run) - time.time()))
    ocr_ok, qr_ok = media_support()
    from .media_evidence import pdf_tools
    pdf_ok, doc_qr_ok = pdf_tools()
    media_status = engine.media_evidence.status(cid, engine.audit_cache_revision(cid))
    recent_media = engine.media_evidence.recent(cid)
    recent_text = "\n".join(f"#{r['mid']} · {r['reason']}" for r in recent_media) or "暂无"


    def b(label, action):
        return InlineKeyboardButton(label, callback_data=f"mv22:{cid}:{action}")

    rows = [
        [b("群守护：" + ("开" if opts["raid"] and active else "关"), "raid"), b("配置守护", "raid_fields")],
        [b("阶梯式处罚：" + ("开" if opts["escalation"] and active else "关"), "escalation"),
         b("配置处罚", "tiers")],
        [b("明确高风险跳过提醒：" + ("开" if opts["high_risk_direct"] else "关"), "high_risk_direct")],
        [b(f"图片文字：{'开' if opts['ocr'] and active else '关'}", "ocr"),
         b(f"二维码：{'开' if opts['qr'] and active else '关'}", "qr")],
        [b(f"图片相似度：{'开' if opts['image_sim'] and active else '关'}", "image_sim"),
         b(f"PDF/TXT：{'开' if opts['document_scan'] and active else '关'}", "document_scan")],
        [b("清空本群图片特征", "image_clearask")],
        [b(f"{TEXT_LABELS[flag]}：{'开' if opts[flag] and active else '关'}", flag) for flag in TEXT_FLAGS],
    ]
    if remaining:
        rows.append([b("提前结束本轮守护", "raid_clear")])
    if getattr(bot, "username", None):
        rows.append([InlineKeyboardButton("私聊：审核样本测试", url=f"https://t.me/{bot.username}?start=mv22_{abs(cid)}")])
        rows.append([InlineKeyboardButton("私聊：阶梯处置回执", url=f"https://t.me/{bot.username}?start=mv22t_{abs(cid)}")])
        rows.append([InlineKeyboardButton("私聊：文本风险复核记录", url=f"https://t.me/{bot.username}?start=mv22x_{abs(cid)}")])
    rows.append([InlineKeyboardButton("⬅️ 审核与识图", callback_data=f"cfg:cat_review:{cid}"),
                 InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")])
    if not engine.llm.is_configured:
        outage = "未配置模型"
    elif not active:
        outage = "沿用旧版故障策略（试点打开后用安全降级）"
    elif cid in engine.mod_v22._reported_outages:
        outage = "暂时降级（确定性防护继续；启用本地规则时仅供复核）"
    else:
        outage = "按需调用（故障时自动降级）"
    receipt = engine.mod_v22.tier_stats(cid)
    text = (
        "🛡 审核保护设置\n"
        f"运行模式：{'暂停' if not gs.enabled else ('试运行（只记录拟处置）' if gs.dry_run else '自动处置')}\n"
        f"AI 状态：{outage}\n"
        f"试点：{'本群可用' if active else '本群暂未开放'}\n"
        f"群守护：{opts['join_window']} 秒内 {opts['join_count']} 人，持续 {opts['raid_seconds'] // 60} 分钟"
        f"；当前{'剩余 ' + str(remaining) + ' 秒' if remaining else '未触发'}。只限制本轮新人的链接和媒体。\n"
        f"阶梯：提醒 → 禁言 {opts['mute_minutes']} 分钟 → 第 {opts['ban_after']} 次高风险可封禁；"
        f"累计 {opts['strike_hours']} 小时，仅完全确认执行的处置才计入下一阶。CAS 等硬规则不改。\n"
        f"阶梯执行回执（累计窗口）：成功 {receipt['confirmed']} / 失败 {receipt['failed']} / "
        f"部分完成 {receipt['partial']} / 未知 {receipt['uncertain']} / 进行中 {receipt['pending']} / "
        f"旧版未核实 {receipt['legacy']}。失败、不完整或未知不升级；同消息不自动重放。\n"
        f"明确高风险广告跳过首次提醒：{'开启' if opts['high_risk_direct'] else '关闭'}"
        f"（{'生效' if opts['high_risk_direct'] and opts['escalation'] and active else '阶梯开启且试点可用时生效'}）。\n"
        f"仅 AI 明确广告且原始风险分达到本群封禁阈值 {gs.spam_score} 分时按当前模式直接处置；"
        "灰区、画像/重复加权达到阈值但原始分不足的结果仍走阶梯。试运行、白名单和管理员保护不变。\n"
        f"本地识别工具：文字{'就绪' if ocr_ok else '未安装'} / 二维码{'就绪' if qr_ok else '未安装'}。"
        "仅解析、可送已配置 AI 复核；不访问二维码链接。\n"
        f"相似图：有效特征 {media_status[0]} 张；匹配 {media_status[1]} 次。"
        "管理员回复已确认的本群单张原广告图 /adimage 可保存特征；最多 64 张、7 天；规则变化或原消息失效后不用旧特征。仅人工复核。\n"
        f"文档：UTF-8 TXT 就绪，PDF文字 {'就绪' if pdf_ok else '未安装工具'}，PDF二维码 {'就绪' if doc_qr_ok else '未安装工具'}；"
        f"已扫描 {media_status[2]}，发现 {media_status[3]}，未完成/部分 {media_status[4]}。"
        "最多 2 MiB、PDF 前3页；本地解析文字和二维码，仅人工复核，不把提取的文档内容发给 AI。\n"
        f"最近48小时媒体复核提示（{len(recent_media)} 条）：\n{recent_text}\n"
        "开放审核工作台试点的群可在工作台查看对应复核候选。\n"
        "文本增强：拆分式广告（同人同话题60秒），伪装链接（本地比较域名），变形广告（有限规范化）。"
        "独立于AI范围产生人工复核候选，不改变分数、处罚或发送给AI的内容。不访问链接。"


    )
    return text + ("\n\n" + note if note else ""), InlineKeyboardMarkup(rows)


def _tier_receipts(engine, cid: int):
    stats = engine.mod_v22.tier_stats(cid)
    states = {"confirmed": "已确认", "failed": "失败/未执行", "partial": "部分完成",
              "uncertain": "结果未知", "pending": "进行中", "legacy": "旧版未核实", "not_sent": "未发送"}
    actions = {"warn": "提醒", "mute_review": "删除+禁言", "ban": "删除+封禁", "delete_only": "删除"}
    lines = [
        "📋 本群阶梯处置回执（最近 8 条）",
        "仅完整成功且处于累计窗口内的处置才计入下一阶，旧版记录未核实、不计数；不自动重放。",
        "累计窗口：" + " / ".join(f"{states[k]} {v}" for k, v in stats.items()),
    ]
    for uid, mid, stamp, action, outcome, warned, deleted, punishment in engine.mod_v22.tier_receipts(cid):
        when = time.strftime("%m-%d %H:%M UTC", time.gmtime(stamp))
        lines.append(f"用户 {uid} · 消息 #{mid} · {when} · {actions.get(action, action)}：{states.get(outcome, '未知')}")
        if outcome != "legacy":
            lines.append(f"提醒 {states.get(warned, '未知')} / 原消息删除 {states.get(deleted, '未知')} / "
                         f"封禁或禁言 {states.get(punishment, '未知')}")
    rows = [[InlineKeyboardButton("刷新", callback_data=f"mv22:{cid}:tier_receipts")],
            [InlineKeyboardButton("⬅️ 返回审核与风控", callback_data=f"mv22:{cid}:home")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _samples(engine, cid: int, note: str = ""):
    store = engine.mod_v22

    def b(label, action):
        return InlineKeyboardButton(label, callback_data=f"mv22:{cid}:{action}")

    samples = store.selected_samples(cid)
    rows = [
        [b("添加正常样本", "sample_ok"), b("添加广告样本", "sample_spam")],
        [b("运行比较", "sample_run"), b("删除样本", "sample_delete")],
        [b("刷新", "samples"), b("取消输入", "cancel")],
        [b("⬅️ 返回审核与风控", "home")],
    ]
    lines = [
        "🧪 审核样本测试（不读取群历史，不执行处罚）",
        f"样本 {len(samples)}/{MAX_SAMPLES} 个。仅限脱敏材料；开启 AI 时，运行比较会把样本送至已配置模型。",
    ]
    lines.extend(f"#{ident} {'广告' if label else '正常'}：{sample[:70]}" for ident, sample, label in samples)
    runs = store.sample_history(cid)
    if runs:
        curr_model, cutoff, snapshot, _ = runs[0]
        current = json.loads(snapshot)
        older = {int(x[0]): x[1:] for x in json.loads(runs[1][2])} if len(runs) > 1 else {}
        correct = sum(score is not None and (int(score >= cutoff) == expected) for _, expected, score in current)
        lines.append(f"上次：{curr_model} / 阈值 {cutoff} / 正确 {correct}/{len(current)}")
        for ident, expected, score in current:
            old = older.get(ident)
            now_ok = score is not None and int(score >= cutoff) == expected
            old_cutoff = runs[1][1] if len(runs) > 1 else cutoff
            old_ok = old is not None and old[1] is not None and int(old[1] >= old_cutoff) == old[0]
            shift = "（由正确变为误判）" if old_ok and score is not None and not now_ok else ""
            lines.append(f"#{ident}：{'失败 / 未计为正常' if score is None else str(score) + ' 分'}{shift}")
    if note:
        lines.extend(["", note])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _authorized(engine, bot, cid, sender, module="review") -> bool:
    if not (
        -(1 << 63) <= cid < 0 and sender and not getattr(sender, "is_bot", False)
        and engine.storage.has_group(cid) and engine.is_group_allowed(cid)
    ):
        return False
    try:
        member = await bot.get_chat_member(cid, sender.id)
    except TelegramError:
        return False
    return (
        member.status == ChatMemberStatus.OWNER
        or (member.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(member, "can_restrict_members", False)))
    ) and await module_allowed(engine, bot, cid, sender.id, module, member=member, require_restrict=True)


def _text_records(engine, cid):
    records = engine.storage.conn.execute(
        "SELECT reason FROM action_logs WHERE chat_id=? AND trigger_type='text_evidence_review' "
        "AND created_at>=? ORDER BY id DESC LIMIT 8", (cid, time.time()-7*86400)).fetchall()
    text = "文本风险复核记录（近7天最新8条；不是处置结果）\n" + ("\n".join(
        str(row[0])[:260] for row in records) or "暂无")
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton("刷新", callback_data=f"mv22:{cid}:text_records")],
        [InlineKeyboardButton("⬅️ 返回审核与风控", callback_data=f"mv22:{cid}:home")]])


async def handle_start(update, context) -> bool:
    args = list(getattr(context, "args", ()) or [])
    if len(args) != 1 or not re.fullmatch(r"mv22[tx]?_\d{1,19}", args[0]):
        return False
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    sender = getattr(update, "effective_user", None)
    receipts = args[0].startswith("mv22t_")
    cid = -int(args[0].split("_", 1)[1])
    if not msg or msg.chat.type != ChatType.PRIVATE:
        return False
    engine = context.application.bot_data["engine"]
    if not await _authorized(engine, context.bot, cid, sender):
        await msg.reply_text("此面板仅限有管理权限的用户使用。")
        return True
    if args[0].startswith("mv22x_"):
        text, keyboard = _text_records(engine, cid)
    else:
        text, keyboard = _tier_receipts(engine, cid) if receipts else _samples(engine, cid)
    await msg.reply_text(text, reply_markup=keyboard)
    return True


async def handle_panel(update, context) -> None:
    q = update.callback_query
    match = _MV22_PATTERN.fullmatch(q.data or "")
    if not match or not q.message:
        return
    cid, action = int(match[1]), match[2]
    engine = context.application.bot_data["engine"]
    store = engine.mod_v22
    private = q.message.chat.type == ChatType.PRIVATE
    if (
        ((private and q.message.chat.id != q.from_user.id) or (not private and q.message.chat.id != cid))
        or not await _authorized(engine, context.bot, cid, q.from_user,
            "config" if action in {"raid", "escalation", "high_risk_direct", "raid_clear", "raid_fields", "tiers", *TEXT_FLAGS} else "review")
    ):
        await q.answer("没有权限", show_alert=True)
        return
    if (action.startswith("sample") or action in {"cancel", "tier_receipts", "text_records"}) and not private:
        await q.answer("请在私聊中操作", show_alert=True)
        return
    if not pilot_moderation(engine, cid) and action not in {"home", "samples", "cancel", "sample_delete", "tier_receipts", "text_records"}:
        await q.answer("此群未开放该功能。请在试点面板启用。", show_alert=True)
        return
    await q.answer()
    if not await _authorized(engine, context.bot, cid, q.from_user,
            "config" if action in {"raid", "escalation", "high_risk_direct", "raid_clear", "raid_fields", "tiers", *TEXT_FLAGS} else "review"):
        return
    if action == "tier_receipts":
        text, keyboard = _tier_receipts(engine, cid)
        try:
            await q.edit_message_text(text, reply_markup=keyboard)
        except TelegramError:
            pass
        return
    note = ""
    if action in {"home", "samples"}:
        key=(q.message.chat.id,q.from_user.id)
        pending=store.pending.get(key)
        if pending and pending[0]==cid:
            store.pending.pop(key,None)
    if action == "text_records":
        text, keyboard = _text_records(engine, cid)
        try:
            await q.edit_message_text(text, reply_markup=keyboard)
        except TelegramError:
            pass
        return
    if action in TEXT_FLAGS:
        new = 1 - store.settings(cid)[action]
        store.set(cid, action, new)
        engine.text_evidence.clear(cid)
        note = f"已保存：{TEXT_LABELS[action]}{'开启' if new else '关闭'}。仅人工复核。"
    elif action in {"raid", "escalation", "high_risk_direct", "ocr", "qr", "image_sim", "document_scan"}:
        new = 1 - store.settings(cid)[action]
        available = media_support()
        if new and ((action == "ocr" and not available[0]) or (action == "qr" and not available[1])):
            note = "系统未安装识别工具（Docker 镜像预装）。"
        else:
            store.set(cid, action, new)
            note = ("已保存：明确高风险广告跳过首次提醒" + ("开启。" if new else "关闭。")
                    if action == "high_risk_direct" else "已保存。")
    elif action == "image_clearask":
        try:
            await q.edit_message_text("确认清除本群相似图特征？其他群与历史审核记录不受影响。",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("确认清除", callback_data=f"mv22:{cid}:image_clear"),
                    InlineKeyboardButton("取消", callback_data=f"mv22:{cid}:home")]]))
        except TelegramError:
            pass
        return
    elif action == "image_clear":
        cleared = engine.media_evidence.clear(cid)
        # Bump group policy revision so a concurrent old /adimage confirmation cannot reseed.
        engine.invalidate_audit_cache(cid)
        note = f"已清除本群 {cleared} 张图像特征。"
    elif action == "raid_clear":
        store.clear_raid(cid)
        note = "本轮群守护已结束。"
    elif action == "raid_fields":
        prompt = await q.message.reply_text("回复「入群人数 统计秒数 持续分钟」，例如：8 60 15。仅响应发起者。", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消并返回",callback_data=f"mv22:{cid}:home")]]))
        _draft(store, q.from_user.id, q.message.chat.id, cid, action, getattr(prompt,"message_id",None))
        return
    elif action == "tiers":
        prompt = await q.message.reply_text("回复「累计小时 禁言分钟 达到几次允许封禁」，例如：48 30 3。仅响应发起者。", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消并返回",callback_data=f"mv22:{cid}:home")]]))
        _draft(store, q.from_user.id, q.message.chat.id, cid, action, getattr(prompt,"message_id",None))
        return
    elif action in {"sample_ok", "sample_spam", "sample_delete"}:
        prompt = ("发送样本编号（纯数字）。不会影响已经发生的历史处置。" if action == "sample_delete"
                  else f"发送已脱敏的文本（{MAX_SAMPLE_LEN} 字以内；运行测试才发给已配置的模型）。")
        await q.message.reply_text(prompt, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消并返回样本测试",callback_data=f"mv22:{cid}:cancel")]]))
        _draft(store, q.from_user.id, q.message.chat.id, cid, action)
        return
    elif action == "cancel":
        key=(q.message.chat.id,q.from_user.id)
        pending=store.pending.get(key)
        if pending and pending[0]==cid:
            store.pending.pop(key,None)
        note = "已取消本群输入。"
    elif action == "sample_run":
        text, keyboard = _samples(engine, cid, "正在测试，请稍等。")
        try:
            await q.edit_message_text(text, reply_markup=keyboard)
        except TelegramError:
            pass
        note = await run_samples(engine, context.bot, cid, q.from_user)
    view = _samples(engine, cid, note) if private and (action.startswith("sample") or action == "cancel") else _home(engine, cid, context.bot, note)
    try:
        await q.edit_message_text(view[0], reply_markup=view[1])
    except TelegramError:
        pass


async def run_samples(engine, bot, cid: int, admin) -> str:
    store = engine.mod_v22
    if cid in store.sample_runs or len(store.sample_runs) >= 2:
        return "已有测试在运行，请稍等。"
    if not await _authorized(engine, bot, cid, admin) or not pilot_moderation(engine, cid):
        return "权限或试点设置已变化，已停止。"
    samples = store.selected_samples(cid)
    if not samples:
        return "请先添加正常和广告样本。"
    if cid in store.sample_runs or len(store.sample_runs) >= 2:
        return "已有测试在运行，请稍等。"
    store.sample_runs.add(cid)
    model = (str(engine.llm.model)[:100] if engine.llm.is_configured else "本地规则")
    gs = engine.get_group_settings(cid)
    used_ai = engine.llm.is_configured
    results = []
    try:
        async with asyncio.timeout(90):
            for ident, sample, label in samples:
                if not pilot_moderation(engine, cid):
                    return "试点已暂停，本轮结果不保存。"
                if not await _authorized(engine, bot, cid, admin):
                    return "管理员权限已撤销，本轮结果不保存。"
                if used_ai != engine.llm.is_configured or (used_ai and str(engine.llm.model)[:100] != model):
                    return "模型在测试中途发生变化，本轮结果不保存。"
                normalized, flags = normalize_and_detect_obfuscation(sample)
                xr = MessageXRay(
                    text=sample, normalized_text=normalized, obfuscation_flags=flags,
                    plain_urls=re.findall(r"https?://[^\s]+", normalized, re.IGNORECASE)[:10],
                )
                if used_ai:
                    try:
                        verdict = await engine.llm.classify(
                            summary_text=xr.format_content_only_for_ai(vision_attached=False),
                            group_topic=gs.group_topic, image_data_url=None, allow_vision=False, chat_id=cid,
                        )
                        score = verdict.score
                    except Exception:
                        score = None
                else:
                    score = evaluate_basic_rules(xr, {}, pure_content_only=True).score
                results.append((ident, label, score))
    except TimeoutError:
        return "样本测试超时，本轮结果不保存。"
    finally:
        store.sample_runs.discard(cid)
    if not await _authorized(engine, bot, cid, admin):
        return "管理员权限已撤销，本轮结果不保存。"
    store.save_run(cid, model, gs.spam_score, results)
    return "已完成测试；本轮未执行任何处罚。"


async def consume_panel_input(update, context) -> bool:
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    sender = getattr(update, "effective_user", None)
    if not msg or not sender or not msg.text:
        return False
    engine = context.application.bot_data["engine"]
    store = engine.mod_v22
    key = (msg.chat.id, sender.id)
    data = store.pending.get(key)
    if not data:
        return False
    cid, action, expires, prompt_id = data
    if expires < time.time():
        store.pending.pop(key, None)
        return False
    if prompt_id is not None and getattr(getattr(msg,"reply_to_message",None),"message_id",None) != prompt_id:
        return False
    if (not await _authorized(engine, context.bot, cid, sender, "config" if action in {"raid_fields","tiers"} else "review")
            or (action != "sample_delete" and not pilot_moderation(engine, cid))):
        store.pending.pop(key, None)
        return False
    if msg.chat.type != ChatType.PRIVATE:
        engine.mark_command_handled(msg.chat.id, msg.message_id)
    raw = msg.text.strip()
    try:
        if action in {"raid_fields", "tiers"}:
            nums = [int(n) for n in raw.split()]
            a, b, c = nums
            fields = (("join_count", a), ("join_window", b), ("raid_seconds", c * 60)) if action == "raid_fields" else (
                ("strike_hours", a), ("mute_minutes", b), ("ban_after", c))
            if not all(_CONFIG[k][1] <= v <= _CONFIG[k][2] for k, v in fields):
                raise ValueError("out-of-bounds")
            if action == "raid_fields" and (store.active_raid(cid) or store.active_raid(cid, shadow=True)):
                await msg.reply_text("当前群守护生效中，请先结束本轮或等它到期再改参数。")
                store.pending.pop(key, None)
                return True
            for k, v in fields:
                store.set(cid, k, v)
            note = "已保存。"
        elif action == "sample_delete":
            note = "已删除。" if store.delete_sample(cid, int(raw)) else "没有该编号的样本。"
        else:
            note = ("已保存样本。" if store.add_sample(cid, raw, 1 if action == "sample_spam" else 0)
                    else f"达到上限 {MAX_SAMPLES}。")
    except (ValueError, OverflowError):
        hints = (
            "范围：人数 3–100；统计 10–600 秒；持续 1–60 分钟。"
            if action == "raid_fields" else
            "范围：累计 1–336 小时；禁言 1–1440 分钟；封禁次数 3–10。"
            if action == "tiers" else
            f"检查输入；样本不能为空、重复或超过 {MAX_SAMPLE_LEN} 字。"
        )
        await msg.reply_text(hints)
        return True
    store.pending.pop(key, None)
    text, keyboard = (
        _samples(engine, cid, note) if msg.chat.type == ChatType.PRIVATE else _home(engine, cid, context.bot, note)
    )
    await msg.reply_text(text, reply_markup=keyboard)
    return True
