"""Entrypoint and startup preflight (multimodal probe, captcha recovery, owner claim code)."""

from __future__ import annotations

import asyncio
import logging
import time

from telegram import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ExtBot,
    MessageHandler,
    TypeHandler,
    filters,
)

from . import __app_name__, __app_name_cn__, __version__
from .addons import CommunityService, cmd_raffle, cmd_shop, cmd_shopadmin, handle_community_callback
from .appeals import APPEAL_PATTERN, handle_appeal_callback, reminder_worker, show_appeals
from .community_panel import PANEL_PATTERN, CommunityPanel, handle_community_panel
from .config import AppConfig
from .guard import GuardEngine
from .llm import UniversalAIClient, sanitize_url_for_display
from .panel import (
    cmd_antiraid,
    cmd_claim,
    cmd_config,
    cmd_report_spam,
    cmd_sban,
    cmd_settopic,
    cmd_start_group,
    cmd_start_private,
    cmd_trust,
    cmd_untrust,
    handle_callback,
    handle_group_admin_input,
    handle_private_owner_input,
)
from .storage import Storage
from .review_diagnosis import cmd_whyspam
from .media_evidence import cmd_confirm_ad_image
from .sample_enforcement import SampleActions, PATTERN as SAMPLE_PATTERN, cmd_checkspam, handle_sample_callback


class PollingBot(ExtBot):
    """Emit a readiness signal only when Telegram actually returns a polling response."""
    __slots__ = ("_confirmed",)

    def __init__(self, token: str):
        super().__init__(token=token)
        self._confirmed = False

    async def get_updates(self, *args, **kwargs):
        updates = await super().get_updates(*args, **kwargs)
        if not self._confirmed:
            self._confirmed = True
            logging.getLogger("adkiller.polling").info("Telegram polling confirmed")
        return updates


async def _skip_stale_actions(update: Update, context) -> None:
    """Keep queued group speech, but don't execute old commands or start obsolete join challenges."""
    cutoff = context.application.bot_data["startup_time"] - 300
    event = update.chat_member or update.my_chat_member
    if event and event.date.timestamp() < cutoff:
        raise ApplicationHandlerStop
    msg = update.message
    if msg and msg.date.timestamp() < cutoff and (
        msg.chat.type == "private" or filters.COMMAND.check_update(update)
        or filters.StatusUpdate.ALL.check_update(update)
    ):
        raise ApplicationHandlerStop
    # Callback queries have no click timestamp; the message date is the age of the
    # card, not the click. Deduplicate actionable updates across restarts while
    # allowing a legitimate new click on an older raffle or appeal card.
    if event or update.callback_query or (msg and (
        msg.chat.type == "private" or filters.COMMAND.check_update(update)
        or filters.StatusUpdate.ALL.check_update(update)
    )):
        engine = context.application.bot_data.get("engine")
        if engine is not None and not engine.storage.claim_action_update(update.update_id):
            raise ApplicationHandlerStop


