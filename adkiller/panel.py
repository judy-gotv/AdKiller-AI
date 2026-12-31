"""Interactive /config panel, /claim, /spam reports, /antiraid, and permission-checked callbacks."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import sqlite3
import time
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .module_roles import cfg_module, consume_role_input, message_allowed, module_allowed, open_roles, roles_store
from .updater import request_update

from . import __app_name__, __app_name_cn__, __version__
from .appeals import find_admin, show_appeals
from .branding import (
    DEFAULT_AVATAR_PATH,
    DEFAULT_BOT_DESC,
    DEFAULT_BOT_NAME,
    DEFAULT_BOT_SHORT_DESC,
    MAX_BOT_DESC_LEN,
    MAX_BOT_NAME_LEN,
    MAX_BOT_SHORT_DESC_LEN,
    apply_default_branding,
    format_branding_results,
    set_bot_description,
    set_bot_name,
    set_bot_profile_photo,
    set_bot_short_description,
    transcode_avatar_jpeg,
)
from .captcha import DEFAULT_UNMUTE_PERMS
from .cli_stats import trigger_label
from .guard import (
    ANNOUNCE_MAX_TEMPLATE_LEN,
    DEFAULT_ANNOUNCE_TEMPLATE,
    GuardEngine,
    _delete_later,
    format_delete_delay,
    format_delete_short,
    parse_delete_delay_input,
    render_ban_announcement,
)
from .llm import (
    mask_api_key,
    sanitize_url_for_display,
    validate_ai_base_url,
    validate_api_key,
    validate_model_name,
    vision_result_label,
)
from .storage import GroupSettings, LAYERED_REVIEW_LIMITS
from .xray import (
    analyze_profile_risk,
    extract_image_data_url,
    extract_xray,
    inspect_raw_message_fields,
)

logger = logging.getLogger("adkiller.panel")

_VIA_LABELS = {"ban": "直接秒封", "ai": "交给AI判", "off": "不拦截"}
_EXT_CH_LABELS = {"ai": "审核后由管理员决定封禁", "ban": "一律拦截", "allow": "放行跳过"}
_CYCLE_VIA = {"ban": "ai", "ai": "off", "off": "ban"}
_CYCLE_EXT_CH = {"ai": "ban", "ban": "allow", "allow": "ai"}
_CYCLE_SCORE = {70: 80, 80: 85, 85: 90, 90: 70}

_AI_PRESETS: dict[str, tuple[str, str, str]] = {
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-flash"),
    "openai": ("OpenAI", "https://api.openai.com/v1", "gpt-5-mini"),
    "gemini": (
        "Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "gemini-2.5-flash",
    ),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "google/gemini-2.5-flash"),
}


_validate_base_url = validate_ai_base_url
_validate_model_name = validate_model_name
_validate_api_key = validate_api_key


def build_start_dashboard(
    engine: GuardEngine, user_id: int, *, bot_username: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """Build Owner's private /start dashboard with 1-click AI config, branding & group buttons."""
    if not engine.llm.is_configured:
        model_display = "🛡 基础硬防模式（未配置 API Key）"
        vision_line = "ℹ️ 点击下方「🤖 配置 AI 接口 / API Key」即可解锁 AI 语义审核与识图"
    else:
        model_display = f"{engine.llm.model}（Key: {mask_api_key(engine.llm.api_key)}）"
        vision_line = engine.llm.vision_status()

    groups_all = [g for g in engine.storage.list_groups() if engine.is_group_allowed(g.chat_id)]
    groups_on = sum(1 for g in groups_all if g.enabled)
    td = engine.storage.get_today_metrics()
    reviews = engine.storage.first_review_summary()
    lt = engine.storage.get_lifetime_metrics()

    join_guard_on = engine.is_owner_only_join_enabled()
    join_guard_line = (
        "🔒 仅超管可拉群（陌生人拉入自动退群防白嫖）"
        if join_guard_on
        else "🔓 允许所有人拉群（已关闭防陌生人拉群）"
    )
    bot_link_line = f"• 机器人链接：https://t.me/{bot_username}\n" if bot_username else ""
    text = (
        f"🛡 欢迎使用 {__app_name_cn__} v{__version__}\n\n"
        f"{bot_link_line}"
        f"• 防护群组：共 {len(groups_all)} 个群（已开启 {groups_on} 个）| 今日杀广告 {td['bans']} / 累计 {lt['bans']}\n"
        f"• 拉群权限：{join_guard_line}\n"
        f"• 当前引擎：{model_display}\n"
        f"• 识图能力：{vision_line}\n"
        f"• CAS 黑库：{engine.cas.status()}\n"
        f"• 今日 CAS 请求：成功 {td['cas_successes']} / 失败 {td['cas_errors']}\n"
        f"• 首句审核（0.2.4 起累计）：进行中 {reviews['pending']} / 完成 {reviews['done']} / 失败 {reviews['failed']} / 中断 {reviews['interrupted']}\n"
        f"• 你的用户 ID：{user_id}\n\n"
        f"📖 极简用法：\n"
        f"1. 点下方按钮可随时免命令行填写/更换 AI 接口、模型与 API Key（热生效）\n"
        f"2. 点「📊 运行状态与战报」查看防护群数、广告击杀明细、疑似排查与 AI 汇报\n"
        f"3. 点「🛡 更换头像 / 名称 / 简介」可一键应用AI-智能广告杀手官方形象或自定义\n"
        f"4. 拉我进群设为管理员（勾选「删除消息」和「封禁用户」），发 /config 点按钮管理"
    )

    ai_btn_label = (
        "🤖 修改 AI 接口 / 更换 Key"
        if engine.llm.is_configured
        else "🤖 配置 AI 接口 / API Key"
    )
    join_btn_label = (
        "🔒 防陌生人拉群：仅超管"
        if join_guard_on
        else "🔓 防陌生人拉群：已放开"
    )
    buttons: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("📊 运行状态与战报", callback_data="stats:overview"),
            InlineKeyboardButton(ai_btn_label, callback_data="aiconf:menu"),
        ],
        [
            InlineKeyboardButton("🛡 更换头像 / 简介", callback_data="brand:menu"),
            InlineKeyboardButton(join_btn_label, callback_data="aiconf:toggle_join_guard"),
        ],
    ]
    buttons.append([InlineKeyboardButton("🛡 我的处罚与申诉", callback_data="wb:mine")])
    buttons.append([InlineKeyboardButton("🔬 样本确认队列", callback_data="sample:queue:0")])
    buttons.append([InlineKeyboardButton("🗂 群升级数据迁移", callback_data="mg:list")])
    buttons.append([InlineKeyboardButton("🚨 全局异常告警中心", callback_data="ox:alerts:0:gactive:0")])
    for gs in groups_all[:8]:
        buttons.append(
            [
                InlineKeyboardButton(
                    f"⚙️ 管理：{gs.chat_title or gs.chat_id}",
                    callback_data=f"cfg:open:{gs.chat_id}",
                )
            ]
        )
    buttons.append([InlineKeyboardButton("🗑 关闭面板", callback_data="nav:close")])
    return text, InlineKeyboardMarkup(buttons)


def build_stats_view(
    engine: GuardEngine, view: str = "overview"
) -> tuple[str, InlineKeyboardMarkup]:
    """Build Owner-only private runtime status & detailed audit report views."""
    td = engine.storage.get_today_metrics()
    lt = engine.storage.get_lifetime_metrics()
    groups = [
        r for r in engine.storage.get_group_summary_rows() if engine.is_group_allowed(r["chat_id"])
    ]
    suspect_total, suspects = engine.storage.get_recent_suspects(limit=8)

    def _fmt_t(ts: float) -> str:
        try:
            return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
        except Exception:
            return "--:--"

    lines: list[str] = []
    if view == "kills":
        breakdown = engine.storage.get_trigger_breakdown()
        kills = engine.storage.get_recent_kills(limit=8)
        lines.append("⚔️ 广告击杀明细（广告是怎么被杀的）")
        lines.append("━━━━━━━━━━━━━━")
        if breakdown:
            lines.append("📊 按拦截方式统计：")
            for trig, cnt in breakdown[:10]:
                lines.append(f"• {trigger_label(trig)}：{cnt} 条")
        else:
            lines.append("暂无广告封禁记录。")
        if kills:
            lines.append("")
            lines.append("🧾 最近击杀记录（最新 8 条）：")
            for r in kills:
                gname = r.get("chat_title") or str(r["chat_id"])
                lines.append(
                    f"• [{_fmt_t(r['created_at'])}] {gname[:14]} | {trigger_label(r['trigger_type'])} ({r['score']}分)"
                )
                lines.append(f"  👤 {str(r['display_name'])[:22]} — {str(r['reason'])[:45]}")
    elif view == "suspects":
        lines.append("🔎 疑似与待复核排查（有没有怀疑的）")
        lines.append("━━━━━━━━━━━━━━")
        if suspect_total == 0:
            lines.append("✅ 当前暂无疑似或待复核记录，群内很干净！")
        else:
            lines.append(f"⚠️ 累计发现 {suspect_total} 条疑似/待复核记录（展示最新 8 条）：")
            for r in suspects:
                gname = r.get("chat_title") or str(r["chat_id"])
                tag = (
                    "观察标记"
                    if (r.get("dry_run") and r["trigger_type"] != "ai_suspect")
                    else trigger_label(r["trigger_type"])
                )
                lines.append(f"• [{_fmt_t(r['created_at'])}] {gname[:14]} | {tag} ({r['score']}分)")
                lines.append(f"  👤 {str(r['display_name'])[:22]} — {str(r['reason'])[:45]}")
                if r.get("preview"):
                    lines.append(f"  💬 {str(r['preview'])[:60]}")
    elif view in ("providers_day", "providers_week"):
        lines.append(engine.ai_usage.provider_report(days=7 if view=="providers_week" else 1))
    elif view == "ai":
        ai_rows = engine.storage.get_recent_ai_reports(limit=8)
        hit_rate = (
            f"{int(round(td['cached_tokens'] * 100 / td['prompt_tokens']))}%"
            if td["prompt_tokens"] > 0
            else "0%"
        )
        lines.append("🤖 AI 审核汇报")
        lines.append("━━━━━━━━━━━━━━")
        if engine.llm.is_configured:
            lines.append(f"• 模型：{engine.llm.model} | 接口：{sanitize_url_for_display(engine.llm.base_url)}")
            lines.append(f"• 识图：{engine.llm.vision_status()}")
        else:
            lines.append("• 当前状态：未配置 API Key（基础硬防模式）")
        lines.append(f"• 今日审核：{td['ai_checks']} 次（识图 {td['vision_checks']} / 异常 {td['ai_errors']}）")
        lines.append(f"• 累计审核：{lt['ai_checks']} 次（识图 {lt['vision_checks']} / 异常 {lt['ai_errors']}）")
        lines.append(
            f"• 今日 Token：输入 {td['prompt_tokens']:,}（缓存 {hit_rate}）| 输出 {td['completion_tokens']:,}"
        )
        if ai_rows:
            lines.append("")
            lines.append("🧠 最近 AI 判定汇报（最新 8 条）：")
            for r in ai_rows:
                gname = r.get("chat_title") or str(r["chat_id"])
                lines.append(
                    f"• [{_fmt_t(r['created_at'])}] {gname[:14]} | {trigger_label(r['trigger_type'])} {r['score']}分"
                )
                lines.append(f"  👤 {str(r['display_name'])[:20]} | AI理由：{str(r['reason'])[:45]}")
        else:
            lines.append("\nℹ️ 暂无 AI 命中或疑似记录（正常聊天不写入审计表）。")
    else:
        enabled_n = sum(1 for g in groups if g["enabled"] and not g["dry_run"])
        dry_n = sum(1 for g in groups if g["enabled"] and g["dry_run"])
        paused_n = sum(1 for g in groups if not g["enabled"])
        lines.append("📊 AI-智能广告杀手 · 运行状态总览")
        lines.append("━━━━━━━━━━━━━━")
        lines.append(f"• 防护群组：共 {len(groups)} 个群（全自动 {enabled_n} / 观察 {dry_n} / 暂停 {paused_n}）")
        lines.append(f"• 累计杀广告：封禁 {lt['bans']} 条 | 灰区禁言复核 {lt['mutes']} 条")
        lines.append(f"• 今日战果：封禁 {td['bans']} | 禁言 {td['mutes']} | AI审 {td['ai_checks']}")
        lines.append(f"• 疑似记录：共 {suspect_total} 条（含灰区与 AI 轻度怀疑）")
        if engine.llm.is_configured:
            lines.append(f"• AI 引擎：✅ {engine.llm.model}")
        else:
            lines.append("• AI 引擎：⬜ 未配置（基础硬防运行中）")
        if groups:
            lines.append("")
            lines.append("📌 已接入群组：")
            for g in groups[:10]:
                mode = (
                    "全自动"
                    if (g["enabled"] and not g["dry_run"])
                    else ("观察" if g["enabled"] else "暂停")
                )
                title = g["chat_title"] or str(g["chat_id"])
                lines.append(
                    f"• {title[:18]} [{mode}] — 今日杀 {g['today_bans']} / 累计 {g['total_bans']}"
                )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{'✓ ' if view == 'overview' else ''}📊 运行总览",
                    callback_data="stats:overview",
                ),
                InlineKeyboardButton(
                    f"{'✓ ' if view == 'kills' else ''}⚔️ 广告击杀明细",
                    callback_data="stats:kills",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"{'✓ ' if view == 'suspects' else ''}🔎 疑似与待复核",
                    callback_data="stats:suspects",
                ),
                InlineKeyboardButton(
                    f"{'✓ ' if view == 'ai' else ''}🤖 AI 审核汇报",
                    callback_data="stats:ai",
                ),
            ],
            [InlineKeyboardButton("主备用量 今日", callback_data="stats:providers_day"),
             InlineKeyboardButton("主备用量 7日", callback_data="stats:providers_week")],
            [InlineKeyboardButton("⬅️ 返回主菜单", callback_data="stats:back")],
        ]
    )
    return "\n".join(lines)[:3900], keyboard


