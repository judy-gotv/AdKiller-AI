"""Private Telegram operations panel: templates, readiness, backups and pilot rollout."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

from .module_roles import module_allowed
from .container_health import (
    HEARTBEAT, container_expected, heartbeat_status, persistent_mount, process_generation, read_sqlite,
)
from .ops_backup import make_backup, verify_latest
from .ops_alerts import OperationalAlerts, FILTERS as ALERT_FILTERS, center_view
from .ops_store import FEATURES, LABELS, ROLLOUT_LABELS, OpsStore

logger = logging.getLogger(__name__)
OPS_V22_PATTERN = r"^ox:"
_MAX_GROUP_ID = (1 << 63) - 1
_TTL = 300


def pilot_enabled(engine: Any, chat_id: int, feature: str) -> bool:
    """Fail closed for new behavior only; baseline paths should never use this gate."""
    ops = getattr(engine, "ops_v22", None)
    if ops is None or feature not in FEATURES:
        return False
    try:
        return engine.is_group_allowed(chat_id) and ops.store.enabled(chat_id, feature)
    except sqlite3.Error:
        return False


def _group_id(raw: str) -> int | None:
    if not re.fullmatch(r"-[1-9][0-9]{0,18}", raw):
        return None
    value = int(raw)
    return value if -_MAX_GROUP_ID <= value < 0 else None


def _button(label: str, action: str, chat_id: int, *args: Any) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=":".join(map(str, ("ox", action, chat_id, *args))))


def _pretty(value: Any) -> str:
    if value is None:
        return "旧值不受支持"
    if isinstance(value, bool):
        return "开" if value else "关"
    return {"ai": "AI 审核", "ban": "拦截", "off": "关闭", "allow": "允许"}.get(value, str(value))


@dataclass(frozen=True)
class _Preview:
    token: str
    source: int
    target: int
    template_id: int
    before: dict
    proposed: dict
    expires: float


class OpsV22:
    def __init__(self, engine: Any):
        self.engine = engine
        self.store = OpsStore(engine.storage.conn)
        if not getattr(engine, "ops_alerts", None):
            engine.ops_alerts = OperationalAlerts(engine)
        self.alerts = engine.ops_alerts
        self._prompts: dict[int, tuple[int, int, float]] = {}
        self._previews: dict[tuple[int, int], _Preview] = {}
        self._backup_lock = asyncio.Lock()
        self._backup_last = float("-inf")
        self._runtime: asyncio.Task | None = None
        self._cost_task: asyncio.Task | None = None
        self._extra_prompts = {}

    def db_path(self) -> Path | None:
        for _, name, filename in self.engine.storage.conn.execute("PRAGMA database_list"):
            if name == "main" and filename:
                return Path(filename)
        return None

    async def permitted(self, bot: Any, chat_id: int, uid: int) -> bool:
        # The ordinary Engine admin check may treat bot owners as administrators
        # even in a group where they are not members. Templates must not leak
        # source/target policy across Telegram's live group authority boundaries.
        if not self.engine.is_group_allowed(chat_id) or not self.engine.storage.has_group(chat_id):
            return False
        try:
            member = await asyncio.wait_for(bot.get_chat_member(chat_id, uid), timeout=6)
        except (TelegramError, TimeoutError):
            return False
        return (member.status == "creator" or (
            member.status == "administrator" and bool(getattr(member, "can_restrict_members", False))
        )) and await module_allowed(self.engine, bot, chat_id, uid, "config", member=member, require_restrict=True)

    def start_runtime(self, app: Any) -> None:
        if self._cost_task is None and getattr(getattr(self.engine,"ai_usage",None),"cost",None) is not None:
            self._cost_task = asyncio.create_task(self._cost_worker(app), name="adkiller-cost-alerts")
        if container_expected() and self._runtime is None:
            self._runtime = asyncio.create_task(self._heartbeat_worker(app), name="adkiller-health")

    async def _cost_tick(self,bot):
        from .group_migration import group_held
        cost=self.engine.ai_usage.cost
        for cid,period in list(cost.over_limits()):
            if not self.engine.is_group_allowed(cid) or not self.engine.storage.has_group(cid) or group_held(self.engine,cid):
                continue
            if self.alerts.record(cid,"ai_cost",resource=int(period.replace("-","")),reason="threshold") and cost.claim_notice(cid,period):
                await self.alerts.deliver(bot,cid,"ai_cost",reason="threshold")

    async def _cost_worker(self,app):
        while True:
            try:
                if app.running:
                    await self._cost_tick(app.bot)
            except Exception:
                logger.warning("AI 费用预警巡检失败，稍后继续")
            await asyncio.sleep(30)

    async def stop_runtime(self) -> None:
        if self._cost_task is not None:
            self._cost_task.cancel()
            try:
                await self._cost_task
            except asyncio.CancelledError:
                pass
            self._cost_task=None
        if self._runtime is None:
            return
        self._runtime.cancel()
        try:
            await self._runtime
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("容器就绪监控已停止")
        self._runtime = None
        try:
            HEARTBEAT.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _write_heartbeat(last_tg: float) -> bool:
        generation = process_generation(os.getpid())
        if generation is None:
            return False
        filename = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=".adkiller-health-", dir=HEARTBEAT.parent, delete=False
            ) as handle:
                filename = handle.name
                json.dump({
                    "pid": os.getpid(), "generation": generation, "ts": time.time(), "telegram": last_tg,
                }, handle)
            os.replace(filename, HEARTBEAT)
            return True
        finally:
            if filename:
                Path(filename).unlink(missing_ok=True)

    async def _heartbeat_worker(self, app: Any) -> None:
        last_probe = float("-inf")
        last_db_check = float("-inf")
        last_tg = 0.0
        while True:
            updater = getattr(app, "updater", None)
            if app.running and (updater is None or updater.running):
                started = time.monotonic()
                if started - last_probe >= 45:
                    last_probe = started
                    try:
                        if await asyncio.wait_for(app.bot.get_me(), timeout=8):
                            last_tg = time.time()
                    except (TelegramError, TimeoutError):
                        pass
                if started - last_db_check >= 600:
                    last_db_check = started
                    try:
                        source = self.db_path()
                        good = bool(source and await asyncio.to_thread(read_sqlite, source, full=True))
                    except (OSError, sqlite3.Error):
                        good = False
                    if good:
                        self.alerts.recover(0, "db")
                    else:
                        await self.alerts.report(app.bot, 0, "db")
                try:
                    if not self._write_heartbeat(last_tg):
                        raise OSError("process generation unavailable")
                except OSError:
                    logger.warning("无法更新容器就绪状态")
                    await self.alerts.report(app.bot, 0, "heartbeat")
                else:
                    self.alerts.recover(0, "heartbeat")
            await asyncio.sleep(15)

    @staticmethod
    async def _render(query: Any, text: str, rows: list[list[InlineKeyboardButton]]) -> None:
        try:
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    def home(self, chat_id: int, actor_id: int) -> tuple[str, list[list[InlineKeyboardButton]]]:
        group = self.engine.get_group_settings(chat_id)
        label = (group.chat_title or "本群")[:100]
        rows = [
            [_button("📋 审核配置模板", "templates", chat_id)],
            [_button("🩺 Docker / Telegram 自检", "health", chat_id)],
            [_button("🚨 功能异常告警中心", "alerts", chat_id, "cactive", 0)],
            [_button("💰 AI 费用估算与预警", "cost", chat_id, "day")],
            [_button("🧪 功能试点与本群暂停", "pilot", chat_id)],
        ]
        if self.engine.is_owner(actor_id):
            rows.append([_button("💾 私有备份与校验", "backup", chat_id)])
        rows.append([InlineKeyboardButton("⬅️ 运维与权限", callback_data=f"cfg:cat_ops:{chat_id}"),
                     InlineKeyboardButton("主面板", callback_data=f"cfg:open:{chat_id}")])
        return f"⚙️ 运维工具 · {label}\n\n此面板仅在私聊内使用。", rows

    def _template_menu(self, chat_id: int, uid: int, notice: str = ""):
        intro = "📋 审核配置模板\n\n只保存审核开关和阈值，不带白名单成员、日志接收人、群资料、商城、凭据或活动。"
        intro += "\n在目标群打开此面板、选模板预览差异，再确认应用。需同时保有来源和目标群的管理权限。"
        rows = [[_button("从本群保存为模板", "save", chat_id)]]
        for template_id, name in self.store.list_templates(uid):
            rows.append([
                _button(name, "preview", chat_id, template_id),
                _button("删除", "delshow", chat_id, template_id),
            ])
        rows.append([_button("⬅️ 返回运维", "home", chat_id)])
        return f"{intro}\n\n{notice}".strip(), rows

    def _pilot_menu(self, chat_id: int, uid: int):
        rows = []
        for feature, display in FEATURES.items():
            mode = self.store.mode(feature)
            _, paused = self.store.group_flags(chat_id, feature)
            flag = "本群暂停" if paused else "本群可用" if self.store.enabled(chat_id, feature) else "本群不可用"
            rows.append([_button(f"{display} · {ROLLOUT_LABELS[mode]} · {flag}", "feature", chat_id, feature)])
        rows.append([_button("⬅️ 返回运维", "home", chat_id)])
        intro = (
            "🧪 功能试点\n\n试点仅允许所有者明确放行的群，开放允许已授权群，关闭则全局停用。"
            "\n本群暂停优先于全局设置。棋牌与世界默认开放，仍可单群暂停；其他功能准入只是允许使用，不会替本群开启自动功能。"
            "\n现有旧版功能不受这些试点开关影响。"
        )
        return intro, rows

    def _feature_menu(self, chat_id: int, uid: int, feature: str):
        mode = self.store.mode(feature)
        admitted, paused = self.store.group_flags(chat_id, feature)
        rows = [[_button("恢复跟随试点" if paused else "暂停本群", "pause" if not paused else "resume", chat_id, feature)]]
        if self.engine.is_owner(uid):
            rows.append([
                _button(f"{'✓ ' if option == mode else ''}{label}", "policy", chat_id, feature, option)
                for option, label in ROLLOUT_LABELS.items()
            ])
            rows.append([
                _button(
                    "撤销本群试点准入" if admitted else "允许本群试点",
                    "deny" if admitted else "admit", chat_id, feature,
                )
            ])
        rows.append([_button("⬅️ 返回试点列表", "pilot", chat_id)])
        return (
            f"🧪 {FEATURES[feature]}\n\n"
            f"全局：{ROLLOUT_LABELS[mode]}\n本群试点准入：{'是' if admitted else '否'}\n"
            f"本群暂停：{'是' if paused else '否'}\n"
            f"实际状态：{'可用' if self.store.enabled(chat_id, feature) else '不可用'}",
            rows,
        )

    async def health(self, bot: Any, chat_id: int) -> str:
        source = self.db_path()
        # Verify against the real API; never send a message to test permissions.
        bot_id = getattr(bot, "id", None)
        if not bot_id:
            try:
                bot_id = (await asyncio.wait_for(bot.get_me(), timeout=5)).id
            except (TelegramError, TimeoutError):
                pass
        async def group_rights():
            if not bot_id:
                return None
            try:
                return await asyncio.wait_for(bot.get_chat_member(chat_id, bot_id), timeout=5)
            except (TelegramError, TimeoutError):
                return None
        rights, sqlite_ok = await asyncio.gather(
            group_rights(),
            asyncio.to_thread(read_sqlite, source, full=True) if source else asyncio.sleep(0, result=False),
        )
        if sqlite_ok:
            self.alerts.recover(0, "db")
        else:
            await self.alerts.report(bot, 0, "db")
        mount = persistent_mount(source) if source else False
        is_container = container_expected()
        running, telegram_ok = heartbeat_status()
        check = lambda ok: "✅ 正常" if ok else "⚠️ 未通过"
        if rights is None:
            rights_lines = ["• Telegram 群权限：⚠️ 无法实时查询"]
        else:
            rights_lines = [
                f"• Telegram 实时查询：{check(True)}",
                f"• 群消息删除：{check(bool(getattr(rights, 'can_delete_messages', False)) or rights.status == 'creator')}",
                f"• 限制成员：{check(bool(getattr(rights, 'can_restrict_members', False)) or rights.status == 'creator')}",
                f"• 固定公告：{check(bool(getattr(rights, 'can_pin_messages', False)) or rights.status == 'creator')}",
            ]
        lines = [
            "🩺 部署自检",
            "",
            f"• Bot 轮询心跳：{check(running) if is_container else '非容器部署；不检查容器心跳'}",
            f"• Telegram API 近期探测：{check(telegram_ok) if is_container else '见实时群权限查询'}",
            f"• SQLite 快速完整性检查：{check(sqlite_ok)}",
            f"• 数据目录持久挂载：{'✅ 已检测到' if mount is True else '⚠️ 未检测到独立挂载' if mount is False else '未知（平台不提供挂载信息）'}",
            *rights_lines,
        ]
        if mount is not True and is_container:
            lines.append("\n容器删除前请检查数据目录是否挂载到宿主机或持久卷。")
        return "\n".join(lines)

    @staticmethod
    def _backup_menu(chat_id: int, notice: str = ""):
        return (
            "💾 私有备份\n\n快照仅保存在服务器的数据目录，不通过 Telegram 传输。"
            "\n备份包含 SQLite 群数据及审核配置。不复制 .env，并排除内置 AI 配置凭据；数据库仍可能含成员记录、审核内容和商城兑换码，请勿共享。"
            "\n备份后即时验证数据库与配置是否一致，不覆盖在线数据。最多保留 20 份，满后需在服务器归档旧文件。"
            + (f"\n\n{notice}" if notice else ""),
            [
                [_button("创建并校验快照", "backupask", chat_id)],
                [_button("校验最新快照", "verify", chat_id)],
                [_button("⬅️ 返回运维", "home", chat_id)],
            ],
        )

    async def _backup_operation(self, chat_id: int, action: str, bot=None):
        source = self.db_path()
        if not source:
            if bot is not None:
                await self.alerts.report(bot, 0, "backup", resource=1 if action=="backupdo" else 2)
            else:
                self.alerts.record(0, "backup", resource=1 if action=="backupdo" else 2)
            return self._backup_menu(chat_id, "没有可备份的文件数据库。")
        if self._backup_lock.locked():
            return self._backup_menu(chat_id, "已有一次快照操作在运行。")
        async with self._backup_lock:
            if action == "backupdo":
                if time.monotonic() - self._backup_last < 60:
                    return self._backup_menu(chat_id, "创建快照太频繁，请稍后重试。")
                self._backup_last = time.monotonic()
            resource = 1 if action=="backupdo" else 2
            async def record_failure(reason="failed"):
                if bot is not None:
                    await self.alerts.report(bot,0,"backup",resource=resource,reason=reason)
                else:
                    self.alerts.record(0,"backup",resource=resource,reason=reason)
            try:
                run = make_backup if action == "backupdo" else verify_latest
                result = await asyncio.to_thread(run, source)
            except FileNotFoundError:
                await record_failure("failed")
                return self._backup_menu(chat_id, "找不到数据库或备份文件。")
            except PermissionError:
                await record_failure("permission")
                return self._backup_menu(chat_id, "备份目录或文件不是仅当前系统用户可访问，请检查服务器权限。")
            except (OSError, sqlite3.Error, ValueError):
                await record_failure("failed")
                return self._backup_menu(chat_id, "创建或校验失败。请检查空间、备份份数、数据目录与备份是否完整。")
            if not result:
                return self._backup_menu(chat_id, "尚无快照。")
            name, groups = result
            self.alerts.recover(0,"backup",resource=resource)
            return self._backup_menu(chat_id, f"✅ 校验通过：{name}（{groups} 个群配置）。")

    def _cost_model(self,route):
        client=self.engine.llm if route=="primary" else self.engine.llm.backup
        return getattr(client,"model","") if client else ""

    def _cost_view(self,cid,period="day",notice=""):
        from .ai_cost import CURRENCIES, fmt
        from .ai_usage import utc_day
        cost=self.engine.ai_usage.cost
        day=utc_day()
        text=cost.report(cid,day if period=="day" else day[:7])
        if notice:
            text=notice+"\n"+text
        rows=[[_button("今日","cost",cid,"day"),_button("本月","cost",cid,"month")]]
        for route,label in (("primary","主"),("backup","备")):
            model=self._cost_model(route)
            rate=cost.rate(cid,route,model) if model else None
            safe="".join(c for c in model if c.isprintable())[:70]
            text+=f"\n{label}模型 {safe or '未配置'} 当前单价（每百万 Token）："+(f"输入 {fmt(rate[0])} / 输出 {fmt(rate[1])}" if rate is not None else "未设")
            if model:
                rows.append([_button(f"设置{label}模型输入/输出单价","costrate",cid,route)])
        rows += [[_button(c,"costcur",cid,c) for c in sorted(CURRENCIES)],
                 [_button("每日金额预警","costlimit",cid,"daily"),_button("每月金额预警","costlimit",cid,"monthly")],
                 [_button("返回运维","home",cid)]]
        return text,rows

    async def _extra_prompt(self,query,cid,uid,kind,prompt,extra=None):
        sent=await query.message.reply_text(prompt,reply_markup=ForceReply(selective=True))
        self._bounded_store(self._extra_prompts,uid,(cid,sent.message_id,time.monotonic()+_TTL,kind,extra))

    async def callback(self, update: Any, context: Any) -> None:
        query = update.callback_query
        if not query or not query.from_user or not query.message:
            return
        fields = (query.data or "").split(":")
        cid = (0 if fields[2]=="0" and fields[1] in {"alerts","alertack","alertnotify"}
               else _group_id(fields[2])) if len(fields) >= 3 else None
        if cid is None or len(fields) > 5:
            await query.answer("入口无效。", show_alert=True)
            return
        _, action, _cid, *args = fields
        uid, chat = query.from_user.id, query.message.chat
        if chat.type != "private" and (chat.id != cid or action != "home"):
            await query.answer("请在机器人私聊中使用这个面板。", show_alert=True)
            return
        if cid==0 and (chat.type!="private" or chat.id!=uid or not self.engine.is_owner(uid)):
            await query.answer("全局异常仅主人私聊可见。", show_alert=True)
            return
        if cid!=0 and not await self.permitted(context.bot, cid, uid):
            await query.answer("需要当前群的管理成员权限。", show_alert=True)
            return
        if chat.type != "private":
            uname = getattr(context.bot, "username", "") or ""
            if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname):
                await query.answer("暂时无法取得机器人私聊入口。", show_alert=True)
                return
            await query.answer()
            await self._render(query, "⚙️ 运维功能只在私聊显示。打开后将重新确认本群权限。", [
                [InlineKeyboardButton("打开本群运维私聊", url=f"https://t.me/{uname}?start=ops_n{-cid}")],
                [InlineKeyboardButton("⬅️ 返回本群设置", callback_data=f"cfg:open:{cid}")],
            ])
            return
        if chat.id != uid:
            await query.answer("入口无效。", show_alert=True)
            return
        if action in {"backup", "backupask", "backupdo", "verify", "policy", "policyok", "admit", "deny"} and not self.engine.is_owner(uid):
            await query.answer("这个操作只允许机器人所有者。", show_alert=True)
            return
        if action in {"alerts","alertack","alertnotify"} and (len(args)!=2 or args[0][:1] not in {"c","g"}
                or (args[0].startswith("g") and not self.engine.is_owner(uid))
                or (cid==0 and not args[0].startswith("g"))):
            await query.answer("入口无效或全局异常仅主人可见。", show_alert=True)
            return
        await query.answer()

        if action in {"home","templates","cost","alerts","pilot"}:
            for prompts in (self._prompts,self._extra_prompts):
                pending=prompts.get(uid)
                if pending and pending[0]==cid:
                    prompts.pop(uid,None)
        if action == "home":
            text, rows = self.home(cid, uid)
        elif action in {"alerts","alertack","alertnotify"} and len(args)==2:
            scope=args[0][:1]
            owner=self.engine.is_owner(uid)
            if scope not in {"c","g"} or (scope=="g" and not owner) or (cid==0 and scope!="g"):
                await query.answer("全局异常仅主人可见。",show_alert=True)
                return
            alert_cid=0 if scope=="g" else cid
            notice=""
            try:
                if action=="alerts" and args[0][1:] in ALERT_FILTERS and re.fullmatch(r"[0-9]{1,3}",args[1]):
                    filtr,offset=args[0][1:],int(args[1])
                elif action=="alertack" and args[0]==scope and re.fullmatch(r"[0-9]{1,18}",args[1]):
                    done=self.alerts.acknowledge(alert_cid,int(args[1]),uid)
                    notice="✅ 已确认；底层异常仍待恢复。" if done else "记录不存在、已确认或已恢复，未变更。"
                    filtr,offset="active",0
                elif action=="alertnotify" and args[0]==scope and args[1] in {"on","off"}:
                    if scope=="c" and args[1]=="on":
                        target=self.alerts.recipient(cid)
                        if not target:
                            notice="未开启：请先绑定独立运维接收人。"
                        elif not await self.alerts.recipient_allowed(context.bot,cid,target) or not await self.permitted(context.bot,cid,uid) or self.alerts.recipient(cid)!=target:
                            notice="未开启：接收人权限无法核实或配置已变化。"
                        else:
                            self.alerts.set_notify(alert_cid,True)
                            notice="✅ 已开启私信提醒。"
                    else:
                        self.alerts.set_notify(alert_cid,args[1]=="on")
                        notice="✅ 已保存私信提醒设置。"
                    filtr,offset="active",0
                else:
                    return
            except sqlite3.Error:
                self.alerts._problem()
                notice="数据库写入失败，未确认保存。"
                filtr,offset="active",0
            text,rows=center_view(self.alerts,cid,alert_cid,owner,filtr,offset,notice)
        elif action in {"alertself","alertbind","alertclear"} and cid<0 and not args:
            from .group_migration import group_held
            if group_held(self.engine,cid):
                return
            if action=="alertbind":
                await self._extra_prompt(query,cid,uid,"recipient","请回复目标管理员的正整数 Telegram ID（须已私聊机器人且有当前配置权限）。绑定不会自动开启运维私信。")
                return
            if action=="alertself" and not await self.alerts.recipient_allowed(context.bot,cid,uid):
                notice="未绑定：未核实当前配置权限。"
            elif not await self.permitted(context.bot,cid,uid):
                return
            elif group_held(self.engine,cid):
                return
            else:
                self.alerts.bind(cid,uid if action=="alertself" else 0)
                notice="✅ 已绑定本人；私信提醒关闭，请按需开启。" if action=="alertself" else "✅ 已清除接收人；私信关闭。"
            text,rows=center_view(self.alerts,cid,cid,self.engine.is_owner(uid),notice=notice)
        elif action in {"cost","costcur","costrate","costlimit"} and cid<0 and len(args)==1:
            from .group_migration import group_held
            if group_held(self.engine,cid):
                return
            arg=args[0]
            if action=="cost" and arg in {"day","month"}:
                text,rows=self._cost_view(cid,arg)
            elif action=="costcur":
                try:
                    self.engine.ai_usage.cost.set_currency(cid,arg)
                    notice="✅ 已保存币种。"
                except ValueError as exc:
                    notice=str(exc)
                text,rows=self._cost_view(cid,notice=notice)
            elif action=="costrate" and arg in {"primary","backup"}:
                model=self._cost_model(arg)
                if not model:
                    return
                await self._extra_prompt(query,cid,uid,"rate","回复两个数：输入单价 输出单价（每百万 Token，最多6位小数，允许0）。单价仅影响新请求。",(arg,model))
                return
            elif action=="costlimit" and arg in {"daily","monthly"}:
                await self._extra_prompt(query,cid,uid,"limit","回复金额（0=关闭；最多6位小数）。预警而非硬限额，不停止审核。",arg)
                return
            else:
                return
        elif action == "templates":
            text, rows = self._template_menu(cid, uid)
        elif action == "save":
            sent = await query.message.reply_text(
                "请回复这条消息输入模板名（最多 36 字，5 分钟内有效）。只会保存本群当前的审核规则。",
                reply_markup=ForceReply(selective=True),
            )
            self._bounded_store(self._prompts, uid, (cid, sent.message_id, time.monotonic() + _TTL))
            return
        elif action in {"preview", "delshow", "delete"} and len(args) == 1 and re.fullmatch(r"[0-9]{1,18}", args[0]):
            template_id = int(args[0])
            if action == "delete":
                self.store.delete_template(template_id, uid)
                text, rows = self._template_menu(cid, uid, "已删除模板。")
            elif action == "delshow":
                text = "仅删除这份快照模板；不会撤销已经应用到群的设置。"
                rows = [[_button("确认删除", "delete", cid, template_id), _button("取消", "templates", cid)]]
            else:
                text, rows = await self._preview(context.bot, cid, uid, template_id)
        elif action == "apply" and len(args) == 1:
            text, rows = await self._apply(context.bot, cid, uid, args[0])
        elif action == "health":
            text = await self.health(context.bot, cid)
            rows = [[_button("重新检查", "health", cid), _button("⬅️ 返回运维", "home", cid)]]
        elif action == "backup":
            text, rows = self._backup_menu(cid)
        elif action == "backupask":
            text = "创建一份服务器本地快照并验证，不会发送任何文件或替换在线数据。"
            rows = [[_button("确认创建", "backupdo", cid), _button("取消", "backup", cid)]]
        elif action in {"backupdo", "verify"}:
            text, rows = await self._backup_operation(cid, action, context.bot)
        elif action == "pilot":
            text, rows = self._pilot_menu(cid, uid)
        elif action in {"policy", "policyok"} and len(args) == 2 and args[0] in FEATURES and args[1] in ROLLOUT_LABELS:
            feature, desired = args
            if action == "policyok":
                self.store.set_rollout(feature, desired)
                text, rows = self._feature_menu(cid, uid, feature)
            else:
                text = (
                    f"确认将「{FEATURES[feature]}」的全局策略设为「{ROLLOUT_LABELS[desired]}」？\n"
                    "此操作影响这个机器人管理的所有群，不会覆盖各群的暂停或独立功能设置。"
                )
                rows = [[_button("确认更改全局", "policyok", cid, feature, desired),
                         _button("取消", "feature", cid, feature)]]
        elif action in {"feature", "pause", "resume", "admit", "deny"} and len(args) == 1 and args[0] in FEATURES:
            feature = args[0]
            if action in {"pause", "resume"}:
                self.store.set_group_flag(cid, feature, "paused", action == "pause")
            elif action in {"admit", "deny"}:
                self.store.set_group_flag(cid, feature, "admitted", action == "admit")
            text, rows = self._feature_menu(cid, uid, feature)
        else:
            return
        await self._render(query, text, rows)

    @staticmethod
    def _bounded_store(mapping: dict, key: Any, item: Any) -> None:
        if len(mapping) >= 500 and key not in mapping:
            mapping.pop(next(iter(mapping)))
        mapping[key] = item

    async def _preview(self, bot: Any, target: int, uid: int, template_id: int):
        item = self.store.template(template_id, uid)
        if item is None or not await self.permitted(bot, item[0], uid):
            return self._template_menu(target, uid, "模板不可用，或你已不再管理来源群。")
        current = self.store.settings(target)
        if current is None:
            return self._template_menu(target, uid, "找不到目标群设置。")
        source, name, proposed = item
        changed = [f"• {LABELS[key]}：{_pretty(current.get(key))} → {_pretty(val)}"
                   for key, val in proposed.items() if val != current.get(key)]
        if not changed:
            return self._template_menu(target, uid, "当前群与该模板一致，没有要应用的改动。")
        token = secrets.token_hex(8)
        record = _Preview(token, source, target, template_id, current, proposed, time.monotonic() + _TTL)
        self._bounded_store(self._previews, (uid, target), record)
        title = self.engine.get_group_settings(target).chat_title or "本群"
        return (
            "\n".join([f"🧾 模板差异：{name} → {title[:100]}", "", *changed,
                       "", "可能改变自动审核动作。仅变更以上设置，5 分钟内确认。"]),
            [[_button("确认应用以上变更", "apply", target, token), _button("取消", "templates", target)]],
        )

    async def _apply(self, bot: Any, target: int, uid: int, token: str):
        record = self._previews.get((uid, target))
        if record is None or len(token) != 16 or record.token != token or time.monotonic() >= record.expires:
            return self._template_menu(target, uid, "此预览已失效，请重新生成。")
        if not await self.permitted(bot, record.source, uid) or not await self.permitted(bot, target, uid):
            return self._template_menu(target, uid, "群管理权限已变化，未修改设置。")
        if self._previews.get((uid, target)) is not record:
            return self._template_menu(target, uid, "此预览已经使用或被替换。")
        self._previews.pop((uid, target), None)
        saved = self.store.template(record.template_id, uid)
        if saved is None or saved[0] != record.source or saved[2] != record.proposed:
            return self._template_menu(target, uid, "模板已变更，未修改设置。")
        changed = self.store.apply_template(target, record.before, record.proposed)
        return self._template_menu(
            target, uid, "✅ 已应用预览中的审核设置。" if changed else "目标群设置已变化，请重新预览。"
        )

    async def receive(self, update: Any, context: Any) -> bool:
        msg, user = update.message, update.effective_user
        if not msg or not user or msg.chat.type != "private" or not isinstance(msg.text, str):
            return False
        extra=self._extra_prompts.get(user.id)
        reply=msg.reply_to_message
        if extra and reply and reply.message_id==extra[1] and msg.chat.id==user.id:
            self._extra_prompts.pop(user.id,None)
            cid,_,ends,kind,param=extra
            from .group_migration import group_held
            if time.monotonic()>=ends or group_held(self.engine,cid) or not await self.permitted(context.bot,cid,user.id):
                await msg.reply_text("设置请求已经失效。")
                return True
            from .ai_cost import amount,MAX_BUDGET
            try:
                if kind=="recipient":
                    raw=msg.text.strip()
                    if not re.fullmatch(r"[1-9][0-9]{0,18}",raw):
                        raise ValueError("请输入有效数字 ID")
                    target=int(raw)
                    if target>=2**63 or not await self.alerts.recipient_allowed(context.bot,cid,target) or not await self.permitted(context.bot,cid,user.id):
                        raise ValueError("无法核实接收人的当前管理权限")
                    if group_held(self.engine,cid):
                        raise ValueError("群迁移暂停配置")
                    self.alerts.bind(cid,target)
                elif kind=="rate":
                    route,model=param
                    if model!=self._cost_model(route):
                        raise ValueError("模型已变更，请重新设置")
                    ir,orr=map(amount,msg.text.split())
                    self.engine.ai_usage.cost.set_rate(cid,route,model,ir,orr)
                elif kind=="limit":
                    self.engine.ai_usage.cost.set_limit(cid,param,amount(msg.text.strip(),MAX_BUDGET))
                notice="✅ 已保存设置。"+("已关闭运维私信，请按需开启。" if kind=="recipient" else "")
            except ValueError as exc:
                notice="未保存：输入不合规或条件变化。"+str(exc)[:120]
            except sqlite3.Error:
                notice="未确认保存：数据库异常。"
            text,rows=(center_view(self.alerts,cid,cid,self.engine.is_owner(user.id),notice=notice) if kind=="recipient" else self._cost_view(cid,notice=notice))
            await msg.reply_text(text,reply_markup=InlineKeyboardMarkup(rows))
            return True
        record = self._prompts.get(user.id)
        reply = msg.reply_to_message
        if not record or not reply or reply.message_id != record[1]:
            return False
        self._prompts.pop(user.id, None)
        cid, _, ends = record
        if time.monotonic() >= ends or not await self.permitted(context.bot, cid, user.id):
            await msg.reply_text("设置请求已经失效。")
            return True
        try:
            self.store.save_template(cid, user.id, msg.text)
            text, rows = self._template_menu(cid, user.id, "✅ 已保存本群的审核规则。")
        except sqlite3.IntegrityError:
            text, rows = self._template_menu(cid, user.id, "这个模板名已存在，请换一个名字。")
        except ValueError:
            text, rows = self._template_menu(cid, user.id, "名称不合规、设置不受支持，或模板已达到 12 份上限。")
        await msg.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))
        return True


def _ops(context: Any) -> OpsV22 | None:
    engine = context.application.bot_data.get("engine")
    return getattr(engine, "ops_v22", None)


async def ops_v22_callback(update: Any, context: Any) -> None:
    ops = _ops(context)
    if ops is not None:
        await ops.callback(update, context)


async def ops_v22_input(update: Any, context: Any) -> bool:
    ops = _ops(context)
    receive = getattr(ops, "receive", None)
    return await receive(update, context) if callable(receive) else False


async def ops_v22_start(update: Any, context: Any) -> bool:
    args = getattr(context, "args", []) or []
    if len(args) != 1 or not args[0].startswith("ops_"):
        return False
    msg, actor, ops = update.message, update.effective_user, _ops(context)
    if not msg or not actor or msg.chat.type != "private" or msg.chat.id != actor.id or not ops:
        return True
    cid = _group_id("-" + args[0][5:]) if args[0].startswith("ops_n") else None
    if cid is None or not await ops.permitted(context.bot, cid, actor.id):
        if ops.engine.allow_dm_reply(actor.id):
            await msg.reply_text("无法打开运维面板。请从你当前管理的群中打开。")
        return True
    text, rows = ops.home(cid, actor.id)
    await msg.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))
    return True