async def _post_init(app: Application) -> None:
    engine: GuardEngine = app.bot_data["engine"]
    logger = logging.getLogger("adkiller")

    interrupted = engine.storage.mark_interrupted_reviews()
    # Restore any pending join captchas & scheduled message auto-deletes from before a restart
    await engine.captcha.restore_pending(app.bot)
    await engine.restore_pending_deletes(app.bot)

    # Register scoped Telegram "/" command menus (private, group members, group admins)
    try:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "打开AI-智能广告杀手主控台（AI配置/运行战报/换头像）"),
                BotCommand("appeal", "查看或申请解除群组封禁"),
                BotCommand("mystatus", "查看自己的处罚与申诉状态"),
                BotCommand("games", "从原群打开免费棋牌大厅"),
                BotCommand("worlds", "从原群打开大型联机世界"),
            ],
            scope=BotCommandScopeAllPrivateChats(),
        )
        await app.bot.set_my_commands(
            [
                BotCommand("report", "回复可疑消息私下举报，不会自动封人"),
                BotCommand("community", "打开群规、资料、活动与贡献面板"),
                BotCommand("games", "打开本群免费棋牌大厅"),
                BotCommand("worlds", "打开本群大型联机世界"),
                BotCommand("shop", "浏览本群商城（群管开启后可用）"),
                BotCommand("raffle", "查看免费抽奖（群管开启后可用）"),
            ],
            scope=BotCommandScopeAllGroupChats(),
        )
        await app.bot.set_my_commands(
            [
                BotCommand("config", "打开AI-智能广告杀手可视化管理面板"),
                BotCommand("settopic", "设置本群主题降低AI误杀"),
                BotCommand("antiraid", "开启或关闭1小时应急反炸群"),
                BotCommand("trust", "回复消息将老群友加入白名单"),
                BotCommand("untrust", "将成员移出本群白名单"),
                BotCommand("sban", "回复广告一键秒封并入黑库"),
                BotCommand("whyspam", "回复消息查看漏杀原因（仅私聊结果）"),
                BotCommand("checkspam", "回复原消息进行AI复查并按群策略查杀"),
                BotCommand("adimage", "确认本群广告原图供相似图人工复核"),
                BotCommand("spam", "管理员回复广告直接执行原有秒封"),
                BotCommand("report", "回复可疑消息提交举报，不自动封人"),
                BotCommand("community", "打开群规、资料、活动与贡献面板"),
                BotCommand("start", "查看AI-智能广告杀手群内快捷指引"),
                BotCommand("shop", "浏览本群商城"),
                BotCommand("shopadmin", "管理商品上架及下架"),
                BotCommand("games", "打开本群免费棋牌大厅"),
                BotCommand("worlds", "打开本群大型联机世界"),
                BotCommand("raffle", "管理免费抽奖"),
            ],
            scope=BotCommandScopeAllChatAdministrators(),
        )
        logger.info("✅ 已自动注册 Telegram 聊天指令提示菜单（私聊 / 群成员 / 群管理员分层展示）")
    except TelegramError as exc:
        logger.warning("⚠️ 自动注册指令菜单失败（不影响拦截功能）: %s", exc)

    if not engine.llm.is_configured:
        logger.info(
            "🛡 未配置 AI_API_KEY，AI-智能广告杀手已以【基础硬防模式】启动"
            "（限流防刷屏/木马拦截/入群验证/反炸群均正常运行；本地关键词规则默认关闭，可在群内 /config 按需开启或配置 AI 接口）"
        )
        report = await engine.llm.probe_capabilities()
    else:
        logger.info(
            "正在执行启动自检（模型: %s | 接口: %s）...",
            engine.llm.model,
            sanitize_url_for_display(engine.llm.base_url),
        )
        report = await engine.llm.probe_capabilities()
        from .ops_alerts import report as report_incident, recover as recover_incident
        if report.text_ok:
            recover_incident(engine, 0, "ai_probe")
            logger.info("✅ 文本模型自检通过：%s", report.text_detail)
        else:
            await report_incident(engine, app.bot, 0, "ai_probe")
            logger.warning(
                "⚠️ %s（AI 不可用期间默认仅保留基础硬防，不会用关键词规则盲封；如需兜底可在 /config 开启本地关键词规则）",
                report.text_detail,
            )

        if report.vision_supported:
            logger.info("🖼 ✅ %s", report.vision_detail)
        else:
            logger.warning("🖼 ⚠️ %s", report.vision_detail)

    bot_username = getattr(app.bot, "username", "") or ""
    if bot_username:
        logger.info("🔗 机器人直达链接：https://t.me/%s", bot_username)

    owners = engine.get_owner_ids()
    if owners:
        bot_link_line = f"• 直达链接：https://t.me/{bot_username}\n" if bot_username else ""
        if not engine.llm.is_configured:
            warn_line = f"\n• {engine.active_ai_warning}" if engine.active_ai_warning else ""
            startup_text = (
                f"🛡 {__app_name_cn__} v{__version__} 已启动\n"
                f"{bot_link_line}"
                f"• 运行引擎：🛡 基础硬防模式（未配置有效 AI 接口）\n"
                f"• 已启用能力：分层限流防刷屏、木马安装包拦截、外联卡片拦截、入群验证、一键反炸群、群友举报\n"
                f"• 本地关键词规则：默认关闭（避免多义词误杀；如需无 AI 关键词拦截可在群内 /config 点开）"
                f"{warn_line}\n"
                f"• 提示：随时发送 /start 可点按钮配置 AI 接口或一键更换AI-智能广告杀手头像/名称/简介"
            )
        else:
            vision_msg = engine.llm.vision_status()
            startup_text = (
                f"🛡 {__app_name_cn__} v{__version__} 已启动\n"
                f"{bot_link_line}"
                f"• 模型：{engine.llm.model}\n"
                f"• 主模型文本连通：{'✅ 正常' if report.text_ok else '⚠️ 自检失败 — ' + report.text_detail}\n"
                f"• 识图能力：{vision_msg}"
            )
        metrics = engine.storage.get_today_metrics()
        startup_text += (
            f"\n• CAS 黑库：{engine.cas.status()}"
            f"\n• 今日 CAS 请求：成功 {metrics['cas_successes']} / 失败 {metrics['cas_errors']}"
        )
        if interrupted:
            startup_text += f"\n⚠️ 上次中断了 {interrupted} 条首句审核，请查看数据库中的 interrupted 记录。"
        for oid in owners:
            try:
                await app.bot.send_message(oid, startup_text)
            except Exception:
                pass
    elif engine.claim_code:
        logger.warning(
            "🔑 尚未配置 OWNER_IDS！请由部署者在 15 分钟内私聊机器人发送以下一次性命令认领（单账号输错 5 次自动锁定该账号）：\n"
            "    /claim %s\n"
            "（更推荐直接在 .env 中填写 OWNER_IDS=<你的纯数字ID>）",
            engine.claim_code,
        )

    await engine.games.start(app.bot)
    app.bot_data["community"].start(app.bot)
    engine.community_extensions.start(app.bot)
    engine.ops_v22.start_runtime(app)
    app.bot_data["appeal_reminder_worker"] = asyncio.create_task(reminder_worker(engine, app))