def build_branding_view(
    engine: GuardEngine, *, bot_username: str = "", notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """Build Owner-only private panel to set bot avatar, name, short & full descriptions."""
    lines = [
        "🛡 AI-智能广告杀手 · 机器人形象设置（热生效）",
        "",
    ]
    if bot_username:
        lines.append(f"• 机器人链接：https://t.me/{bot_username}")
    lines.extend(
        [
            f"• 官方默认名称：{DEFAULT_BOT_NAME}",
            f"• 官方简短简介：{DEFAULT_BOT_SHORT_DESC}",
            f"• 官方完整介绍：{DEFAULT_BOT_DESC}",
            "• 官方默认头像：AI-智能广告杀手图标 (assets/avatar.jpg)",
        ]
    )
    if notice:
        lines.extend(["", notice])
    lines.extend(
        [
            "",
            "💡 点击下方第一个按钮即可一键换上AI-智能广告杀手头像、名称与简介，也可单项自定义：",
        ]
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🛡 一键套用AI-智能广告杀手头像 + 名称 + 简介", callback_data="brand:apply_all")],
        [
            InlineKeyboardButton("🖼 仅换AI-智能广告杀手头像", callback_data="brand:apply_avatar"),
            InlineKeyboardButton("📷 上传自定义头像", callback_data="brand:ask:avatar"),
        ],
        [
            InlineKeyboardButton("✏️ 自定义名称", callback_data="brand:ask:name"),
            InlineKeyboardButton("📝 自定义简介", callback_data="brand:ask:short_desc"),
        ],
        [InlineKeyboardButton("📄 自定义完整介绍（/start 前展示）", callback_data="brand:ask:desc")],
        [InlineKeyboardButton("⬅️ 返回主菜单", callback_data="brand:back")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_ai_config_view(
    engine: GuardEngine, *, notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """Build Owner-only private AI configuration panel (presets + guided input + live probe)."""
    status_line = (
        "✅ 已启用 AI 语义引擎"
        if engine.llm.is_configured
        else "🛡 纯本地基础防护模式（未填写 API Key）"
    )
    lines = [
        "🤖 AI-智能广告杀手 · AI 引擎配置（热生效，无需重启）",
        "",
        f"• 当前状态：{status_line}",
        f"• 接口地址：{sanitize_url_for_display(engine.llm.base_url)}",
        f"• 模型名称：{engine.llm.model or '(未设置)'}",
        f"• API Key：{mask_api_key(engine.llm.api_key)}",
        f"• 主模型识图探测：{engine.llm.vision_note}",
        f"• 主备识图：{engine.llm.vision_status()}",
    ]
    if notice:
        lines.extend(["", notice])
    elif engine.active_ai_warning:
        lines.extend(["", engine.active_ai_warning])
    lines.extend(
        [
            "",
            "💡 快速配置：点一家厂商预设（或自定义地址/模型），再点「🔑 填写 API Key」发给我即可！",
        ]
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("🐳 DeepSeek", callback_data="aiconf:preset:deepseek"),
            InlineKeyboardButton("🟢 OpenAI", callback_data="aiconf:preset:openai"),
        ],
        [
            InlineKeyboardButton("✨ Gemini", callback_data="aiconf:preset:gemini"),
            InlineKeyboardButton("🌐 OpenRouter", callback_data="aiconf:preset:openrouter"),
        ],
        [InlineKeyboardButton("🔑 填写 / 更换 API Key", callback_data="aiconf:ask:api_key")],
        [
            InlineKeyboardButton("✏️ 自定义模型名", callback_data="aiconf:ask:model"),
            InlineKeyboardButton("🔗 自定义接口地址", callback_data="aiconf:ask:base_url"),
        ],
        [
            InlineKeyboardButton("🧪 测试连通 & 识图", callback_data="aiconf:test"),
            InlineKeyboardButton("🧹 清除 Key（纯本地）", callback_data="aiconf:clear_key"),
        ],
    ]
    if engine.storage.get_meta("ai_config_override") == "1" and engine.cfg.ai_api_key:
        rows.append(
            [InlineKeyboardButton("↩️ 恢复服务器 .env 默认", callback_data="aiconf:reset_env")]
        )
    rows.append([InlineKeyboardButton("🔁 主备模型设置 ▸", callback_data="aiconf:backup")])
    rows.append([InlineKeyboardButton("⬅️ 返回主菜单", callback_data="aiconf:back")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_backup_view(engine: GuardEngine, *, notice=""):
    vals = engine.backup_config()
    backup_status = engine.llm.backup_status()
    lines = [
        "🔁 AI 主备模型设置（仅主人私聊）",
        f"状态：{backup_status}",
        f"备用接口：{sanitize_url_for_display(vals['base_url'])}",
        f"备用模型：{vals['model'] or '未填写'}",
        f"备用密钥：{'已配置' if vals['api_key'] else '未填写'}",
        f"主备识图：{engine.llm.vision_status()}",
        f"备用最近能力：{engine.llm.backup.capability_label() if engine.llm.backup else '未配置'}",
        "",
        "默认关闭。开启后，主模型故障时允许将待审核内容、必要图片发送至所配置的备用服务，可能产生额外 API 费用。修改任一字段会先关闭接管。",
        "连续失败后冷却，恢复时使用一条真实审核探测主模型；矛盾裁决不切换模型。",
        "识图自检暂时故障不会抹掉已验证能力；下一次正常群审核后按冷却限额复测合成图（计入本群额度）。",
    ]
    if notice:
        lines.extend(["", notice])
    rows = [
        [InlineKeyboardButton("填写备用地址", callback_data="aiconf:backup_url"),
         InlineKeyboardButton("填写备用模型", callback_data="aiconf:backup_model")],
        [InlineKeyboardButton("填写备用 Key", callback_data="aiconf:backup_key"),
         InlineKeyboardButton("清除备用 Key", callback_data="aiconf:backup_clear")],
        [InlineKeyboardButton("测试备用连通与识图", callback_data="aiconf:backup_test")],
        [InlineKeyboardButton("关闭自动接管" if vals['enabled']=="1" else "授权开启自动接管",
                              callback_data="aiconf:backup_off" if vals['enabled']=="1" else "aiconf:backup_confirm")],
        [InlineKeyboardButton("返回 AI 配置", callback_data="aiconf:menu")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_budget_view(engine: GuardEngine, gs: GroupSettings, *, notice=""):
    cid = gs.chat_id
    req_limit, tok_limit = engine.ai_usage.limits(cid)
    req, charged, actual, unknown = engine.ai_usage.today(cid)
    cache_skips = engine.storage.get_today_metrics(cid).get("cache_review_budget_skips", 0)
    text = (
        f"📊 本群 AI 安全与每日预算 · {gs.chat_title or cid}\n"
        "• AI 标签/评分矛盾：同一输入自动复核一次；仍矛盾则不处罚、不入广告缓存，记录人工检查并提醒主人。\n"
        "• 明确正常／轻疑似的裁决不因加权或阈值自动处罚。\n"
        f"• 实际请求尝试（含失败、重试与备用）：{req} / {req_limit or '不限'}\n"
        f"• Token 预算计入：{charged} / {tok_limit or '不限'}\n"
        f"• 服务商已上报 Token：{actual}；未确认消耗的尝试：{unknown}\n"
        "• 每日 UTC 00:00（北京时间 08:00）更新额度。0 = 不限制。\n"
        "• 请求上限严格执行；Token 发送前按估算预留、响应后按实际结算，单次实际用量可能超估算；并非服务商账单上限。\n"
        "• 初次裁决或必要复核额度不足时暂停 AI 语义处罚并提醒主人，确定性本地硬防照常工作。仅主人可改额度。\n"
        f"• 已有独立、明确高风险 AI 裁决时，额度不足只跳过可选纯内容共享缓存复核，不突破额度；本群今日运行统计跳过 {cache_skips} 次。最终仍按现有群策略处置。\n"
        "• 私聊样本尚未归属群组、启动与主人主动全局自检，不计入单群额度。"
    )
    if notice:
        text += "\n" + notice
    rows = [
        [InlineKeyboardButton("设置每日请求上限",callback_data=f"cfg:budget_req:{cid}")],
        [InlineKeyboardButton("设置每日 Token 上限",callback_data=f"cfg:budget_tok:{cid}")],
        [InlineKeyboardButton("查看近期人工检查记录（私聊）",callback_data=f"cfg:budget_reviews:{cid}")],
        [InlineKeyboardButton("本群主备用量 今日",callback_data=f"cfg:providers_day:{cid}"),
         InlineKeyboardButton("本群主备用量 7日",callback_data=f"cfg:providers_week:{cid}")],
        [InlineKeyboardButton("刷新",callback_data=f"cfg:budget_menu:{cid}"),
         InlineKeyboardButton("⬅️ 运维与权限",callback_data=f"cfg:cat_ops:{cid}"),
         InlineKeyboardButton("主面板",callback_data=f"cfg:open:{cid}")],
    ]
    return text, InlineKeyboardMarkup(rows)


def build_rate_view(engine: GuardEngine, gs: GroupSettings) -> tuple[str, InlineKeyboardMarkup]:
    service = engine.moderation_rate
    cid = gs.chat_id
    enabled, _ = service.preference(cid)
    stats = service.stats(cid)
    text = (
        f"⏱ Telegram 限流处理 · {gs.chat_title or cid}\n"
        f"短时安全重试：{'开启' if enabled else '关闭'}\n"
        f"当前本群排队：{service.waiting(cid)}/3；全局处置冷却剩余约 {service.remaining()} 秒\n"
        f"累计明确限流拒绝：{stats['limited']}；入队：{stats['queued']}\n"
        f"实际重试：{stats['retried']}；重试确认成功：{stats['recovered']}\n"
        f"冷却后首发：{stats['deferred_sent']}；确认成功：{stats['deferred_succeeded']}\n"
        f"不重试/取消/到期：{stats['suppressed']}；延迟发送未成功：{stats['retry_failed']}；结果未确认：{stats['unknown']}\n\n"
        "仅对自动审核、样本查杀的原消息删除及绑定原消息提醒进行短时安全重试；"
        "明确 RetryAfter 才可重试一次。队列等待最多 15 秒，核验消息版本/身份/权限/配置后发送。"
        "转发样本须额外核验来源和申请人权限。"
        "封禁、禁言、频道、历史消息、手动处置及其他模块不自动重放；"
        "结果未知的操作请人工复核。限流期间无法安全执行会停止，关掉开关仍遵守已知限流。"
        "累计统计保存在数据库；队列仅在运行中有效，重启清空且不自动执行。"
    )
    rows = [[InlineKeyboardButton("关闭短时安全重试" if enabled else "开启短时安全重试",
                                  callback_data=f"cfg:rate_toggle:{cid}")],
            [InlineKeyboardButton("刷新", callback_data=f"cfg:rate_menu:{cid}"),
             InlineKeyboardButton("⬅️ 运维与权限", callback_data=f"cfg:cat_ops:{cid}"),
             InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")]]
    return text, InlineKeyboardMarkup(rows)


# Root buttons remain short; functional callbacks are unchanged so legacy
# panels still work. Category navigation itself grants no module privileges.
CONFIG_CATEGORIES = {
    "review": ("🧠 审核与识图", "识图、关键词、豁免规则和审核风控。",
               {"vision", "gray", "cas", "localrules", "exempts", "mv22"}),
    "security": ("🚨 安全防护", "新人验证、防刷屏、团伙联动及有害消息拦截。",
                 {"captcha", "flood", "swarm", "edited", "malware", "viabot"}),
    "audit": ("📬 日志与申诉", "群内播报、私聊推送、申诉、查杀诊断及工作台。",
              {"service", "announce_menu", "log_menu", "diagnosis_menu", "imp_menu",
               "appeal_menu", "sample_menu", "wb"}),
    "community": ("🎮 娱乐与群运营", "商城、抽奖、群运营、棋牌与大型联机世界。",
                  {"community_shop", "community_raffle", "shop_panel", "raffle_panel",
                   "games", "worlds", "ce", "jobs"}),
    "ops": ("⚙️ 运维与权限", "模型自检、预算、缓存、限流、试点及管理员权限。",
            {"reprobe", "budget_menu", "cache_menu", "rate_menu", "ox", "roles"}),
}
_CONFIG_COMMON = {"mode", "score", "antiraid"}


def _config_button_key(button):
    parts = (button.callback_data or "").split(":")
    return parts[1] if len(parts)>1 and parts[0]=="cfg" else parts[0]


def _config_action_page(action):
    # Derive the containing view from the action, not global mutable UI state.
    # Direct callbacks on old messages remain valid and land in the right
    # category even across restarts or concurrently opened panels.
    if action.startswith("cat_") and action[4:] in CONFIG_CATEGORIES:
        return action[4:]
    if action == "detail":
        return "detail"
    for key, (_, _, actions) in CONFIG_CATEGORIES.items():
        if action in actions:
            return key
    if action == "appeal_toggle":
        return "audit"
    if action == "announce":
        return "audit"
    return "root"


def build_panel_view(engine: GuardEngine, gs: GroupSettings, *, private: bool = False,
                     page: str = "root") -> tuple[str, InlineKeyboardMarkup]:
    m = engine.storage.get_today_metrics(gs.chat_id)
    trusted = engine.storage.trusted_count(gs.chat_id)
    now = time.time()

    if not gs.enabled:
        mode_str = "⏸ 已暂停"
    elif gs.dry_run:
        mode_str = "👀 试运行（只记录，不执行处罚）"
    else:
        mode_str = "🛡 全自动封禁并踢出"

    if not engine.llm.is_configured:
        model_line = (
            "未配置（基础硬防 + 本地关键词规则）"
            if gs.local_rules_enabled
            else "未配置（仅基础硬防；本地关键词默认关，配 AI 启语义审）"
        )
    else:
        model_line = f"{engine.llm.model}（本地关键词：{'开' if gs.local_rules_enabled else '关'}）"
    # The group toggle is a durable permission, not a provider-health flag.
    # It remains operable even if both models are text-only/offline.
    vision_status = ("✅ 本群允许识图" if gs.vision_enabled else "⏸ 本群禁止向 AI 发送图片")
    vision_status += "；" + engine.llm.vision_status()
    vision_btn = f"🖼 图片/贴纸识图：{'允许' if gs.vision_enabled else '关闭'}"

    raid_rem = int(max(0, gs.antiraid_until - now) // 60)
    raid_btn = f"🚨 反炸群：剩余{raid_rem}分（点关）" if raid_rem > 0 else "🚨 一键反炸群 (1h)"

    settings = engine.storage.moderation
    if not settings.enabled(gs.chat_id, "dm_log"):
        log_status = "私聊推送已关闭"
    elif gs.log_chat_id:
        log_status = f"已绑定 ({gs.log_chat_id})"
    elif settings.enabled(gs.chat_id, "strict_log"):
        log_status = "未绑定有效接收人"
    else:
        log_status = "默认发给超级管理员"
    topic_line = gs.group_topic or "未设置（默认通用反垃圾规则）"

    tok_line = (
        f"输入 {m['prompt_tokens']:,}（缓存命中 {m['cached_tokens']:,}）| 输出 {m['completion_tokens']:,}"
    )
    err_note = f" | AI异常 {m['ai_errors']}" if m.get("ai_errors") else ""
    reviews = engine.storage.first_review_summary(gs.chat_id)
    cap_counts = engine.storage.captcha_summary(gs.chat_id)
    lifecycle = engine.storage.review_lifecycle.summary(gs.chat_id)

    text = (
        f"🛡 {__app_name_cn__} v{__version__} 管理面板\n"
        f"📌 群组：{gs.chat_title or gs.chat_id}\n"
        f"━━━━━━━━━━━━━━\n"
        f"• 运行状态：{mode_str}\n"
        f"• 当前引擎：{model_line}\n"
        f"• 多模态识图：{vision_status}\n"
        f"• CAS 黑库：{engine.cas.status() if gs.cas_enabled else '本群关闭'}\n"
        f"• 本群今日 CAS 请求：成功 {m['cas_successes']} / 失败 {m['cas_errors']}\n"
        f"• 首句审核（0.2.4 起累计）：进行中 {reviews['pending']} / 完成 {reviews['done']} / 失败 {reviews['failed']} / 中断 {reviews['interrupted']}\n"
        f"• 重新入群审核：已重新计入新人 {lifecycle['session_resets']} 次（历史正常次数保留）\n"
        f"• 编辑与会话保护：已自动跳过旧审核 {lifecycle['superseded_reviews']} 次 / 旧或重复更新 {lifecycle['stale_updates']} 次\n"
        f"• 入群验证（0.2.6 起累计）：待验证 {cap_counts['pending']} / 重启恢复 {cap_counts.get('recovered', 0)} / 安全跳过 {cap_counts.get('stale', 0)} / 异常未确认 {cap_counts.get('uncertain', 0)}\n"
        f"• 验证通过 {cap_counts.get('verified', 0)} / 超时已软踢并解除封禁 {cap_counts.get('timeout', 0)}\n"
        f"  重启恢复只保留可核实答题，超时不踢出，原禁言自然到期。\n"
        f"• 封禁阈值：{gs.spam_score} 分 | 灰区禁言：{'开' if gs.gray_zone_mute else '关'} | 白名单：{trusted} 人\n"
        f"• 群主题：{topic_line}\n"
        f"• 审计日志：{log_status}\n"
        f"• 今日战果：AI审 {m['ai_checks']}（识图 {m['vision_checks']}{err_note}）| 封禁 {m['bans']}（CAS {m['cas_bans']}/团伙复核 {m['swarm_bans']}）| 灰区禁言 {m['mutes']}\n"
        f"• 今日 Token：{tok_line}\n"
        f"━━━━━━━━━━━━━━\n"
        f"点击下方按钮实时生效，无需重启服务器："
    )

    cid = gs.chat_id
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🛡 模式：{'暂停' if not gs.enabled else ('观察' if gs.dry_run else '全自动封禁并踢出')}",
                    callback_data=f"cfg:mode:{cid}",
                ),
                InlineKeyboardButton(
                    f"🎯 阈值：{gs.spam_score}分",
                    callback_data=f"cfg:score:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(vision_btn, callback_data=f"cfg:vision:{cid}"),
            ],
            [
                InlineKeyboardButton(
                    f"⚖️ 灰区禁言复核：{'开' if gs.gray_zone_mute else '关'}",
                    callback_data=f"cfg:gray:{cid}",
                ),
                InlineKeyboardButton(
                    f"🌐 CAS 黑库开关：{'开' if gs.cas_enabled else '关'}",
                    callback_data=f"cfg:cas:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🍊 简易入群验证：{'开' if gs.join_captcha else '关'}",
                    callback_data=f"cfg:captcha:{cid}",
                ),
                InlineKeyboardButton(raid_btn, callback_data=f"cfg:antiraid:{cid}"),
            ],
            [
                InlineKeyboardButton(
                    f"⚡ 限流防刷屏：{'开' if gs.anti_flood else '关'}",
                    callback_data=f"cfg:flood:{cid}",
                ),
                InlineKeyboardButton(
                    f"👥 团伙复读联动：{'AI核验' if gs.swarm_guard else '关'}",
                    callback_data=f"cfg:swarm:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"✏️ 盯编辑消息：{'开' if gs.check_edited else '关'}",
                    callback_data=f"cfg:edited:{cid}",
                ),
                InlineKeyboardButton(
                    f"🦠 拦木马安装包：{'开' if gs.block_malware_files else '关'}",
                    callback_data=f"cfg:malware:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🧩 外联卡片：{_VIA_LABELS.get(gs.via_bot_mode, gs.via_bot_mode)}",
                    callback_data=f"cfg:viabot:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🧹 清进退群提示：{'开' if gs.clean_service_msgs else '关'}",
                    callback_data=f"cfg:service:{cid}",
                ),
                InlineKeyboardButton(
                    (
                        f"📢 封禁播报：开({format_delete_short(gs.announce_delete_seconds)}) ▸"
                        if gs.announce_in_group
                        else "📢 封禁播报：关 ▸"
                    ),
                    callback_data=f"cfg:announce_menu:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"📝 本地关键词规则：{'开' if gs.local_rules_enabled else '关(交AI)'}",
                    callback_data=f"cfg:localrules:{cid}",
                ),
                InlineKeyboardButton(
                    "🛡 豁免 / 绕过规则 ▸",
                    callback_data=f"cfg:exempts:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🛒 群商城：{'开' if engine.storage.addons.enabled(cid, 'shop') else '关'}",
                    callback_data=f"cfg:community_shop:{cid}",
                ),
                InlineKeyboardButton(
                    f"🎁 免费抽奖：{'开' if engine.storage.addons.enabled(cid, 'raffle') else '关'}",
                    callback_data=f"cfg:community_raffle:{cid}",
                ),
            ],
            [
                InlineKeyboardButton("🛒 商城管理 ▸", callback_data=f"cfg:shop_panel:{cid}"),
                InlineKeyboardButton("🎛 抽奖设置 ▸", callback_data=f"cfg:raffle_panel:{cid}"),
            ],
            [
                InlineKeyboardButton(
                    "📬 私聊日志设置 ▸",
                    callback_data=f"cfg:log_menu:{cid}",
                ),
                InlineKeyboardButton("🔄 重新探测主模型", callback_data=f"cfg:reprobe:{cid}"),
            ],
            [InlineKeyboardButton("📊 AI 安全与预算 ▸",callback_data=f"cfg:budget_menu:{cid}"),
             InlineKeyboardButton("♻️ 审核缓存 ▸",callback_data=f"cfg:cache_menu:{cid}")],
            [InlineKeyboardButton("⏱ Telegram 限流处理 ▸",callback_data=f"cfg:rate_menu:{cid}")],
            [InlineKeyboardButton("🔎 漏杀原因查询 ▸", callback_data=f"cfg:diagnosis_menu:{cid}")],
            [InlineKeyboardButton("🀄 免费棋牌娱乐大厅 ▸", callback_data=f"games:home:{cid}")],
            [InlineKeyboardButton("🌏 大型联机世界 ▸", callback_data=f"worlds:home:{cid}")],
            [InlineKeyboardButton("🪪 冒充管理员预警 ▸",callback_data=f"cfg:imp_menu:{cid}")],
            [
                InlineKeyboardButton(
                    f"📝 解封申诉：{'开' if settings.enabled(cid, 'appeal') else '关'} ▸",
                    callback_data=f"cfg:appeal_menu:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(f"🔬 样本查杀联动：{'开' if settings.enabled(cid, 'sample_enforcement') else '关'} ▸",
                                     callback_data=f"cfg:sample_menu:{cid}"),
            ],
            [
                InlineKeyboardButton("🧪 审核与风控 ▸", callback_data=f"mv22:{cid}:home"),
                InlineKeyboardButton("📋 审核 / 申诉工作台 ▸", callback_data=f"wb:home:{cid}"),
            ],
            [
                InlineKeyboardButton("🎪 群运营 ▸", callback_data=f"ce:admin:{cid}"),
                InlineKeyboardButton("📦 开奖 / 发放任务 ▸", callback_data=f"jobs:home:{cid}"),
            ],
            [
                InlineKeyboardButton("🛠 模板、自检与试点 ▸", callback_data=f"ox:home:{cid}"),
                InlineKeyboardButton("👥 管理员模块权限 ▸", callback_data=f"cfg:roles:{cid}"),
            ],
            [
                InlineKeyboardButton("🗑 关闭面板", callback_data=f"cfg:close:{cid}"),
            ],
        ]
    )
    # This single button inventory is also the source for all categories.
    # Preserve the original functional callback IDs and dynamic labels.
    def selected(keys):
        result=[]
        for row in keyboard.inline_keyboard:
            kept=[b for b in row if _config_button_key(b) in keys]
            if kept:result.append(kept)
        return result

    def button(label, action):
        return InlineKeyboardButton(label, callback_data=f"cfg:{action}:{cid}")

    close=[button("🗑 关闭面板", "close")]
    back=[button("⬅️ 返回主面板", "open")]
    if page == "detail":
        # Full legacy status (including detailed review, CAS, captcha and token
        # metrics) stays available but no longer crowds the primary menu.
        detail = text.rsplit("点击下方按钮实时生效，无需重启服务器：", 1)[0]
        detail += "以上为实时统计；设置请返回主面板。"
        rows=[[button("🔄 刷新详细状态", "detail")],back,close]
        return detail,InlineKeyboardMarkup(rows)

    if page in CONFIG_CATEGORIES:
        title,description,actions=CONFIG_CATEGORIES[page]
        lines=[f"{title} · 群管理",f"📌 群组：{gs.chat_title or cid}",description,"━━━━━━━━━━━━━━"]
        if page=="review":
            lines += [f"引擎：{model_line}",f"识图：{vision_status}",
                      f"CAS：{engine.cas.status() if gs.cas_enabled else '本群关闭'}",
                      f"审核范围：{_review_scope_label(gs)} · 白名单 {trusted} 人"]
        elif page=="security":
            lines += [f"反炸群：{'已开启，剩余 '+str(raid_rem)+' 分' if gs.antiraid_until>now else '未开启'}",
                      f"验证：待处理 {cap_counts['pending']} · 已通过 {cap_counts.get('verified',0)} · 重启恢复 {cap_counts.get('recovered',0)}"]
        elif page=="audit":
            lines += [f"私聊日志：{log_status}",f"今日封禁 {m['bans']} · 灰区禁言 {m['mutes']}"]
        elif page=="community":
            lines += ["各功能独立启停，游戏和商城不共享经济。"]
        elif page=="ops":
            lines += [f"今日 Token：{tok_line}",f"今日 AI 异常 {m.get('ai_errors',0)} 次"]
        lines += ["━━━━━━━━━━━━━━","点击设置立即生效；详细模块内均可返回。"]
        return "\n".join(lines), InlineKeyboardMarkup([*selected(actions),back,close])

    # The dashboard is deliberately compact; frequent emergency controls
    # remain one click away, all other actions are grouped by task.
    root_title=(f"🛡 {__app_name_cn__} v{__version__} 管理面板\n"
        f"📌 群组：{gs.chat_title or cid}\n"
        "━━━━━━━━━━━━━━\n"
        f"• 状态：{mode_str} · 阈值 {gs.spam_score} 分\n"
        f"• 引擎：{model_line}\n"
        f"• 识图：{'允许' if gs.vision_enabled else '关闭'} · CAS：{'开启' if gs.cas_enabled else '关闭'}\n"
        f"• 今日：审核 {m['ai_checks']} · 封禁 {m['bans']} · 灰区禁言 {m['mutes']}\n"
        "━━━━━━━━━━━━━━\n"
        "常用设置可直接操作，其他设置按分类打开。")
    category_buttons=[button(title+" ▸", "cat_"+key) for key,(title,_,_) in CONFIG_CATEGORIES.items()]
    rows=[*selected(_CONFIG_COMMON),*[category_buttons[i:i+2] for i in range(0,len(category_buttons),2)],
          [button("📊 详细运行状态 ▸", "detail"), button("🔄 刷新", "open")]]
    if private:
        rows.append([InlineKeyboardButton("⬅️ 返回机器人主菜单", callback_data="nav:private")])
    rows.append(close)
    return root_title, InlineKeyboardMarkup(rows)


def build_log_view(engine: GuardEngine, gs: GroupSettings, notice: str = ""):
    cid = gs.chat_id
    settings = engine.storage.moderation
    enabled = settings.enabled(cid, "dm_log")
    recipient = (
        f"管理员 ID：{gs.log_chat_id}" if gs.log_chat_id else
        ("未配置有效接收人" if settings.enabled(cid, "strict_log") else "默认超级管理员")
    )
    text = (
        f"📬 私聊日志设置 · {gs.chat_title or cid}\n"
        f"日志推送：{'开启' if enabled else '关闭'}\n接收方：{recipient}\n\n"
        "支持指定本群有封禁权限的管理员；对方须先私聊机器人发送 /start。"
        "关闭推送不清除绑定或本地记录，也不关闭单独开启的解封申诉。"
    )
    if notice:
        text += f"\n\n{notice}"
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton(f"私聊日志：{'关闭' if enabled else '开启'}", callback_data=f"cfg:log_toggle:{cid}")],
        [InlineKeyboardButton("绑定到我", callback_data=f"cfg:bindlog:{cid}"),
         InlineKeyboardButton("指定管理员", callback_data=f"cfg:log_assign:{cid}")],
        [InlineKeyboardButton("恢复默认接收方", callback_data=f"cfg:log_default:{cid}")],
        [InlineKeyboardButton("⬅️ 日志与申诉", callback_data=f"cfg:cat_audit:{cid}"),
         InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")],
    ])


async def _bind_audit_recipient(engine: GuardEngine, bot, gs: GroupSettings, typed: str, *, actor_uid=None) -> str:
    try:
        recipient = await find_admin(bot, gs.chat_id, typed)
    except TelegramError:
        return "⚠️ 无法核验本群管理员，请重试。"
    if not recipient or not await module_allowed(engine, bot, gs.chat_id, recipient.id, "review", require_restrict=True):
        return "⚠️ 未找到有封禁及审核模块权限的本群管理员。请输入准确的 @用户名或数字 ID。"
    if actor_uid is not None and not await module_allowed(engine, bot, gs.chat_id, actor_uid, "config", require_restrict=True):
        return "⚠️ 权限已变化，未保存。"
    try:
        await bot.send_message(
            recipient.id, f"你已被选为「{gs.chat_title or gs.chat_id}」的审计日志接收管理员。"
        )
    except TelegramError:
        return "⚠️ 无法发私聊。请让该管理员先私聊机器人发送 /start；原绑定未改。"
    if actor_uid is not None and not await module_allowed(engine, bot, gs.chat_id, actor_uid, "config", require_restrict=True):
        return "⚠️ 权限已变化，未保存。"
    current = engine.get_group_settings(gs.chat_id)
    current.log_chat_id = recipient.id
    engine.storage.save_group(current)
    engine.storage.moderation.set_enabled(gs.chat_id, "strict_log", True)
    return f"✅ 已绑定管理员 ID {recipient.id}。"


def _review_scope_label(gs: GroupSettings) -> str:
    if gs.layered_review_limit:
        return f"分层审核（前 {gs.layered_review_limit} 条 + 风险信号）"
    return "仅审首条" if gs.first_message_only else "持续审核"


def build_exempts_view(engine: GuardEngine, gs: GroupSettings) -> tuple[str, InlineKeyboardMarkup]:
    """Build per-group interactive GUI subpanel for all moderation exemptions & bypass rules."""
    cid = gs.chat_id
    ext_label = _EXT_CH_LABELS.get(gs.external_channel_mode, "正常审核")
    review_scope = _review_scope_label(gs)
    layered_note = (
        "   分层模式下，风险信号包括链接、转发和媒体等；外部频道仍仅审首条。\n"
        if gs.layered_review_limit else ""
    )

    def _onoff(flag: bool, on_txt: str = "✅ 豁免", off_txt: str = "⬜ 照常审核") -> str:
        return on_txt if flag else off_txt

    text = (
        f"🛡 豁免与绕过规则 — {gs.chat_title or cid}\n"
        f"━━━━━━━━━━━━━━\n"
        f"点击下方按钮实时开关，按需控制哪些身份/场景可绕过拦截：\n\n"
        f"• 👮 群主/管理员：{_onoff(gs.exempt_admins)}（想用自己号测拦截可临时关）\n"
        f"• 🎭 匿名管理员：{_onoff(gs.exempt_anon_admin)}\n"
        f"• 📡 本群关联频道：{_onoff(gs.exempt_linked_channel)}\n"
        f"• 🤝 白名单(/trust)：{_onoff(gs.exempt_trusted)}\n"
        f"• 👑 全局超管免检：{_onoff(gs.exempt_owners, '✅ 跨群免检', '⬜ 关闭（按群管理判定）')}\n"
        f"• 📣 外部频道马甲：{ext_label}\n"
        f"• 👤 成员与频道语义审核：{review_scope}（后续仍检查刷屏和危险文件）\n"
        f"{layered_note}"
        f"• 👴 持续审核时老群友短句免AI：{_onoff(gs.exempt_veteran_short, '✅ 开启', '⬜ 关闭')}\n"
        f"• 💬 回复免缓存秒封：{_onoff(gs.exempt_reply_cache, '✅ 开启（逐人复核）', '⬜ 关闭（允许缓存秒封）')}\n"
        f"• 🛡 查管理超时防误删：{_onoff(gs.admin_cache_fallback, '✅ 开启（30分钟兜底）', '⬜ 关闭（严格实时）')}\n"
        f"━━━━━━━━━━━━━━\n"
        f"注：即使关闭「群主/管理员豁免」，Telegram 底层仍禁止封禁管理员，仅触发日志与删消息，方便实测。"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"👮 管理员豁免：{'开' if gs.exempt_admins else '关'}",
                    callback_data=f"cfg:ex_admins:{cid}",
                ),
                InlineKeyboardButton(
                    f"🎭 匿名管理：{'开' if gs.exempt_anon_admin else '关'}",
                    callback_data=f"cfg:ex_anon:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"📡 关联频道：{'开' if gs.exempt_linked_channel else '关'}",
                    callback_data=f"cfg:ex_linked:{cid}",
                ),
                InlineKeyboardButton(
                    f"🤝 白名单豁免：{'开' if gs.exempt_trusted else '关'}",
                    callback_data=f"cfg:ex_trusted:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"👑 超管免检：{'开' if gs.exempt_owners else '关'}",
                    callback_data=f"cfg:ex_owners:{cid}",
                ),
                InlineKeyboardButton(
                    f"📣 外部频道：{ext_label}",
                    callback_data=f"cfg:ex_extch:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"👤 成员与频道：{review_scope}",
                    callback_data=f"cfg:ex_first_msg:{cid}",
                ),
            ],
            *([[
                InlineKeyboardButton(
                    f"🔢 初审条数：{gs.layered_review_limit}",
                    callback_data=f"cfg:ex_layer_limit:{cid}",
                ),
            ]] if gs.layered_review_limit else []),
            [
                InlineKeyboardButton(
                    f"👴 老群友短句免AI：{'开' if gs.exempt_veteran_short else '关'}",
                    callback_data=f"cfg:ex_short:{cid}",
                ),
                InlineKeyboardButton(
                    f"💬 回复免缓存：{'开' if gs.exempt_reply_cache else '关'}",
                    callback_data=f"cfg:ex_reply:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🛡 查管理超时防误删兜底：{'开' if gs.admin_cache_fallback else '关'}",
                    callback_data=f"cfg:ex_fallback:{cid}",
                ),
            ],
            [
                InlineKeyboardButton("⬅️ 审核与识图", callback_data=f"cfg:cat_review:{cid}"),
                InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}"),
                InlineKeyboardButton("🗑 关闭面板", callback_data=f"cfg:close:{cid}"),
            ],
        ]
    )
    return text, keyboard


def build_announce_view(
    engine: GuardEngine, gs: GroupSettings, *, notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """Build per-group interactive GUI subpanel for customizable ban notice & auto-delete timer."""
    cid = gs.chat_id
    cur_del = max(0, int(gs.announce_delete_seconds))
    is_custom_tpl = bool((gs.announce_template or "").strip())
    tpl_display = (gs.announce_template or "").strip() or DEFAULT_ANNOUNCE_TEMPLATE

    lines = [
        f"📢 群内封禁播报设置 — {gs.chat_title or cid}",
        "━━━━━━━━━━━━━━",
        f"• 群内播报：{'✅ 开启（封禁成功后在群内提醒）' if gs.announce_in_group else '⬜ 关闭（静默封禁，仅发审计日志）'}",
        f"• 自动删除：{'⏱ ' + format_delete_delay(cur_del) + '后自动删除' if cur_del > 0 else '📌 不自动删除（永久保留）'}",
        f"• 当前模板（{'自定义' if is_custom_tpl else '默认'}）：",
        tpl_display[:500],
        "━━━━━━━━━━━━━━",
        "可用变量：{user} 被封用户 | {user_id} 用户ID | {reason} 封禁理由 | {duration} 封禁时长 | {auto_delete} 自动删除提示",
    ]
    if notice:
        lines.extend(["", notice])

    def _mark(sec: int, label: str) -> str:
        return f"✓ {label}" if cur_del == sec else label

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"📢 群内播报：{'✅ 开' if gs.announce_in_group else '⬜ 关'}",
                    callback_data=f"cfg:an_toggle:{cid}",
                ),
                InlineKeyboardButton(
                    f"🗑 自动删除：{'✅ 开' if cur_del > 0 else '⬜ 不删'}",
                    callback_data=f"cfg:an_deltoggle:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(_mark(60, "1分钟"), callback_data=f"cfg:an_del60:{cid}"),
                InlineKeyboardButton(_mark(300, "5分钟"), callback_data=f"cfg:an_del300:{cid}"),
                InlineKeyboardButton(_mark(1800, "30分钟"), callback_data=f"cfg:an_del1800:{cid}"),
                InlineKeyboardButton(_mark(3600, "1小时"), callback_data=f"cfg:an_del3600:{cid}"),
            ],
            [
                InlineKeyboardButton("⌨️ 自定义删除时间", callback_data=f"cfg:an_ask_delay:{cid}"),
                InlineKeyboardButton(
                    _mark(0, "📌 永久保留(不删)"), callback_data=f"cfg:an_del0:{cid}"
                ),
            ],
            [
                InlineKeyboardButton("✏️ 自定义播报文案", callback_data=f"cfg:an_ask_tpl:{cid}"),
                InlineKeyboardButton("↩️ 恢复默认文案", callback_data=f"cfg:an_reset_tpl:{cid}"),
            ],
            [
                InlineKeyboardButton("👀 预览播报效果", callback_data=f"cfg:an_preview:{cid}"),
            ],
            [
                InlineKeyboardButton("⬅️ 日志与申诉", callback_data=f"cfg:cat_audit:{cid}"),
                InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}"),
                InlineKeyboardButton("🗑 关闭面板", callback_data=f"cfg:close:{cid}"),
            ],
        ]
    )
    return "\n".join(lines), keyboard


async def cmd_claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Private /claim <code>: securely binds deployer as owner using server-log one-time code."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or not user or msg.chat.type != ChatType.PRIVATE:
        return
    code = " ".join(context.args or []).strip()
    if not code or not engine.claim_code or engine.is_claim_locked_for(user.id):
        # Silent O(1) drop when empty, inactive, or this user already exhausted failed attempts
        return
    if not secrets.compare_digest(code, engine.claim_code) and not engine.allow_dm_reply(user.id):
        return
    ok, feedback = engine.try_claim_owner(user.id, code)
    if ok:
        feedback += "\n\n现在发送 /start 即可点按钮配置 AI 接口与群防护！"
    await msg.reply_text(feedback)


def build_private_member_menu(user_id: int, *, workbench: bool = True):
    text = (f"🛡 {__app_name_cn__}\n你的用户 ID：{user_id}\n"
            "可用 /mystatus 查看自己的处罚状态，或用 /appeal 申请复核。")
    rows = [[InlineKeyboardButton("🛡 我的处罚与申诉", callback_data="wb:mine")]] if workbench else []
    rows.append([InlineKeyboardButton("🗑 关闭面板", callback_data="nav:close")])
    return text, InlineKeyboardMarkup(rows)


def build_private_home(engine, user_id, *, bot_username="", workbench=True):
    if engine.is_owner(user_id):
        return build_start_dashboard(engine, user_id, bot_username=bot_username)
    return build_private_member_menu(user_id, workbench=workbench)