async def _post_shutdown(app: Application) -> None:
    engine: GuardEngine = app.bot_data["engine"]
    worker = app.bot_data.pop("appeal_reminder_worker", None)
    if worker is not None:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    await engine.games.stop()
    await engine.ops_v22.stop_runtime()
    await engine.community_extensions.stop()
    await app.bot_data["community"].stop()
    await engine.captcha.stop()
    engine.cancel_pending_delete_tasks()
    await engine.cas.close()
    await engine.llm.close()
    engine.storage.close()


def build_application(engine: GuardEngine, token: str) -> Application:
    """Build the production handler graph without contacting Telegram."""
    from .community_extensions import (
        COMMUNITY_EXTENSION_PATTERN,
        CommunityExtensions,
        cmd_community,
        community_extension_callback,
    )
    from .job_panel import JOB_CALLBACK_PATTERN, handle_job_callback
    from .moderation_v22 import handle_panel as handle_moderation_panel
    from .moderation_workbench import (
        WORKBENCH_PATTERN,
        Workbench,
        cmd_member_report,
        cmd_my_status,
        handle_workbench_callback,
        observe_workbench_message,
    )
    from .ops_v22 import OPS_V22_PATTERN, OpsV22, ops_v22_callback
    from .shop_panel import SHOP_CALLBACK_PATTERN, handle_shop_callback
    from .module_roles import PATTERN as MODULE_ROLE_PATTERN, handle_role_callback
    from .games_web import GameService
    from .games_panel import PATTERN as GAMES_PATTERN, handle_games_panel, cmd_games
    from .worlds_panel import PATTERN as WORLDS_PATTERN, callback as handle_worlds_panel, cmd_worlds

    app = (
        Application.builder()
        .bot(PollingBot(token))
        .concurrent_updates(engine.order)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    engine.ops_v22 = OpsV22(engine)
    engine.games = GameService(engine, token)
    engine.community_extensions = CommunityExtensions(engine)
    app.bot_data["engine"] = engine
    app.bot_data["startup_time"] = time.time()
    from .group_migration import PATTERN as MIGRATION_PATTERN, observe_migration, handle_migration_callback
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.MIGRATE, observe_migration), group=-3)
    app.add_handler(TypeHandler(Update, _skip_stale_actions), group=-2)
    app.bot_data["workbench"] = Workbench(engine)
    app.bot_data["sample_actions"] = SampleActions(engine)
    app.bot_data["community"] = CommunityService(engine)
    app.bot_data["community_panel"] = CommunityPanel(engine, app.bot_data["community"])

    # Group 0: Commands & Callbacks & Membership/Service events
    app.add_handler(CommandHandler("start", cmd_start_private, filters=filters.ChatType.PRIVATE), group=0)
    app.add_handler(CommandHandler("appeal", show_appeals, filters=filters.ChatType.PRIVATE), group=0)
    app.add_handler(CommandHandler("mystatus", cmd_my_status, filters=filters.ChatType.PRIVATE), group=0)
    app.add_handler(CommandHandler("start", cmd_start_group, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("claim", cmd_claim, filters=filters.ChatType.PRIVATE), group=0)
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND,
            handle_private_owner_input,
        ),
        group=0,
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & (filters.TEXT | (filters.PHOTO & filters.REPLY)) & ~filters.COMMAND,
            handle_group_admin_input,
        ),
        group=0,
    )
    app.add_handler(CommandHandler("config", cmd_config), group=0)
    app.add_handler(CommandHandler("games", cmd_games), group=0)
    app.add_handler(CommandHandler("worlds", cmd_worlds), group=0)
    app.add_handler(CommandHandler("settopic", cmd_settopic), group=0)
    app.add_handler(CommandHandler("antiraid", cmd_antiraid), group=0)
    app.add_handler(CommandHandler("trust", cmd_trust), group=0)
    app.add_handler(CommandHandler("untrust", cmd_untrust), group=0)
    app.add_handler(CommandHandler("sban", cmd_sban), group=0)
    app.add_handler(CommandHandler("adimage", cmd_confirm_ad_image, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("checkspam", cmd_checkspam, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("whyspam", cmd_whyspam, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("spam", cmd_report_spam), group=0)
    app.add_handler(CommandHandler("report", cmd_member_report, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("community", cmd_community, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("shop", cmd_shop, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("shopadmin", cmd_shopadmin, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(CommandHandler("raffle", cmd_raffle, filters=filters.ChatType.GROUPS), group=0)
    app.add_handler(
        CallbackQueryHandler(handle_community_callback, pattern=r"^(?:raffle:join|shop:page):[0-9]{1,19}$"),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(handle_community_panel, pattern=PANEL_PATTERN), group=0)
    app.add_handler(CallbackQueryHandler(handle_appeal_callback, pattern=APPEAL_PATTERN), group=0)
    for callback, pattern in (
        (community_extension_callback, COMMUNITY_EXTENSION_PATTERN),
        (handle_moderation_panel, r"^mv22:"),
        (handle_workbench_callback, WORKBENCH_PATTERN),
        (ops_v22_callback, OPS_V22_PATTERN),
        (handle_job_callback, JOB_CALLBACK_PATTERN),
        (handle_shop_callback, SHOP_CALLBACK_PATTERN),
        (handle_sample_callback, SAMPLE_PATTERN),
        (handle_migration_callback, MIGRATION_PATTERN),
        (handle_role_callback, MODULE_ROLE_PATTERN),
        (handle_games_panel, GAMES_PATTERN),
        (handle_worlds_panel, WORLDS_PATTERN),
    ):
        app.add_handler(CallbackQueryHandler(callback, pattern=pattern), group=0)
    app.add_handler(CallbackQueryHandler(handle_callback), group=0)
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, observe_workbench_message),
        group=-1,
    )
    app.add_handler(ChatMemberHandler(engine.handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER), group=0)
    app.add_handler(ChatMemberHandler(engine.handle_chat_member, ChatMemberHandler.CHAT_MEMBER), group=0)
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & (filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER),
            engine.handle_service_message,
        ),
        group=0,
    )

    # Group 1 (independent!): Group message & edited-message moderation.
    # Runs even if a non-admin sent a rejected admin command like "/config 广告"!
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL,
            engine.handle_message,
        ),
        group=1,
    )

    return app


def main() -> None:
    cfg = AppConfig()
    cfg.validate()

    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=cfg.log_level,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("adkiller.polling").setLevel(logging.INFO)
    logger = logging.getLogger("adkiller")

    storage = Storage(cfg.db_path)
    llm = UniversalAIClient(
        api_key=cfg.ai_api_key,
        base_url=cfg.ai_base_url,
        model=cfg.ai_model,
        timeout=cfg.ai_timeout_seconds,
        concurrency=cfg.ai_concurrency,
    )
    engine = GuardEngine(cfg, storage, llm)

    app = build_application(engine, cfg.telegram_bot_token)

    logger.info("🛡 %s v%s 启动轮询...", __app_name_cn__, __version__)
    app.run_polling(
        allowed_updates=[
            Update.MESSAGE,
            Update.EDITED_MESSAGE,
            Update.CALLBACK_QUERY,
            Update.CHAT_MEMBER,
            Update.MY_CHAT_MEMBER,
        ],
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