async def cmd_start_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Private /start: full dashboard for owners; minimal 2-line neutral reply (rate-limited) for others."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return

    args = getattr(context, "args", None) or []
    if len(args) == 1 and args[0].startswith("worlds_"):
        from .worlds_panel import worlds_start
        if await worlds_start(update,context):
            return
    if len(args) == 1 and args[0].startswith("games_"):
        from .games_panel import games_start
        if await games_start(update,context):
            return
    if len(args) == 1 and args[0].startswith("shop_"):
        from .shop_panel import shop_start

        if await shop_start(update, context):
            return
    if len(args) == 1 and args[0].startswith(("mv22_", "mv22t_", "mv22x_")):
        from .moderation_v22 import handle_start

        if await handle_start(update, context):
            return
    if len(args) == 1 and args[0].startswith("ops_"):
        from .ops_v22 import ops_v22_start

        if await ops_v22_start(update, context):
            return
    if len(args) == 1 and args[0].startswith("appeal_"):
        token = args[0].removeprefix("appeal_")
        if len(token) == 16 and all(ch in "0123456789abcdef" for ch in token):
            await show_appeals(update, context, token=token)
            return

    # Non-owners (including before owner is bound): rate-limited minimal 2-line reply.
    # Reveals ZERO internal state (no model name, no vision status, no unbound/claim hint).
    if not engine.is_owner(user.id):
        if not engine.allow_dm_reply(user.id):
            return
        text, markup = build_private_member_menu(user.id, workbench=bool(context.application.bot_data.get("workbench")))
        await msg.reply_text(text, reply_markup=markup)
        return

    engine.clear_owner_input_state(user.id)
    bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
    text, markup = build_start_dashboard(engine, user.id, bot_username=bot_uname)
    await msg.reply_text(text, reply_markup=markup)


async def cmd_start_group(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the group setup guide to verified administrators."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    if not await engine.check_message_admin_perm(
        context.bot, msg, user=user, require_restrict=True, allow_readonly_sender_chat=True
    ):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
    dm_hint = (
        f"私聊 https://t.me/{bot_uname} 发送 /start"
        if bot_uname
        else "私聊机器人发送 /start"
    )
    text = (
        f"🛡 {__app_name_cn__} 正在守护本群！\n\n"
        f"• 群内设置：发送 /config 或点击下方按钮打开可视化面板\n"
        f"• 全局战报 / 改 AI Key / 换头像：{dm_hint}\n"
        f"• 常用群指令：/config、/settopic、/antiraid、/trust、/sban、/spam\n"
        f"（本提示 30 秒后自动清理）"
    )
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("⚙️ 打开本群管理面板", callback_data=f"cfg:open:{gs.chat_id}")]
    ]
    if bot_uname:
        buttons.append(
            [InlineKeyboardButton("🤖 前往私聊主控台", url=f"https://t.me/{bot_uname}?start=panel")]
        )
    sent = await msg.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    sent_mid = getattr(sent, "message_id", None)
    if isinstance(sent_mid, int):
        asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent_mid, 30))


async def _process_admin_config_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, override_uid: Optional[int] = None
) -> bool:
    """Process guided text input for per-group GUI settings (works in group, anonymous admin, & private DM)."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    actor_uid = override_uid if override_uid is not None else (user.id if user else None)
    if not msg or actor_uid is None:
        return False

    if (msg.chat.id, actor_uid) not in engine.pending_admin_input:
        return False

    pending = engine.pop_admin_input_state(msg.chat.id, actor_uid)
    if not pending:
        return False

    if pending.field_name.startswith("appeal_"):
        from .appeal_panel import receive_input
        await receive_input(engine, context.bot, msg, actor_uid, pending)
        return True

    target_cid = pending.target_group_id
    if not engine.is_group_allowed(target_cid):
        return True
    if not await engine.check_admin_perm(
        context.bot, target_cid, actor_uid, require_restrict=True, fresh=True
    ):
        return True

    if not await module_allowed(engine, context.bot, target_cid, actor_uid, "config", require_restrict=True):
        await msg.reply_text("模块权限已变化，本次设置未保存。")
        return True
    is_group_chat = msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    if is_group_chat:
        # Exempt authorized admin config input from Group 1 moderation
        engine.mark_command_handled(msg.chat.id, msg.message_id)

    gs = engine.get_group_settings(target_cid)
    raw_text = (msg.text or "").strip()
    cancel_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ 取消输入", callback_data=f"cfg:an_cancel:{target_cid}")]]
    )

    notice = ""
    if pending.field_name in ("budget_req", "budget_tok"):
        if not engine.is_owner(actor_uid) or is_group_chat:
            await msg.reply_text("仅主人可在私聊修改 AI 预算。")
            return True
        maximum = 1000000 if pending.field_name == "budget_req" else 1000000000
        try:
            if not raw_text.isascii() or not raw_text.isdecimal() or len(raw_text) > 10:
                raise ValueError
            n = int(raw_text)
            if not 0 <= n <= maximum:
                raise ValueError
        except ValueError:
            engine.set_admin_input_state(msg.chat.id,actor_uid,target_cid,pending.field_name,pending.panel_msg_id)
            await msg.reply_text(f"⚠️ 请输入 0～{maximum} 的整数，0 表示不限。",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消",callback_data=f"cfg:budget_cancel:{target_cid}")]]))
            return True
        req,tok = engine.ai_usage.limits(target_cid)
        if pending.field_name == "budget_req":
            req = n
            notice = f"✅ 已保存每日请求上限：{n or '不限'}"
        else:
            tok = n
            notice = f"✅ 已保存每日 Token 上限：{n or '不限'}"
        engine.ai_usage.set_limits(target_cid,req,tok)
        text,markup=build_budget_view(engine,gs,notice=notice)
        await msg.reply_text(text,reply_markup=markup)
        return True
    elif pending.field_name == "audit_recipient":
        notice = await _bind_audit_recipient(engine, context.bot, gs, raw_text, actor_uid=actor_uid)
    elif pending.field_name == "announce_template":
        if raw_text.lower() in {"默认", "恢复默认", "reset", "default"}:
            gs.announce_template = ""
            engine.storage.save_group(gs)
            notice = "✅ 已恢复默认封禁播报文案！"
        elif not raw_text or len(raw_text) > ANNOUNCE_MAX_TEMPLATE_LEN:
            engine.set_admin_input_state(
                msg.chat.id, actor_uid, target_cid, "announce_template", pending.panel_msg_id
            )
            sent_err = await msg.reply_text(
                f"⚠️ 播报文案不能为空，且长度需在 {ANNOUNCE_MAX_TEMPLATE_LEN} 字以内。请重新发送（发送「默认」可恢复默认文案）：",
                reply_markup=cancel_markup,
            )
            if is_group_chat:
                sent_mid = getattr(sent_err, "message_id", None)
                if isinstance(sent_mid, int):
                    asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent_mid, 20))
            return True
        else:
            gs.announce_template = raw_text
            engine.storage.save_group(gs)
            notice = "✅ 已保存自定义封禁播报文案！"
    elif pending.field_name == "announce_delete_seconds":
        parsed = parse_delete_delay_input(raw_text)
        if parsed is None:
            engine.set_admin_input_state(
                msg.chat.id, actor_uid, target_cid, "announce_delete_seconds", pending.panel_msg_id
            )
            sent_err = await msg.reply_text(
                "⚠️ 时间格式无效！请发送 10秒 ~ 24小时 的时间（纯数字按分钟计，如 30、45s、15m、2h；发送 0 或「不删」表示永久保留）：",
                reply_markup=cancel_markup,
            )
            if is_group_chat:
                sent_mid = getattr(sent_err, "message_id", None)
                if isinstance(sent_mid, int):
                    asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent_mid, 20))
            return True
        gs.announce_delete_seconds = parsed
        engine.storage.save_group(gs)
        notice = f"✅ 自动删除时间已更新为：{format_delete_delay(parsed)}"
    else:
        return True

    gs = engine.get_group_settings(target_cid)
    view = build_log_view if pending.field_name == "audit_recipient" else build_announce_view
    text, markup = view(engine, gs, notice=notice)
    edited = False
    if pending.panel_msg_id and hasattr(context.bot, "edit_message_text"):
        try:
            await context.bot.edit_message_text(
                chat_id=pending.panel_chat_id,
                message_id=pending.panel_msg_id,
                text=text,
                reply_markup=markup,
            )
            edited = True
        except TelegramError:
            pass
    if not edited:
        await msg.reply_text(text, reply_markup=markup)
    elif is_group_chat:
        # Keep the group chat tidy after saving the admin's input message
        asyncio.create_task(_delete_later(context.bot, msg.chat.id, msg.message_id, 3))
    return True


async def _receive_extension_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    engine = context.application.bot_data["engine"]
    extensions = getattr(engine, "community_extensions", None)
    if extensions and await extensions.receive(update, context):
        return True
    if getattr(engine, "ops_v22", None):
        from .ops_v22 import ops_v22_input

        if await ops_v22_input(update, context):
            return True
    if getattr(engine, "mod_v22", None):
        from .moderation_v22 import consume_panel_input

        if await consume_panel_input(update, context):
            return True
    return False


async def handle_group_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group-chat O(1) handler for guided admin GUI text input (supports anonymous admins too!)."""
    msg = update.message
    user = update.effective_user
    if not msg or msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    engine: GuardEngine = context.application.bot_data["engine"]
    community_panel = context.application.bot_data.get("community_panel")
    if community_panel and await community_panel.receive(update, context):
        return
    if await _receive_extension_input(update, context):
        return
    if not getattr(msg, "text", None):
        return
    if user and (msg.chat.id, user.id) in engine.pending_admin_input:
        await _process_admin_config_input(update, context)
        return
    # Support Anonymous Group Admins replying to a GUI input prompt they triggered by button click!
    sender_chat = getattr(msg, "sender_chat", None)
    if sender_chat and sender_chat.id == msg.chat.id and engine.pending_admin_input:
        roles = roles_store(engine)
        if roles and roles.enabled(msg.chat.id):
            return
        anon_uid = await engine.resolve_anon_admin_input_uid(context.bot, msg.chat.id)
        if anon_uid is not None:
            await _process_admin_config_input(update, context, override_uid=anon_uid)


async def _diagnose_forwarded_sample(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only private DM diagnostic: inspect, AI-test, and archive any forwarded spam sample."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return

    origin = getattr(msg, "forward_origin", None)
    origin_user = getattr(origin, "sender_user", None) if origin else None
    origin_uid: Optional[int] = getattr(origin_user, "id", None) if origin_user else None

    # Reconstruct original sender profile as faithfully as Telegram allows
    if origin_user is not None:
        orig_profile = await engine.get_profile(context.bot, origin_user)
    elif origin and getattr(origin, "sender_user_name", None):
        orig_profile = {
            "full_name": str(origin.sender_user_name),
            "username": "(转发隐私隐藏)",
            "bio": "",
            "personal_channel": "",
            "personal_channel_bio": "",
            "has_photo": None,
        }
    else:
        och = (getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)) if origin else None
        orig_profile = {
            "full_name": (getattr(och, "title", "") or "") if och else "",
            "username": f"@{och.username}" if (och and getattr(och, "username", None)) else "(无)",
            "bio": "",
            "personal_channel": "",
            "personal_channel_bio": "",
            "has_photo": None,
        }

    xray = extract_xray(msg, is_edited=False)
    raw_payload = inspect_raw_message_fields(msg)
    want_vision = engine.llm.review_vision_supported
    image_data_url = await extract_image_data_url(context.bot, msg) if want_vision else None

    summary = xray.format_for_ai(
        profile=orig_profile,
        recent_context=[],
        user_fragments=[],
        clean_count=0,
        vision_attached=bool(image_data_url),
    )
    profile_flags, profile_boost, _ = analyze_profile_risk(orig_profile, clean_count=0)
    has_promo_profile = any(("隔断混淆" in f or "引流" in f) for f in profile_flags)

    raw_score = -1
    eff_score = -1
    ai_reason = "未配置 AI 模型（仅保存原始透视样本）"
    ai_label = "未评分"
    used_vision = None
    ai_route = ""
    vis_line = "无有效 AI 裁决；未确认识图"
    if engine.llm.is_configured:
        try:
            verdict = await engine.llm.classify(
                summary_text=summary,
                group_topic="",
                image_data_url=image_data_url,
                allow_vision=True,
            )
            raw_score = verdict.score
            eff_score = raw_score
            min_ai = 35 if has_promo_profile else 45
            if profile_boost > 0 and raw_score >= min_ai:
                eff_score = min(100, raw_score + profile_boost)
            ai_label = "广告／高度可疑" if verdict.is_spam else "正常／轻疑似（不能据此处罚）"
            ai_reason = verdict.reason or "(无)"
            used_vision = verdict.used_vision
            ai_route = verdict.provider_route
            vis_line = vision_result_label(verdict, bool(image_data_url))
        except Exception as exc:
            ai_reason = f"AI 试跑异常: {type(exc).__name__}"

    origin_desc = xray.forward_from or str(getattr(origin, "type", "forwarded"))
    sample_id = engine.storage.save_forwarded_sample(
        owner_id=user.id,
        origin_desc=origin_desc,
        origin_user_id=origin_uid,
        origin_profile=orig_profile,
        media_type=xray.media_type or "",
        raw_payload=raw_payload,
        xray_summary=summary,
        vision_attached=bool(image_data_url),
        ai_score=eff_score,
        ai_reason=ai_reason,
        vision_used=used_vision,
        ai_route=ai_route,
    )

    score_line = (
        f"• AI 实测得分：{eff_score} 分（原始 {raw_score} + 画像加权 {max(0, eff_score - raw_score)}）"
        if raw_score >= 0
        else "• AI 实测得分：未评分"
    )
    flags_line = "、".join(profile_flags) if profile_flags else "无"
    media_line = xray.media_type or ("特殊载体: " + xray.special_payload if xray.special_payload else "纯文本/无媒体")
    reply = (
        f"🔬 [AI-智能广告杀手样本诊断 #{sample_id}]\n"
        f"• 转发来源：{origin_desc}\n"
        f"• 原始载体：{media_line} | 视觉：{vis_line}\n"
        f"• 透视摘要：{xray.build_preview()[:260]}\n"
        f"• 还原资料：昵称={orig_profile.get('full_name') or '(隐藏)'}"
        f"{' | Bio=' + orig_profile['bio'][:80] if orig_profile.get('bio') else ''}"
        f"{' | 频道=' + orig_profile['personal_channel'][:80] if orig_profile.get('personal_channel') else ''}\n"
        f"• 画像信号：{flags_line}\n"
        f"{score_line}\n"
        f"• AI 标签：{ai_label}\n"
        f"• AI 判定理由：{ai_reason}\n\n"
        f"✅ 完整 Bot API 原始结构与透视快照已存档（样本 #{sample_id}），可直接在服务器查看分析！"
    )
    samples = context.application.bot_data.get("sample_actions")
    if samples:
        await samples.offer(context.bot, msg, sample_id, reply)
    else:
        await msg.reply_text(reply)


async def handle_private_owner_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles guided private-chat input for Owner AI config, DM group-panel inputs, and forwarded spam diagnostics."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or not user or msg.chat.type != ChatType.PRIVATE:
        return

    if await consume_role_input(update, context):
        return

    # A reply to an exact persisted sample card cannot fall through to
    # unrelated configuration input, even when another draft is active.
    samples = context.application.bot_data.get("sample_actions")
    if samples and engine.is_owner(user.id) and await samples.on_link(context.bot,msg):
        return

    community_panel = context.application.bot_data.get("community_panel")
    if community_panel and await community_panel.receive(update, context):
        return
    if await _receive_extension_input(update, context):
        return

    field_name = engine.pop_owner_input_state(user.id) if engine.is_owner(user.id) else None
    if not field_name:
        handled_cfg = await _process_admin_config_input(update, context)
        if not handled_cfg and engine.is_owner(user.id) and getattr(msg, "forward_origin", None) is not None:
            await _diagnose_forwarded_sample(update, context)
        return

    raw_text = (msg.text or "").strip()
    cancel_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ 取消输入", callback_data="aiconf:cancel")]]
    )

    if field_name in ("backup_base_url", "backup_model", "backup_api_key"):
        field = field_name.removeprefix("backup_")
        if field == "api_key":
            try:
                await msg.delete()
            except TelegramError:
                pass
        try:
            if not raw_text:
                raise ValueError("不能为空")
            await engine.update_backup_config(field=field,value=raw_text)
        except ValueError:
            engine.set_owner_input_state(user.id,field_name)
            await msg.reply_text("⚠️ 格式无效。地址须使用 https（仅回环可 http），模型/密钥不得含空格；先填地址。",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消",callback_data="aiconf:backup")]]))
            return
        label={"base_url":"备用接口地址","model":"备用模型名称","api_key":"备用密钥"}[field]
        notice=f"✅ {label}已保存，自动接管仍关闭，完整配置后可授权开启。"
        if field == "api_key":
            notice += "\n请确认刚才的密钥消息已删除。"
        text,markup=build_backup_view(engine,notice=notice)
        await msg.reply_text(text,reply_markup=markup)
        return

    if field_name == "api_key":
        # Best-effort cleanup of the plaintext secret message (Telegram may restrict deleting user DMs)
        try:
            await msg.delete()
        except TelegramError:
            pass
        val = _validate_api_key(raw_text)
        if not val:
            engine.set_owner_input_state(user.id, "api_key")
            await msg.reply_text(
                "⚠️ API Key 格式无效（不能包含空格或换行，且长度需在 300 字符以内）。请重新发送：",
                reply_markup=cancel_markup,
            )
            return
        await engine.update_ai_config(api_key=val)
        report = await engine.llm.probe_capabilities()
        notice = (
            f"✅ API Key 已保存并热加载（{mask_api_key(val)}）\n"
            f"• 文本连通：{'✅ ' + report.text_detail if report.text_ok else '❌ ' + report.text_detail}\n"
            f"• 主模型识图能力：{'✅ 自检通过' if report.vision_supported else '⚠️ ' + report.vision_detail}\n"
            f"🔒 安全提示：建议顺手手动删掉你刚才发送的那条 API Key 消息。"
        )
        text, markup = build_ai_config_view(engine, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    if field_name == "base_url":
        val = _validate_base_url(raw_text)
        if not val:
            engine.set_owner_input_state(user.id, "base_url")
            await msg.reply_text(
                "⚠️ 接口地址无效！远程接口必须使用 https://（防凭据明文泄露）；"
                "仅本机回环地址（localhost / 127.0.0.1 / ::1 / host.docker.internal）允许 http://。\n"
                "请重新发送，例如 https://api.deepseek.com/v1：",
                reply_markup=cancel_markup,
            )
            return
        key_cleared = await engine.update_ai_config(base_url=val)
        notice = f"✅ 接口地址已更新为：{sanitize_url_for_display(val)}"
        if key_cleared:
            notice += (
                "\n🔒 检测到接口主机已变更，已自动清空旧 API Key（防止将旧密钥发往新主机）。\n"
                "👉 请点击下方「🔑 填写 / 更换 API Key」填写新接口密钥后再探测！"
            )
        elif engine.llm.is_configured:
            report = await engine.llm.probe_capabilities()
            notice += (
                f"\n• 文本连通：{'✅ 正常' if report.text_ok else '❌ ' + report.text_detail}"
                f"\n• 识图能力：{'✅ 支持' if report.vision_supported else '⚠️ 纯文本模式'}"
            )
        text, markup = build_ai_config_view(engine, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    if field_name == "model":
        val = _validate_model_name(raw_text)
        if not val:
            engine.set_owner_input_state(user.id, "model")
            await msg.reply_text(
                "⚠️ 模型名称格式无效（不能包含空格或换行，长度 <= 120）。请重新发送，例如 deepseek-flash：",
                reply_markup=cancel_markup,
            )
            return
        await engine.update_ai_config(model=val)
        notice = f"✅ 模型名称已更新为：{val}"
        if engine.llm.is_configured:
            report = await engine.llm.probe_capabilities()
            notice += (
                f"\n• 文本连通：{'✅ 正常' if report.text_ok else '❌ ' + report.text_detail}"
                f"\n• 识图能力：{'✅ 支持' if report.vision_supported else '⚠️ 纯文本模式'}"
            )
        text, markup = build_ai_config_view(engine, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
    brand_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ 取消输入", callback_data="brand:cancel")]]
    )

    if field_name == "brand_name":
        if not raw_text or len(raw_text) > MAX_BOT_NAME_LEN:
            engine.set_owner_input_state(user.id, "brand_name")
            await msg.reply_text(
                f"⚠️ 机器人名称不能为空，且长度需在 {MAX_BOT_NAME_LEN} 字以内。请重新发送：",
                reply_markup=brand_cancel,
            )
            return
        ok, detail = await set_bot_name(engine.cfg.telegram_bot_token, raw_text)
        notice = f"✅ 机器人名称已更新为：{raw_text}" if ok else f"⚠️ 修改名称失败：{detail}"
        text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    if field_name == "brand_short_desc":
        if len(raw_text) > MAX_BOT_SHORT_DESC_LEN:
            engine.set_owner_input_state(user.id, "brand_short_desc")
            await msg.reply_text(
                f"⚠️ 简短简介长度不能超过 {MAX_BOT_SHORT_DESC_LEN} 字。请重新发送：",
                reply_markup=brand_cancel,
            )
            return
        ok, detail = await set_bot_short_description(engine.cfg.telegram_bot_token, raw_text)
        notice = "✅ 机器人简短简介已更新！" if ok else f"⚠️ 修改简介失败：{detail}"
        text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    if field_name == "brand_desc":
        if len(raw_text) > MAX_BOT_DESC_LEN:
            engine.set_owner_input_state(user.id, "brand_desc")
            await msg.reply_text(
                f"⚠️ 完整介绍长度不能超过 {MAX_BOT_DESC_LEN} 字。请重新发送：",
                reply_markup=brand_cancel,
            )
            return
        ok, detail = await set_bot_description(engine.cfg.telegram_bot_token, raw_text)
        notice = "✅ 机器人完整介绍已更新！" if ok else f"⚠️ 修改完整介绍失败：{detail}"
        text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return

    if field_name == "brand_avatar":
        photos = getattr(msg, "photo", None)
        if not photos:
            engine.set_owner_input_state(user.id, "brand_avatar")
            await msg.reply_text(
                "⚠️ 请直接发送一张图片（非文件附件）作为机器人新头像：",
                reply_markup=brand_cancel,
            )
            return
        try:
            tg_file = await photos[-1].get_file()
            raw_img = bytes(await tg_file.download_as_bytearray())
        except Exception:
            notice = "⚠️ 下载图片失败，请重试。"
            text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
            await msg.reply_text(text, reply_markup=markup)
            return
        jpeg_bytes = await transcode_avatar_jpeg(raw_img)
        if not jpeg_bytes:
            notice = "⚠️ 图片格式无效或体积过大（需 <= 5MB），请换一张图片重试。"
        else:
            ok, detail = await set_bot_profile_photo(engine.cfg.telegram_bot_token, jpeg_bytes)
            notice = "✅ 机器人头像已更换成功！" if ok else f"⚠️ 更换头像失败：{detail}"
        text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
        await msg.reply_text(text, reply_markup=markup)
        return


async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return

    if msg.chat.type == ChatType.PRIVATE:
        await cmd_start_private(update, context)
        return

    if not engine.is_group_allowed(msg.chat.id):
        if (engine.group_migrations.held(msg.chat.id) and user and engine.is_owner(user.id)):
            await msg.reply_text("群升级迁移待处理或旧群已归档，请私聊机器人 /start → 群升级数据迁移。")
        return
    if not await engine.check_message_admin_perm(
        context.bot, msg, user=user, require_restrict=True, allow_readonly_sender_chat=True
    ):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    text, markup = build_panel_view(engine, gs)
    # Clean only the exact authorized group command, not its replied-to
    # message, linked-channel forwards, or commands with additional content.
    match = re.fullmatch(r"/config(?:@([A-Za-z0-9_]{5,32}))?\s*", getattr(msg, "text", "") or "", re.IGNORECASE)
    sender_chat = getattr(msg, "sender_chat", None)
    cleanup = (
        msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        and match is not None
        and not getattr(context, "args", None)
        and not getattr(msg, "is_automatic_forward", False)
        and (not sender_chat or sender_chat.id == msg.chat.id)
        and (not match[1] or match[1].casefold() == (getattr(context.bot, "username", "") or "").casefold())
    )
    if not cleanup:
        await msg.reply_text(text, reply_markup=markup)
        return
    # Do not leave a quoted reference to the command we're about to delete.
    # Sending the panel must succeed before deleting anything.
    await msg.reply_text(text, reply_markup=markup, do_quote=False)
    try:
        await context.bot.delete_message(chat_id=msg.chat.id, message_id=msg.message_id)
    except TelegramError:
        logger.warning("群管理面板已打开，但无法清理原 /config 指令；请检查机器人删消息权限。")


async def cmd_antiraid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    if not await engine.check_message_admin_perm(context.bot, msg, user=user, require_restrict=True):
        return

    if not await message_allowed(engine, context.bot, msg, "config", require_restrict=True):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    arg = (context.args[0].lower() if context.args else "60").strip()
    if arg in {"off", "0", "stop", "关"}:
        gs.antiraid_until = 0.0
        engine.storage.save_group(gs)
        sent = await msg.reply_text("✅ 已关闭应急反炸群模式，恢复正常入群。")
    else:
        try:
            minutes = max(5, min(1440, int(arg)))
        except ValueError:
            minutes = 60
        gs.antiraid_until = time.time() + minutes * 60
        engine.storage.save_group(gs)
        sent = await msg.reply_text(
            f"🚨 已开启应急反炸群模式（持续 {minutes} 分钟）：期间新进群成员将自动静默限制，发 /antiraid off 可提前解除。"
        )
    asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent.message_id, 20))


def _record_manual_penalty(engine: GuardEngine, chat_id: int, user_id: int,
                           kind: str, *, reason: str | None = None) -> None:
    ledger = getattr(engine.storage, "workbench", None)
    if ledger is None:
        return
    try:
        if reason is None:
            ledger.clear_penalty(chat_id, user_id, kind)
        else:
            ledger.record_penalty(chat_id, user_id, kind, 0, reason)
    except sqlite3.Error:
        # Telegram already performed the action; don't claim it failed.
        logger.exception("未能更新处罚状态台账")


async def cmd_report_spam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Community /spam or /report command: forwards snapshot to admin DM with 1-click ban."""
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return

    target = msg.reply_to_message
    if not target or (not target.from_user and not target.sender_chat):
        return

    # If a properly authorized admin (incl. anonymous group admin) uses /spam, execute /sban directly
    if await engine.check_message_admin_perm(
        context.bot, msg, user=user, require_delete=True, require_restrict=True
    ) and await message_allowed(engine, context.bot, msg, "review", require_restrict=True, require_delete=True):
        await cmd_sban(update, context)
        return

    if not user or getattr(msg, "sender_chat", None):
        return
    if context.application.bot_data.get("workbench"):
        from .moderation_workbench import cmd_member_report
        from .ops_v22 import pilot_enabled

        if pilot_enabled(engine, msg.chat.id, "workbench"):
            await cmd_member_report(update, context)
            return

    # Only handle pure /spam command replies cleanly (if extra spam text attached, let group 1 audit it!)
    if context.args:
        return

    if not engine.check_and_inc_report_count(msg.chat.id, user.id, limit=5):
        return

    # Exempt command itself from moderation only after passing checks
    engine.mark_command_handled(msg.chat.id, msg.message_id)
    asyncio.create_task(_delete_later(context.bot, msg.chat.id, msg.message_id, 5))

    if target.from_user and await engine.is_group_admin(context.bot, msg.chat.id, target.from_user.id):
        return

    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    log_chat = await engine.resolve_log_chat(context.bot, gs)
    if not log_chat:
        return

    xray = extract_xray(target, is_edited=False)
    preview = xray.build_preview()
    is_ch = bool(target.sender_chat and target.sender_chat.id != msg.chat.id)
    if is_ch and target.sender_chat:
        target_label = f"[频道马甲] {target.sender_chat.title or target.sender_chat.id}"
        cb = f"upbanch:{msg.chat.id}:{target.sender_chat.id}"
        btn_label = "🚫 确认广告：封禁此频道马甲"
    else:
        target_label = f"{target.from_user.full_name} ({target.from_user.id})"
        cb = f"rptban:{msg.chat.id}:{target.from_user.id}:{target.message_id}"
        btn_label = "🚫 确认广告：删消息并永久封禁"

    text = (
        f"📣 [群友举报疑似广告]\n"
        f"📌 群组：{msg.chat.title or msg.chat.id}\n"
        f"🙋 举报人：{user.full_name} ({user.id})\n"
        f"👤 被举报者：{target_label}\n"
        f"💬 消息摘要：{preview[:400]}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(btn_label, callback_data=cb),
                InlineKeyboardButton("忽略", callback_data="noop_confirm"),
            ]
        ]
    )
    try:
        await context.bot.send_message(log_chat, text, reply_markup=keyboard)
    except TelegramError:
        pass


async def cmd_settopic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    if not await engine.check_message_admin_perm(context.bot, msg, user=user, require_restrict=True):
        return

    if not await message_allowed(engine, context.bot, msg, "config", require_restrict=True):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    topic = " ".join(context.args or []).strip()
    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    if topic.lower() in {"clear", "reset", "无", "清空"}:
        gs.group_topic = ""
        engine.storage.save_group(gs)
        await msg.reply_text("✅ 已清空群主题，恢复使用默认通用反垃圾规则。")
        return
    if not topic:
        await msg.reply_text(
            f"当前群主题：{gs.group_topic or '未设置（默认通用规则）'}\n"
            "用法：/settopic <你的群主题>\n"
            "清空：/settopic clear"
        )
        return
    gs.group_topic = topic[:120]
    engine.storage.save_group(gs)
    await msg.reply_text(f"✅ 已设置本群主题为：「{gs.group_topic}」，AI 将结合主题减少误杀。")


async def cmd_trust(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    if not await engine.check_message_admin_perm(context.bot, msg, user=user, require_restrict=True):
        return

    if not await message_allowed(engine, context.bot, msg, "config", require_restrict=True):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("请回复老群友的一条消息再发送 /trust")
        return
    target = msg.reply_to_message.from_user
    engine.storage.trust_user(msg.chat.id, target.id, target.username or target.full_name)
    sent = await msg.reply_text(f"✅ 已将 {target.full_name} ({target.id}) 加入AI-智能广告杀手永久白名单。")
    asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent.message_id, 10))
    asyncio.create_task(_delete_later(context.bot, msg.chat.id, msg.message_id, 10))


async def cmd_untrust(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    if not await engine.check_message_admin_perm(context.bot, msg, user=user, require_restrict=True):
        return

    if not await message_allowed(engine, context.bot, msg, "config", require_restrict=True):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    target_id: Optional[int] = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
    elif context.args:
        try:
            target_id = int(context.args[0])
        except ValueError:
            pass
    if not target_id:
        await msg.reply_text("请回复消息发 /untrust，或 /untrust <用户ID>")
        return
    engine.storage.untrust_user(msg.chat.id, target_id)
    sent = await msg.reply_text(f"已将 {target_id} 移出本群白名单。")
    asyncio.create_task(_delete_later(context.bot, msg.chat.id, sent.message_id, 10))


async def cmd_sban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    msg = update.message
    user = update.effective_user
    if not msg or (not user and not getattr(msg, "sender_chat", None)):
        return
    if msg.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if not engine.is_group_allowed(msg.chat.id):
        return
    # Require explicit delete + restrict rights (supports anonymous group admins without privilege escalation)
    if not await engine.check_message_admin_perm(
        context.bot, msg, user=user, require_delete=True, require_restrict=True
    ):
        return

    if not await message_allowed(engine, context.bot, msg, "review", require_restrict=True, require_delete=True):
        return

    engine.mark_command_handled(msg.chat.id, msg.message_id)
    target = msg.reply_to_message
    if not target:
        return

    # Never ban the bot itself, group admins, or the group's own/linked channel
    if target.from_user and (
        target.from_user.id == context.bot.id
        or await engine.is_group_admin(context.bot, msg.chat.id, target.from_user.id)
    ):
        return
    if target.sender_chat:
        if target.sender_chat.id == msg.chat.id:
            return
        linked_id = await engine.get_linked_chat_id(context.bot, msg.chat.id)
        if linked_id and target.sender_chat.id == linked_id:
            return

    xray = extract_xray(target, is_edited=False)
    gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
    cache_revision = engine.audit_cache_revision(msg.chat.id)
    if not await message_allowed(engine, context.bot, msg, "review", require_restrict=True, require_delete=True):
        return

    try:
        await context.bot.delete_message(msg.chat.id, target.message_id)
        await context.bot.delete_message(msg.chat.id, msg.message_id)
    except TelegramError:
        pass
    if not await message_allowed(engine, context.bot, msg, "review", require_restrict=True, require_delete=True):
        return

    try:
        if target.sender_chat and target.sender_chat.id != msg.chat.id:
            ban_result = await context.bot.ban_chat_sender_chat(msg.chat.id, target.sender_chat.id)
            target_label = f"[频道马甲] {target.sender_chat.title or target.sender_chat.id}"
            target_id = target.sender_chat.id
        elif target.from_user:
            ban_result = await context.bot.ban_chat_member(msg.chat.id, target.from_user.id, revoke_messages=True)
            _record_manual_penalty(engine, msg.chat.id, target.from_user.id, "ban", reason="管理员手动封禁")
            engine.storage.untrust_user(msg.chat.id, target.from_user.id)
            uname = f" (@{target.from_user.username})" if getattr(target.from_user, "username", None) else ""
            target_label = f"{target.from_user.full_name}{uname}"
            target_id = target.from_user.id
        else:
            return
        engine.storage.inc_metric(msg.chat.id, "bans")
        # Only cache per-chat standalone fingerprint AFTER ban succeeds (same reply guard as automatic pipeline)
        gs = engine.get_group_settings(msg.chat.id, msg.chat.title or "")
        if ban_result and (xray.allow_shared_cache() or not gs.exempt_reply_cache):
            msg_fp = engine.spam_cache.fingerprint_message(msg.chat.id, xray, None)
            if msg_fp:
                engine.spam_cache.remember(msg_fp, 100, "管理员手动封禁样本", revision=cache_revision)
        manual_reason = " ".join(getattr(context, "args", None) or []).strip() or "管理员手动封禁"
        engine.storage.log_action(
            chat_id=msg.chat.id,
            user_id=None if (target.sender_chat and target.sender_chat.id != msg.chat.id) else target_id,
            sender_chat_id=target_id if (target.sender_chat and target.sender_chat.id != msg.chat.id) else None,
            display_name=target_label,
            trigger_type="manual_sban",
            score=100,
            reason=manual_reason,
            preview=xray.build_preview(),
            dry_run=False,
        )
        await engine.announce_ban_in_group(
            context.bot,
            msg.chat.id,
            gs,
            display_name=target_label,
            actor_id=target_id,
            reason=manual_reason,
            duration="永久封禁",
            force_when_dry_run=True,
        )
    except TelegramError as exc:
        logger.warning("手动 /sban 失败: %s", exc)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    engine: GuardEngine = context.application.bot_data["engine"]
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    data = query.data

    if data in {"nav:private", "nav:close"}:
        chat = getattr(query.message, "chat", None)
        if not chat or chat.type != ChatType.PRIVATE or chat.id != user.id or getattr(user,"is_bot",False):
            await query.answer("请在本人机器人私聊操作。", show_alert=True)
            return
        engine.clear_owner_input_state(user.id)
        engine.clear_admin_input_state(chat.id, user.id)
        if data == "nav:close":
            try:
                deleted = await query.message.delete()
            except TelegramError:
                deleted = False
            await query.answer("面板已关闭" if deleted else "无法删除面板，请手动删除。", show_alert=not deleted)
            return
        text, markup = build_private_home(engine, user.id, bot_username=getattr(context.bot,"username","") or "",
            workbench=bool(context.application.bot_data.get("workbench")))
        await query.answer("已返回主菜单")
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return

    if data.startswith("deploy:"):
        chat = getattr(query.message, "chat", None)
        if not chat or chat.type != ChatType.PRIVATE or chat.id != user.id or not engine.is_owner(user.id):
            await query.answer("仅机器人主人可在私聊中更新", show_alert=True)
            return
        result = await request_update(data.partition(":")[2], user.id)
        feedback = {
            "queued": "已开始更新。完成后我会私信你。",
            "busy": "正在更新，请等待结果。",
            "stale": "这条更新通知已失效，请使用最新通知。",
            "denied": "宿主机未授权这个账号更新。",
        }
        await query.answer(feedback.get(result, "宿主机更新服务暂时不可用。"), show_alert=True)
        return

    # 1. Join captcha answer callback
    if data.startswith("cap:"):
        parts = data.split(":")
        if len(parts) == 4:
            try:
                cid = int(parts[1])
                target_uid = int(parts[2])
            except ValueError:
                return
            choice = parts[3]
            if not engine.is_group_allowed(cid):
                await query.answer("该群未在允许列表中", show_alert=True)
                return
            card = getattr(query, "message", None)
            if not card or getattr(getattr(card, "chat", None), "id", None) != cid:
                await query.answer("请使用原群当前验证按钮", show_alert=True)
                return
            ok, feedback = await engine.captcha.handle_answer(
                context.bot, cid, target_uid, user.id, choice, message_id=getattr(card, "message_id", None)
            )
            await query.answer(feedback, show_alert=not ok)
            extensions = getattr(engine, "community_extensions", None)
            chat = getattr(query.message, "chat", None)
            if (ok and extensions and chat and chat.id == cid
                    and engine.automatic_enforcement_allowed(cid)):
                await extensions.on_join(context.bot, chat, user)
        return

    if data == "noop_confirm":
        await query.answer("已处理")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    # 1b. Owner-only private-chat interactive AI configuration panel (aiconf:*)
    if data.startswith("aiconf:"):
        msg_chat = getattr(query.message, "chat", None)
        if not msg_chat or msg_chat.type != ChatType.PRIVATE:
            await query.answer("请在机器人私聊中配置 AI 引擎", show_alert=True)
            return
        if not engine.is_owner(user.id):
            await query.answer("仅超级管理员可修改 AI 引擎配置", show_alert=True)
            return

        parts = data.split(":")
        sub = parts[1] if len(parts) > 1 else ""

        if sub == "back":
            engine.clear_owner_input_state(user.id)
            await query.answer()
            bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
            text, markup = build_start_dashboard(engine, user.id, bot_username=bot_uname)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "toggle_join_guard":
            engine.clear_owner_input_state(user.id)
            new_state = not engine.is_owner_only_join_enabled()
            engine.set_owner_only_join(new_state)
            toast = (
                "已开启「仅超管可拉群」：非超管拉入新群将自动退群并私聊告警"
                if new_state
                else "已关闭「仅超管可拉群」：允许他人拉入新群（仍受 ALLOWED_GROUP_IDS 限制）"
            )
            await query.answer(toast, show_alert=True)
            bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
            text, markup = build_start_dashboard(engine, user.id, bot_username=bot_uname)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub in ("menu", "cancel"):
            engine.clear_owner_input_state(user.id)
            await query.answer("已取消输入" if sub == "cancel" else None)
            text, markup = build_ai_config_view(engine)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub.startswith("backup"):
            engine.clear_owner_input_state(user.id)
            notice = ""
            if sub in ("backup_url","backup_model","backup_key"):
                field={"backup_url":"base_url","backup_model":"model","backup_key":"api_key"}[sub]
                prompt={"base_url":"请发送备用 OpenAI 兼容地址（HTTPS，仅回环可 HTTP）",
                        "model":"请发送备用模型名称",
                        "api_key":"请发送备用服务的 API Key（不会复用主密钥，建议及时删除原消息）"}[field]
                engine.clear_admin_input_state(msg_chat.id,user.id)
                engine.set_owner_input_state(user.id,"backup_"+field)
                await query.answer("请私聊输入")
                await query.edit_message_text(prompt,reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("取消",callback_data="aiconf:backup")]]))
                return
            if sub == "backup_confirm":
                await query.answer()
                nonce=engine.begin_backup_consent(user.id)
                vals=engine.backup_config()
                await query.edit_message_text(
                    "确认允许备用 AI 接收待审核聊天摘要及必要图片？主模型故障时将自动发送到你配置的备用地址，可能产生额外费用。"
                    f"\n备用接口：{sanitize_url_for_display(vals['base_url'])}\n备用模型：{vals['model'] or '未设置'}",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("确认授权开启",callback_data=f"aiconf:backup_on:{nonce}"),
                        InlineKeyboardButton("取消",callback_data="aiconf:backup")]]))
                return
            try:
                if sub == "backup_on":
                    await engine.confirm_backup_consent(user.id,parts[2] if len(parts)==3 else "")
                    notice = "✅ 已授权开启自动接管。"
                elif sub == "backup_off":
                    await engine.update_backup_config(field="enabled", value="0")
                    notice = "✅ 自动接管已关闭。"
                elif sub == "backup_clear":
                    await engine.update_backup_config(field="api_key",value="")
                    notice = "✅ 备用密钥已清除，自动接管已关闭。"
                elif sub == "backup_test":
                    await query.answer("测试中（发送合成探针，不发送群聊数据）")
                    report=await engine.probe_backup()
                    notice=("✅ 文本连通" if report.text_ok else "❌ 文本测试失败")+("；识图通过" if report.vision_supported else "；识图未通过")
                elif sub != "backup":
                    await query.answer("未知操作")
                    return
            except ValueError as exc:
                notice=f"⚠️ {exc}"
            if sub != "backup_test":
                await query.answer(notice[:180] or "已打开主备设置")
            text,markup=build_backup_view(engine,notice=notice)
            try:
                await query.edit_message_text(text,reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "preset" and len(parts) == 3 and parts[2] in _AI_PRESETS:
            engine.clear_owner_input_state(user.id)
            label, base_url, model = _AI_PRESETS[parts[2]]
            key_cleared = await engine.update_ai_config(base_url=base_url, model=model)
            notice = f"✅ 已套用 {label} 预设：{model}"
            if key_cleared:
                await query.answer(f"已切换为 {label}，旧 Key 已清空，请填写新 Key")
                notice += (
                    "\n🔒 检测到服务商已变更，已自动清空旧 API Key（防止向新主机发送旧凭据）。\n"
                    "👉 请点击下方「🔑 填写 / 更换 API Key」填写该服务商的密钥！"
                )
            elif engine.llm.is_configured:
                await query.answer(f"已切换为 {label}，正在探测连通与识图...")
                report = await engine.llm.probe_capabilities()
                notice += (
                    f"\n• 文本连通：{'✅ 正常' if report.text_ok else '❌ ' + report.text_detail}"
                    f"\n• 识图能力：{'✅ 支持' if report.vision_supported else '⚠️ 纯文本模式'}"
                )
            else:
                await query.answer(f"已套用 {label} 预设，请再点「填写 API Key」")
                notice += "\n👉 接下来点击下方「🔑 填写 / 更换 API Key」即可启用！"
            text, markup = build_ai_config_view(engine, notice=notice)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "ask" and len(parts) == 3 and parts[2] in ("api_key", "model", "base_url"):
            field = parts[2]
            engine.clear_admin_input_state(msg_chat.id, user.id)
            engine.set_owner_input_state(user.id, field)
            prompts = {
                "api_key": (
                    "🔑 请直接发送你的 API Key（5 分钟内有效）：\n"
                    "例如：sk-xxxxxxxxxxxx\n\n"
                    "发送后将自动保存、热加载并测试连通与多模态识图（无需重启服务）。"
                ),
                "model": (
                    f"✏️ 请直接发送模型名称（当前：{engine.llm.model or '未设置'}）：\n"
                    "例如：deepseek-flash、gpt-5-mini、gemini-2.5-flash、qwen-vl-max"
                ),
                "base_url": (
                    f"🔗 请直接发送 OpenAI 兼容接口地址 Base URL（当前：{sanitize_url_for_display(engine.llm.base_url)}）：\n"
                    "远程接口必须使用 https://（仅本机回环地址允许 http://），例如 https://api.deepseek.com/v1"
                ),
            }
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ 取消输入", callback_data="aiconf:cancel")]]
            )
            await query.answer("请直接发送内容")
            try:
                await query.edit_message_text(prompts[field], reply_markup=cancel_kb)
            except TelegramError:
                pass
            return

        if sub == "test":
            engine.clear_owner_input_state(user.id)
            await query.answer("正在测试接口连通与多模态识图，请稍候...")
            report = await engine.llm.probe_capabilities()
            notice = (
                f"🧪 探测结果：\n"
                f"• 文本连通：{'✅ ' + report.text_detail if report.text_ok else '❌ ' + report.text_detail}\n"
                f"• 识图能力：{'✅ ' + report.vision_detail if report.vision_supported else '⚠️ ' + report.vision_detail}"
            )
            text, markup = build_ai_config_view(engine, notice=notice)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "clear_key":
            engine.clear_owner_input_state(user.id)
            await engine.update_ai_config(api_key="")
            await query.answer("已清除 API Key，切回纯本地基础防护模式")
            text, markup = build_ai_config_view(
                engine, notice="🧹 已清除 API Key，当前已切回零成本「纯本地基础防护模式」。"
            )
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "reset_env":
            engine.clear_owner_input_state(user.id)
            await engine.reset_ai_config_to_env()
            await query.answer("已恢复服务器 .env 默认配置，正在重新探测...")
            report = await engine.llm.probe_capabilities()
            notice = (
                f"↩️ 已恢复服务器 .env 默认配置：\n"
                f"• 文本连通：{'✅ 正常' if report.text_ok else '⚠️ ' + report.text_detail}"
            )
            text, markup = build_ai_config_view(engine, notice=notice)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        await query.answer("未知操作")
        return

    # 1c. Owner-only private-chat bot branding panel (brand:* — avatar, name, short/full description)
    if data.startswith("brand:"):
        msg_chat = getattr(query.message, "chat", None)
        if not msg_chat or msg_chat.type != ChatType.PRIVATE:
            await query.answer("请在机器人私聊中修改机器人形象资料", show_alert=True)
            return
        if not engine.is_owner(user.id):
            await query.answer("仅超级管理员可修改机器人头像、名称与简介", show_alert=True)
            return

        bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
        parts = data.split(":")
        sub = parts[1] if len(parts) > 1 else ""

        if sub == "back":
            engine.clear_owner_input_state(user.id)
            await query.answer()
            text, markup = build_start_dashboard(engine, user.id, bot_username=bot_uname)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub in ("menu", "cancel"):
            engine.clear_owner_input_state(user.id)
            await query.answer("已取消输入" if sub == "cancel" else None)
            text, markup = build_branding_view(engine, bot_username=bot_uname)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "apply_all":
            engine.clear_owner_input_state(user.id)
            await query.answer("正在一键应用AI-智能广告杀手官方头像、名称与简介，请稍候...")
            results = await apply_default_branding(engine.cfg.telegram_bot_token)
            text, markup = build_branding_view(
                engine, bot_username=bot_uname, notice=format_branding_results(results)
            )
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "apply_avatar":
            engine.clear_owner_input_state(user.id)
            await query.answer("正在更换AI-智能广告杀手官方头像，请稍候...")
            if not DEFAULT_AVATAR_PATH.is_file():
                notice = "⚠️ 未找到内置AI-智能广告杀手头像文件 assets/avatar.jpg"
            else:
                ok, detail = await set_bot_profile_photo(
                    engine.cfg.telegram_bot_token, DEFAULT_AVATAR_PATH.read_bytes()
                )
                notice = "✅ 已更换为AI-智能广告杀手官方头像！" if ok else f"⚠️ 更换头像失败：{detail}"
            text, markup = build_branding_view(engine, bot_username=bot_uname, notice=notice)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if sub == "ask" and len(parts) == 3 and parts[2] in ("name", "short_desc", "desc", "avatar"):
            target_field = parts[2]
            engine.clear_admin_input_state(msg_chat.id, user.id)
            engine.set_owner_input_state(user.id, f"brand_{target_field}")
            prompts = {
                "name": (
                    f"✏️ 请直接发送新的机器人名称（最多 {MAX_BOT_NAME_LEN} 字，5 分钟内有效）：\n"
                    f"例如：{DEFAULT_BOT_NAME}"
                ),
                "short_desc": (
                    f"📝 请直接发送新的机器人简短简介（主页 About 展示，最多 {MAX_BOT_SHORT_DESC_LEN} 字）：\n"
                    f"例如：{DEFAULT_BOT_SHORT_DESC}"
                ),
                "desc": (
                    f"📄 请直接发送新的机器人完整介绍（首次点开 /start 前展示，最多 {MAX_BOT_DESC_LEN} 字）：\n"
                    f"例如：{DEFAULT_BOT_DESC}"
                ),
                "avatar": (
                    "📷 请直接发送一张图片作为机器人的新头像（5 分钟内有效）：\n"
                    "将自动居中裁剪为正方形 JPG 并立即更新。"
                ),
            }
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ 取消输入", callback_data="brand:cancel")]]
            )
            await query.answer("请直接发送内容")
            try:
                await query.edit_message_text(prompts[target_field], reply_markup=cancel_kb)
            except TelegramError:
                pass
            return

        await query.answer("未知操作")
        return

    # 1d. Owner-only private-chat runtime status & audit reports (stats:*)
    if data.startswith("stats:"):
        msg_chat = getattr(query.message, "chat", None)
        if not msg_chat or msg_chat.type != ChatType.PRIVATE:
            await query.answer("请在机器人私聊中查看运行状态与战报", show_alert=True)
            return
        if not engine.is_owner(user.id):
            await query.answer("仅超级管理员可查看全局运行状态", show_alert=True)
            return
        sub = data.split(":", 1)[1] if ":" in data else "overview"
        bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
        if sub == "back":
            await query.answer()
            text, markup = build_start_dashboard(engine, user.id, bot_username=bot_uname)
        elif sub in ("overview", "kills", "suspects", "ai", "providers_day", "providers_week"):
            await query.answer("已刷新")
            text, markup = build_stats_view(engine, view=sub)
        else:
            await query.answer("未知视图")
            return
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return

    # 2. Unban & whitelist from audit card
    if data.startswith("unban:"):
        try:
            _, cid_s, uid_s = data.split(":", 2)
            cid, uid = int(cid_s), int(uid_s)
        except ValueError:
            return
        if not engine.is_group_allowed(cid):
            await query.answer("该群未在允许列表中", show_alert=True)
            return
        if not await engine.check_admin_perm(
            context.bot, cid, user.id, require_restrict=True, fresh=True
        ):
            await query.answer("仅拥有封禁权限的群管理员可操作", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "appeal", require_restrict=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.unban_chat_member(cid, uid, only_if_banned=True)
            _record_manual_penalty(engine, cid, uid, "ban")
            engine.storage.moderation.invalidate(cid, uid)
            engine.storage.trust_user(cid, uid, f"unbanned_by_{user.id}")
            await query.answer("已解封并加入永久白名单！", show_alert=True)
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n✅ 已被 {user.full_name} 解封并加入永久白名单"
            )
        except TelegramError as exc:
            await query.answer(f"解封失败: {exc}", show_alert=True)
        return

    # 3. Gray-zone review: upgrade mute -> permanent ban
    if data.startswith("upban:"):
        try:
            _, cid_s, uid_s = data.split(":", 2)
            cid, uid = int(cid_s), int(uid_s)
        except ValueError:
            return
        if not engine.is_group_allowed(cid):
            await query.answer("该群未在允许列表中", show_alert=True)
            return
        if not await engine.check_admin_perm(
            context.bot, cid, user.id, require_delete=True, require_restrict=True, fresh=True
        ):
            await query.answer("仅拥有删消息+封禁权限的群管理员可操作", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.ban_chat_member(cid, uid, revoke_messages=True)
            _record_manual_penalty(engine, cid, uid, "ban", reason="管理员复核封禁")
            engine.storage.inc_metric(cid, "bans")
            gs = engine.get_group_settings(cid)
            await engine.announce_ban_in_group(
                context.bot,
                cid,
                gs,
                display_name=f"用户 {uid}",
                actor_id=uid,
                reason="管理员复核确认广告，升级封禁",
                duration="永久封禁",
                force_when_dry_run=True,
            )
            await query.answer("已升级为永久封禁！", show_alert=True)
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n🚫 已被 {user.full_name} 确认并升级为永久封禁"
            )
        except TelegramError as exc:
            await query.answer(f"封禁失败: {exc}", show_alert=True)
        return

    # 4. Channel identity gray-zone / report ban
    if data.startswith("upbanch:"):
        try:
            _, cid_s, scid_s = data.split(":", 2)
            cid, scid = int(cid_s), int(scid_s)
        except ValueError:
            return
        if not engine.is_group_allowed(cid):
            await query.answer("该群未在允许列表中", show_alert=True)
            return
        if not await engine.check_admin_perm(
            context.bot, cid, user.id, require_delete=True, require_restrict=True, fresh=True
        ):
            await query.answer("仅拥有删消息+封禁权限的群管理员可操作", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.ban_chat_sender_chat(cid, scid)
            engine.storage.inc_metric(cid, "bans")
            gs = engine.get_group_settings(cid)
            await engine.announce_ban_in_group(
                context.bot,
                cid,
                gs,
                display_name=f"[频道马甲] {scid}",
                actor_id=scid,
                reason="管理员复核确认广告频道，永久封禁",
                duration="永久封禁",
                force_when_dry_run=True,
            )
            await query.answer("已永久封禁该频道马甲！", show_alert=True)
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n🚫 已被 {user.full_name} 确认永久封禁频道马甲"
            )
        except TelegramError as exc:
            await query.answer(f"封禁频道失败: {exc}", show_alert=True)
        return

    # 5. Gray-zone review: unmute & trust
    if data.startswith("unmute:"):
        try:
            _, cid_s, uid_s = data.split(":", 2)
            cid, uid = int(cid_s), int(uid_s)
        except ValueError:
            return
        if not engine.is_group_allowed(cid):
            await query.answer("该群未在允许列表中", show_alert=True)
            return
        if not await engine.check_admin_perm(
            context.bot, cid, user.id, require_restrict=True, fresh=True
        ):
            await query.answer("仅拥有封禁权限的群管理员可操作", show_alert=True)
            return
        perms = DEFAULT_UNMUTE_PERMS
        try:
            cinfo = await context.bot.get_chat(cid)
            if getattr(cinfo, "permissions", None):
                perms = cinfo.permissions
        except TelegramError:
            pass
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.restrict_chat_member(cid, uid, permissions=perms)
            _record_manual_penalty(engine, cid, uid, "mute")
            engine.storage.trust_user(cid, uid, f"unmuted_by_{user.id}")
            await query.answer("已解除禁言并加入白名单！", show_alert=True)
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n✅ 已被 {user.full_name} 放行解禁并加入永久白名单"
            )
        except TelegramError as exc:
            await query.answer(f"解禁失败: {exc}", show_alert=True)
        return

    # 6. Community /spam report or swarm per-person remote ban
    if data.startswith("rptban:"):
        try:
            _, cid_s, uid_s, mid_s = data.split(":", 3)
            cid, uid, mid = int(cid_s), int(uid_s), int(mid_s)
        except ValueError:
            return
        if not engine.is_group_allowed(cid):
            await query.answer("该群未在允许列表中", show_alert=True)
            return
        if not await engine.check_admin_perm(
            context.bot, cid, user.id, require_delete=True, require_restrict=True, fresh=True
        ):
            await query.answer("仅拥有删消息+封禁权限的群管理员可操作", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.delete_message(cid, mid)
        except TelegramError:
            pass
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("没有该模块的管理权限。", show_alert=True)
            return
        try:
            await context.bot.ban_chat_member(cid, uid, revoke_messages=True)
            _record_manual_penalty(engine, cid, uid, "ban", reason="管理员复核封禁")
            engine.storage.inc_metric(cid, "bans")
            gs = engine.get_group_settings(cid)
            await engine.announce_ban_in_group(
                context.bot,
                cid,
                gs,
                display_name=f"用户 {uid}",
                actor_id=uid,
                reason="管理员核实举报/团伙广告",
                duration="永久封禁",
                force_when_dry_run=True,
            )
            await query.answer("已远程删消息并永久封禁！", show_alert=True)
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n🚫 已被 {user.full_name} 远程封禁 ({uid})"
            )
        except TelegramError as exc:
            await query.answer(f"封禁失败: {exc}", show_alert=True)
        return

    # 7. /config panel interactive buttons
    if not data.startswith("cfg:"):
        return
    parts = data.split(":")
    if len(parts) != 3:
        return
    action = parts[1]
    try:
        cid = int(parts[2])
    except ValueError:
        return

    panel_chat = getattr(query.message, "chat", None)
    panel_chat_id = getattr(panel_chat, "id", None)
    private_panel = bool(panel_chat and getattr(panel_chat, "type", None)==ChatType.PRIVATE and panel_chat_id==user.id)
    if (not private_panel and panel_chat_id != cid) or getattr(user, "is_bot", False):
        await query.answer("请在原群或本人私聊操作管理面板", show_alert=True)
        return

    if not engine.is_group_allowed(cid):
        await query.answer("该群未在 ALLOWED_GROUP_IDS 允许列表中", show_alert=True)
        return

    if not await engine.check_admin_perm(
        context.bot, cid, user.id, require_restrict=True, fresh=True
    ):
        await query.answer("仅拥有封禁/限制成员权限的本群管理员可修改配置", show_alert=True)
        return

    if action == "roles":
        await open_roles(engine, context.bot, query, cid)
        return
    if not await module_allowed(engine, context.bot, cid, user.id, cfg_module(action), require_restrict=True):
        await query.answer("没有这个模块的管理权限。请联系群主分配。", show_alert=True)
        return

    panel_msg_id = getattr(query.message, "message_id", 0) or 0

    def clear_panel_input():
        # Navigating or closing one group's panel must not discard a pending
        # form for a different group in the same personal DM.
        pending=engine.pending_admin_input.get((panel_chat_id,user.id))
        if pending and pending.target_group_id==cid:
            engine.clear_admin_input_state(panel_chat_id,user.id)

    if action == "close":
        clear_panel_input()
        try:
            deleted = await query.message.delete()
        except TelegramError:
            await query.answer("无法删除面板，请检查机器人删消息权限或手动删除。", show_alert=True)
            return
        if deleted is False:
            await query.answer("未能删除面板，请手动删除。", show_alert=True)
            return
        await query.answer("面板已关闭")
        return

    if action.startswith("imp_"):
        from .impersonation import handle_panel
        await handle_panel(engine, context.bot, query, action, cid)
        return

    if action.startswith("appeal_") and action != "appeal_toggle":
        from .appeal_panel import handle_panel
        await handle_panel(engine, context.bot, query, action, cid)
        return

    gs = engine.get_group_settings(cid)
    toast = "已更新"

    if action == "open" or action == "detail" or action in {"cat_"+name for name in CONFIG_CATEGORIES}:
        clear_panel_input()
        page=_config_action_page(action)
        toast = "已打开面板" if page=="root" else ("详细运行状态" if page=="detail" else CONFIG_CATEGORIES[page][0])
    elif action in ("diagnosis_menu", "diagnosis_toggle"):
        from .review_diagnosis import view
        if action == "diagnosis_toggle":
            on = not engine.diagnosis.state(cid)[0]
            engine.diagnosis.set(cid, on)
            notice = "✅ 已开启后续诊断记录。" if on else "✅ 已关闭并清除本群诊断记录。"
        else:
            notice = ""
        text, markup = view(engine,cid,notice)
        await query.answer("已更新" if notice else "诊断设置")
        try:
            await query.edit_message_text(text,reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in ("cache_menu", "cache_clear"):
        if action == "cache_clear":
            engine.invalidate_audit_cache(cid)
            notice = "✅ 已使本群旧广告缓存、上下文疑似提示和旧重复升权记录失效；其他群不受影响。"
        else:
            notice = ""
        (global_state, group_state), cached, flagged = engine.audit_cache_status(cid)
        causes = {"group_created": "新增群设置", "group_rules": "审核规则变更",
                  "group_removed": "群设置移除", "group_moved": "群迁移",
                  "model_config": "模型配置变更", "runtime_model": "运行模型配置同步",
                  "rollout": "审核试点全局策略变更", "rollout_group": "本群审核试点变更",
                  "wind_control": "审核与风控设置变更", "manual": "管理员手动失效"}
        text = (
            f"♻️ 审核缓存 · {gs.chat_title or cid}\n"
            f"全局代次：{global_state[0]}（{causes.get(global_state[2], '初始')}）\n"
            f"本群代次：{group_state[0]}（{causes.get(group_state[2], '初始')}）\n"
            f"当前有效广告缓存：{cached} 条；上下文疑似提示：{flagged} 条\n\n"
            "更改审核规则、群主题或模型配置后自动切换代次；旧广告缓存、疑似提示和旧重复升权不能跨代使用。"
            "未完成的旧审核不会污染新缓存。手动失效只影响本群，审计日志及处罚历史不会删除。"
            + ("\n\n" + notice if notice else "")
        )
        await query.answer("已使本群旧缓存失效" if notice else "审核缓存")
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("♻️ 本群缓存立即失效", callback_data=f"cfg:cache_clear:{cid}")],
            [InlineKeyboardButton("⬅️ 运维与权限", callback_data=f"cfg:cat_ops:{cid}"),
             InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}"),],
        ])
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in ("rate_menu", "rate_toggle"):
        # Require live Telegram rights for this safety control (not global-owner bypass).
        from .guard import _extract_member_rights
        try:
            rights = _extract_member_rights(await context.bot.get_chat_member(cid, user.id))
        except TelegramError:
            await query.answer("权限查询失败，未修改限流设置", show_alert=True)
            return
        if not rights.satisfies(require_delete=True, require_restrict=True):
            await query.answer("仅本群有删除及限制权限的真实管理员可查看或修改", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("审核权限已变化。", show_alert=True)
            return
        if action == "rate_toggle":
            enabled = engine.moderation_rate.toggle(cid)
            await query.answer(f"已{'开启' if enabled else '关闭'}短时安全重试")
        else:
            await query.answer("Telegram 限流处理")
        text,markup = build_rate_view(engine, gs)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in ("budget_menu", "budget_cancel", "budget_req", "budget_tok", "budget_reviews",
                    "providers_day", "providers_week"):
        if action in ("providers_day", "providers_week"):
            try:
                await context.bot.send_message(user.id, f"群 {gs.chat_title or cid}\n" +
                    engine.ai_usage.provider_report(cid,days=7 if action=="providers_week" else 1),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 返回 AI 安全与预算",callback_data=f"cfg:budget_menu:{cid}")]]))
            except TelegramError:
                await query.answer("请先私聊机器人 /start",show_alert=True)
                return
            await query.answer("已发送本群分项用量到私聊")
            return
        if action == "budget_reviews":
            records = engine.ai_usage.recent_reviews(cid)
            lines = [f"📋 群 {gs.chat_title or cid} · 近期 AI 人工检查记录",
                     "记录仅表示曾暂停 AI 处置，并非当前处罚状态。请核对原消息及审核工作台。"]
            rows=[]
            for r in records:
                lines.append(f"#{r['mid']} · {r['reason']}")
                if str(cid).startswith("-100"):
                    rows.append([InlineKeyboardButton(f"查看原消息 #{r['mid']}",url=f"https://t.me/c/{str(cid)[4:]}/{r['mid']}")])
            if not records:
                lines.append("暂无记录")
            rows.append([InlineKeyboardButton("⬅️ 返回 AI 安全与预算",callback_data=f"cfg:budget_menu:{cid}")])
            try:
                await context.bot.send_message(user.id,"\n".join(lines),reply_markup=InlineKeyboardMarkup(rows))
            except TelegramError:
                await query.answer("请先私聊机器人 /start",show_alert=True)
                return
            await query.answer("已发送私聊")
            return
        if action in ("budget_req","budget_tok"):
            if not engine.is_owner(user.id):
                await query.answer("只有主人可修改 AI 费用额度",show_alert=True)
                return
            maximum=1000000 if action=="budget_req" else 1000000000
            prompt=f"📊 群 {gs.chat_title or cid}：请输入 0～{maximum} 的每日{'请求数' if action=='budget_req' else 'Token'}上限，0 = 不限。"
            kb=InlineKeyboardMarkup([[InlineKeyboardButton("取消",callback_data=f"cfg:budget_cancel:{cid}")]])
            try:
                sent=await context.bot.send_message(user.id,prompt,reply_markup=kb)
            except TelegramError:
                await query.answer("请先私聊机器人 /start",show_alert=True)
                return
            engine.clear_owner_input_state(user.id)
            engine.clear_admin_input_state(panel_chat_id,user.id)
            engine.set_admin_input_state(user.id,user.id,cid,action,getattr(sent,"message_id",None))
            await query.answer("已发送到私聊，请输入")
            return
        engine.clear_admin_input_state(panel_chat_id,user.id)
        engine.clear_admin_input_state(user.id,user.id)
        await query.answer("已取消" if action=="budget_cancel" else "AI 用量与预算")
        text,markup=build_budget_view(engine,gs)
        try:
            await query.edit_message_text(text,reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in ("shop_panel", "raffle_panel"):
        feature = action.removesuffix("_panel")
        await context.application.bot_data["community_panel"].open(query, context.bot, cid, feature)
        return
    elif action in ("community_shop", "community_raffle"):
        feature = action.removeprefix("community_")
        store = engine.storage.addons
        enabled = not store.enabled(cid, feature)
        if feature == "raffle" and not enabled:
            store.finish_due(int(time.time()))
        store.set_enabled(cid, feature, enabled)
        if feature == "shop":
            toast = "已开启商城；点「商城管理」" if enabled else "已关闭商城"
        else:
            toast = "已开启免费抽奖；点「抽奖设置」" if enabled else "已关闭免费抽奖并取消未结束活动"
    elif action in ("sample_menu", "sample_toggle", "sample_history"):
        from .sample_enforcement import OPTION
        service = context.application.bot_data.get("sample_actions")
        if not service:
            await query.answer("样本模块未加载", show_alert=True)
            return
        from .guard import _extract_member_rights
        try:
            rights = _extract_member_rights(await context.bot.get_chat_member(cid, user.id))
        except TelegramError:
            await query.answer("权限查询失败", show_alert=True)
            return
        if not rights.satisfies(require_delete=True, require_restrict=True):
            await query.answer("仅本群有删除及限制权限的真实管理员可设置", show_alert=True)
            return
        if not await module_allowed(engine, context.bot, cid, user.id, "review", require_restrict=True, require_delete=True):
            await query.answer("审核权限已变化。", show_alert=True)
            return
        if action == "sample_history":
            text, markup = service.history_view(cid)
            try:
                await context.bot.send_message(user.id,text,reply_markup=markup,disable_web_page_preview=True)
            except TelegramError:
                await query.answer("请先私聊机器人发送 /start 再打开明细",show_alert=True)
                return
            await query.answer("详细执行记录已发送私聊")
            return
        store = engine.storage.moderation
        if action == "sample_toggle":
            service.set_enabled(cid, not store.enabled(cid, OPTION))
        enabled = store.enabled(cid, OPTION)
        rows = service.conn.execute("SELECT mid,score,result FROM sample_action_receipts WHERE chat_id=? ORDER BY created DESC LIMIT 5", (cid,)).fetchall()
        history = "\n".join(f"#{r['mid']} · {r['score']}分 · {r['result']}" for r in rows) or "暂无"
        text = (f"🔬 样本查杀联动 · {gs.chat_title or cid}\n状态：{'已开启' if enabled else '已关闭'}"
                "\n按本群阈值、灰区与阶梯处罚执行，试运行不处罚。"
                "\n私聊转发后独立入队、确认来源/回复原消息链接，或本群回复原广告发送 /checkspam。"
                "\n多条待确认任务互不覆盖，重启可继续确认有效任务。"
                "\n仅索引开启期间的近期消息指纹（不存群聊正文），无法确认来源则不处罚。"
                "\n最近执行记录：\n" + history)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("关闭联动" if enabled else "开启联动", callback_data=f"cfg:sample_toggle:{cid}")],
                                      [InlineKeyboardButton("详细执行记录 / 日期筛选（私聊）",callback_data=f"cfg:sample_history:{cid}")],
                                      [InlineKeyboardButton("⬅️ 日志与申诉", callback_data=f"cfg:cat_audit:{cid}"),
                                       InlineKeyboardButton("主面板", callback_data=f"cfg:open:{cid}")]])
        await query.answer(f"样本联动已{'开启' if enabled else '关闭'}" if action == "sample_toggle" else "样本查杀联动")
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action == "mode":
        if gs.enabled and not gs.dry_run:
            gs.dry_run = True
            toast = "已切换为【试运行】（仅记录拟执行操作）"
        elif gs.enabled and gs.dry_run:
            gs.enabled = False
            toast = "已【暂停】本群拦截"
        else:
            gs.enabled = True
            gs.dry_run = False
            toast = "已切换为【全自动封禁并踢出】"
        engine.storage.save_group(gs)
    elif action == "score":
        gs.spam_score = _CYCLE_SCORE.get(gs.spam_score, 80)
        engine.storage.save_group(gs)
        toast = f"拦截阈值已设为 {gs.spam_score} 分"
    elif action == "vision":
        gs.vision_enabled = not gs.vision_enabled
        engine.storage.save_group(gs)
        toast = f"本群已{'允许' if gs.vision_enabled else '禁止'}向 AI 发送图片"
        if gs.vision_enabled and not engine.llm.review_vision_supported:
            toast += "（当前无已验证识图模型，暂仅文字）"
    elif action == "gray":
        gs.gray_zone_mute = not gs.gray_zone_mute
        engine.storage.save_group(gs)
        toast = f"灰区禁言复核已{'开启' if gs.gray_zone_mute else '关闭'}"
    elif action == "cas":
        gs.cas_enabled = not gs.cas_enabled
        engine.storage.save_group(gs)
        toast = f"CAS 黑库：{engine.cas.status()}" if gs.cas_enabled else "本群 CAS 黑库已关闭"
    elif action == "captcha":
        gs.join_captcha = not gs.join_captcha
        engine.storage.save_group(gs)
        if not gs.join_captcha:
            engine.captcha.cancel_group(cid)
        toast = f"简易入群验证已{'开启（请确保未与其他验证Bot冲突）' if gs.join_captcha else '关闭：现有有限禁言自然到期，不再因验证超时踢出'}"
    elif action == "antiraid":
        if gs.antiraid_until > time.time():
            gs.antiraid_until = 0.0
            toast = "已关闭应急反炸群模式"
        else:
            gs.antiraid_until = time.time() + 3600
            toast = "🚨 已开启 1 小时应急反炸群模式！"
        engine.storage.save_group(gs)
    elif action == "flood":
        gs.anti_flood = not gs.anti_flood
        engine.storage.save_group(gs)
        toast = f"限流防刷屏已{'开启（首次快聊仅60s限流，绝不盲目永封）' if gs.anti_flood else '关闭'}"
    elif action == "swarm":
        gs.swarm_guard = not gs.swarm_guard
        engine.storage.save_group(gs)
        toast = f"团伙复读联动已{'开启（AI核验+逐人复核，绝不盲封）' if gs.swarm_guard else '关闭'}"
    elif action == "edited":
        gs.check_edited = not gs.check_edited
        engine.storage.save_group(gs)
        toast = f"编辑消息监控已{'开启' if gs.check_edited else '关闭'}"
    elif action == "viabot":
        gs.via_bot_mode = _CYCLE_VIA.get(gs.via_bot_mode, "ban")
        engine.storage.save_group(gs)
        toast = f"外部内联卡片策略：{_VIA_LABELS[gs.via_bot_mode]}"
    elif action == "startcmd":
        toast = "普通 /start 指令已免审"
    elif action == "malware":
        gs.block_malware_files = not gs.block_malware_files
        engine.storage.save_group(gs)
        toast = f"木马安装包拦截已{'开启' if gs.block_malware_files else '关闭'}"
    elif action == "service":
        gs.clean_service_msgs = not gs.clean_service_msgs
        engine.storage.save_group(gs)
        toast = f"自动清理进退群提示已{'开启' if gs.clean_service_msgs else '关闭'}"
    elif action == "announce":
        gs.announce_in_group = not gs.announce_in_group
        engine.storage.save_group(gs)
        toast = f"群内播报已{'开启' if gs.announce_in_group else '设为静默'}"
    elif action in ("announce_menu", "an_cancel"):
        engine.clear_admin_input_state(panel_chat_id, user.id)
        engine.clear_admin_input_state(user.id, user.id)
        await query.answer("已取消输入" if action == "an_cancel" else "已打开封禁播报设置")
        text, markup = build_announce_view(engine, gs)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in (
        "an_toggle",
        "an_deltoggle",
        "an_del0",
        "an_del60",
        "an_del300",
        "an_del1800",
        "an_del3600",
        "an_reset_tpl",
        "an_preview",
    ):
        engine.clear_admin_input_state(panel_chat_id, user.id)
        engine.clear_admin_input_state(user.id, user.id)
        notice = ""
        if action == "an_toggle":
            gs.announce_in_group = not gs.announce_in_group
            engine.storage.save_group(gs)
            toast = f"群内封禁播报已{'开启' if gs.announce_in_group else '关闭'}"
        elif action == "an_deltoggle":
            gs.announce_delete_seconds = 0 if gs.announce_delete_seconds > 0 else 1800
            engine.storage.save_group(gs)
            toast = (
                f"自动删除已开启（{format_delete_delay(gs.announce_delete_seconds)}后删）"
                if gs.announce_delete_seconds > 0
                else "已关闭自动删除（封禁提示将永久保留）"
            )
        elif action in ("an_del0", "an_del60", "an_del300", "an_del1800", "an_del3600"):
            secs = int(action.replace("an_del", ""))
            gs.announce_delete_seconds = secs
            engine.storage.save_group(gs)
            toast = f"自动删除已设为：{format_delete_delay(secs)}"
        elif action == "an_reset_tpl":
            gs.announce_template = ""
            engine.storage.save_group(gs)
            toast = "已恢复默认播报文案"
        elif action == "an_preview":
            sample = render_ban_announcement(
                gs,
                display_name="示例用户 (@demo)",
                actor_id=123456789,
                reason="发布垃圾广告引流",
                duration="永久封禁",
            )
            notice = f"👀 实际播报效果预览：\n{sample}"
            toast = "已生成预览"
        await query.answer(toast)
        text, markup = build_announce_view(engine, gs, notice=notice)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in ("an_ask_tpl", "an_ask_delay"):
        field = "announce_template" if action == "an_ask_tpl" else "announce_delete_seconds"
        if field == "announce_template":
            prompt_text = (
                f"✏️ 请直接在本聊天发送新的群内封禁提示文案（5 分钟内有效，最多 {ANNOUNCE_MAX_TEMPLATE_LEN} 字）：\n\n"
                "可用变量：\n"
                "• {user} — 被封禁用户名称\n"
                "• {user_id} — 用户数字 ID\n"
                "• {reason} — 封禁理由\n"
                "• {duration} — 封禁时长（如「永久封禁」）\n"
                "• {auto_delete} — 自动删除倒计时说明\n\n"
                "示例：\n"
                "🛡 AI-智能广告杀手已经封禁 {user}，理由：{reason}，封禁时长：{duration}\n"
                "（发送「默认」可恢复默认文案）"
            )
        else:
            prompt_text = (
                "⏱ 请直接在本聊天发送封禁提示的自动删除时间（5 分钟内有效）：\n\n"
                "• 纯数字按分钟计，例如：30（30分钟后自动删除）\n"
                "• 支持带单位：45s / 15m / 2h / 30秒 / 10分钟 / 1小时\n"
                "• 支持范围：10 秒 ~ 24 小时\n"
                "• 发送 0 或「不删」表示永久保留（不自动删除）"
            )
        cancel_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ 取消输入", callback_data=f"cfg:an_cancel:{cid}")]]
        )

        # Anti-collision guard: when a group has 2+ anonymous admins, Telegram hides which anonymous admin spoke.
        # Route the text input to the clicking admin's personal DM instead of accepting ambiguous group input!
        if (
            panel_chat
            and panel_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
            and await engine.is_ambiguous_anon_admin(context.bot, cid, user.id)
        ):
            dm_prompt = f"📌 群组：{gs.chat_title or cid}\n\n{prompt_text}"
            try:
                sent_dm = await context.bot.send_message(user.id, dm_prompt, reply_markup=cancel_kb)
                dm_mid = getattr(sent_dm, "message_id", None)
                engine.clear_owner_input_state(user.id)
                engine.clear_admin_input_state(panel_chat_id, user.id)
                engine.set_admin_input_state(
                    user.id, user.id, cid, field, dm_mid if isinstance(dm_mid, int) else None
                )
                notice = (
                    "🔒 检测到本群有多位匿名管理员，为防止群内发言串改配置，已将输入框发送到你的私聊，"
                    "请在与机器人的私聊中直接回复。"
                )
                await query.answer("已转至私聊输入（防多匿名管串改）", show_alert=True)
            except TelegramError:
                engine.clear_admin_input_state(panel_chat_id, user.id)
                bot_uname = getattr(getattr(context, "bot", None), "username", "") or ""
                dm_tip = f"https://t.me/{bot_uname}" if bot_uname else "机器人私聊"
                notice = (
                    f"🔒 本群有多位匿名管理员，为防止群内发言串改配置，请先前往 {dm_tip} 发送 /start 开启私聊，"
                    "再回到此处点击修改（或直接在私聊面板修改）。"
                )
                await query.answer("请先私聊机器人 /start 后再修改", show_alert=True)
            text, markup = build_announce_view(engine, gs, notice=notice)
            try:
                await query.edit_message_text(text, reply_markup=markup)
            except TelegramError:
                pass
            return

        if panel_chat and panel_chat.type == ChatType.PRIVATE:
            engine.clear_owner_input_state(user.id)
        engine.set_admin_input_state(panel_chat_id, user.id, cid, field, panel_msg_id)
        await query.answer("请直接发送内容")
        try:
            await query.edit_message_text(prompt_text, reply_markup=cancel_kb)
        except TelegramError:
            pass
        return
    elif action == "localrules":
        gs.local_rules_enabled = not gs.local_rules_enabled
        engine.storage.save_group(gs)
        toast = (
            "已开启本地关键词规则（无 AI 或 AI 故障时启用）"
            if gs.local_rules_enabled
            else "已关闭本地关键词规则（语义交由 AI 判断，防多义词误杀）"
        )
    elif action == "exempts":
        await query.answer("已打开豁免与绕过规则面板")
        text, markup = build_exempts_view(engine, gs)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action in (
        "ex_admins",
        "ex_anon",
        "ex_linked",
        "ex_trusted",
        "ex_owners",
        "ex_extch",
        "ex_first_msg",
        "ex_layer_limit",
        "ex_short",
        "ex_reply",
        "ex_fallback",
    ):
        if action == "ex_admins":
            gs.exempt_admins = not gs.exempt_admins
            toast = f"群主/管理员豁免已{'开启' if gs.exempt_admins else '关闭（可用于本人发消息实测拦截）'}"
        elif action == "ex_anon":
            gs.exempt_anon_admin = not gs.exempt_anon_admin
            toast = f"匿名管理员豁免已{'开启' if gs.exempt_anon_admin else '关闭'}"
        elif action == "ex_linked":
            gs.exempt_linked_channel = not gs.exempt_linked_channel
            toast = f"本群关联频道豁免已{'开启' if gs.exempt_linked_channel else '关闭'}"
        elif action == "ex_trusted":
            gs.exempt_trusted = not gs.exempt_trusted
            toast = f"白名单(/trust)豁免已{'开启' if gs.exempt_trusted else '关闭'}"
        elif action == "ex_owners":
            gs.exempt_owners = not gs.exempt_owners
            toast = f"全局超管跨群免检已{'开启' if gs.exempt_owners else '关闭（按本群管理身份判定）'}"
        elif action == "ex_extch":
            gs.external_channel_mode = _CYCLE_EXT_CH.get(gs.external_channel_mode, "ai")
            toast = f"外部频道马甲策略：{_EXT_CH_LABELS[gs.external_channel_mode]}"
        elif action == "ex_first_msg":
            if gs.layered_review_limit:
                gs.layered_review_limit = 0
                gs.first_message_only = False
            elif gs.first_message_only:
                gs.first_message_only = False
                gs.layered_review_limit = LAYERED_REVIEW_LIMITS[0]
            else:
                gs.first_message_only = True
            toast = f"语义审核已切换为：{_review_scope_label(gs)}"
        elif action == "ex_layer_limit":
            if not gs.layered_review_limit:
                await query.answer("请先切换为分层审核", show_alert=True)
                return
            options = LAYERED_REVIEW_LIMITS
            current = gs.layered_review_limit
            next_index = (options.index(current) + 1) % len(options) if current in options else 0
            gs.layered_review_limit = options[next_index]
            toast = f"分层审核初审条数已设为 {gs.layered_review_limit}"
        elif action == "ex_short":
            gs.exempt_veteran_short = not gs.exempt_veteran_short
            toast = f"持续审核时老群友短消息免AI已{'开启' if gs.exempt_veteran_short else '关闭'}"
        elif action == "ex_reply":
            gs.exempt_reply_cache = not gs.exempt_reply_cache
            toast = f"回复消息免缓存秒封已{'开启' if gs.exempt_reply_cache else '关闭'}"
        elif action == "ex_fallback":
            gs.admin_cache_fallback = not gs.admin_cache_fallback
            toast = f"查管理超时防误删兜底已{'开启' if gs.admin_cache_fallback else '关闭'}"
        engine.storage.save_group(gs)
        await query.answer(toast)
        text, markup = build_exempts_view(engine, gs)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action == "appeal_toggle":
        # Older deployed buttons remain valid but cannot bypass current group-admin authorization.
        from .appeal_panel import permitted
        if not await permitted(engine, context.bot, cid, user.id):
            await query.answer("仅本群有封禁权限的现任管理员可设置。", show_alert=True)
            return
        store = engine.storage.moderation
        enabled = not store.enabled(cid, "appeal")
        store.set_enabled(cid, "appeal", enabled)
        toast = "已开启：被封禁成员可申请管理员复核" if enabled else "已关闭解封申诉"
    elif action in ("log_menu", "log_toggle", "log_default", "bindlog", "log_assign"):
        store = engine.storage.moderation
        notice = ""
        if action == "log_toggle":
            store.set_enabled(cid, "dm_log", not store.enabled(cid, "dm_log"))
        elif action == "log_default":
            gs.log_chat_id = None
            engine.storage.save_group(gs)
            store.set_enabled(cid, "strict_log", False)
            notice = "已恢复默认接收方。"
        elif action == "bindlog":
            notice = await _bind_audit_recipient(engine, context.bot, gs, str(user.id), actor_uid=user.id)
        elif action == "log_assign":
            # Use the clicking admin's private chat, so usernames/IDs aren't collected from unrelated group messages.
            try:
                sent_dm = await context.bot.send_message(
                    user.id, f"📬 为「{gs.chat_title or cid}」指定日志接收人："
                    "请发送本群有封禁权限的管理员 @用户名或数字 ID。",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("取消输入", callback_data=f"cfg:log_menu:{cid}")
                    ]]),
                )
            except TelegramError:
                await query.answer("请先私聊机器人发送 /start，再回来指定管理员。", show_alert=True)
                return
            engine.clear_owner_input_state(user.id)
            engine.set_admin_input_state(user.id, user.id, cid, "audit_recipient", sent_dm.message_id)
            await query.answer("已在私聊里打开输入框。", show_alert=True)
            return
        if action == "log_menu":
            engine.clear_admin_input_state(panel_chat_id, user.id)
        await query.answer("已更新日志设置" if action != "log_menu" else "已打开日志设置")
        latest = engine.get_group_settings(cid)
        text, markup = build_log_view(engine, latest, notice)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        return
    elif action == "reprobe":
        await query.answer("正在重新探测主模型多模态能力，请稍候...")
        report = await engine.llm.probe_capabilities(chat_id=cid)
        text, markup = build_panel_view(engine, gs, private=private_panel, page=_config_action_page(action))
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except TelegramError:
            pass
        notice = (
            f"✅ 主模型探测完成：{report.vision_detail}"
            if report.vision_supported
            else f"⚠️ 主模型探测完成：{report.vision_detail}"
        )
        try:
            await context.bot.send_message(user.id, notice)
        except TelegramError:
            pass
        return

    await query.answer(toast)
    text, markup = build_panel_view(engine, gs, private=private_panel, page=_config_action_page(action))
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except TelegramError:
        pass
