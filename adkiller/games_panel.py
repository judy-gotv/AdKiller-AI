"""Telegram group controls and private, authenticated Mini App entry points."""
from __future__ import annotations

import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ChatType
from telegram.error import TelegramError

from .games_store import KINDS, TURN_SECONDS
from .group_migration import group_held
from .game_invites import ENTRY_TTLS, entry_ttl_label
from .module_roles import module_allowed

PATTERN=r"^games:(?:home|toggle|mode|seconds|gd|gdrule|rooms|cancel|confirm|invites|direct|entryttl):-[1-9][0-9]{0,18}(?::[a-z0-9_]{1,24})?$"
START=re.compile(r"games_([1-9][0-9]{0,18})(?:_([0-9a-f]{24}))?$")


def btn(label,op,cid,suffix=None):
    return InlineKeyboardButton(label,callback_data=f"games:{op}:{cid}"+(":"+suffix if suffix is not None else ""))


def panel_view(engine,cid,notice=""):
    service=engine.games
    on,modes,seconds=service.store.settings(cid)
    room_cards,_,direct=service.invites.settings(cid)
    n=service.store.conn.execute("SELECT COUNT(*) FROM game_rooms WHERE chat_id=? AND phase IN ('waiting','playing')",(cid,)).fetchone()[0]
    lines=[
        "🀄 免费棋牌娱乐大厅",
        "真实多人可视化牌桌，免费游戏；没有下注、充值或现金兑换。",
        f"• 本群：{'已开启' if on else '关闭'}",
        f"• 全局试点：{'准入' if service.pilot(cid) else '未准入或暂停'}",
        f"• Mini App 服务：{'本地服务已启动（仍需有效 HTTPS 反代）' if service.ready else (service.error or '未配置 HTTPS 服务')}",
        f"• 出牌倒计时：{seconds}秒，超时自动托管",
        f"• 活跃房间：{n} / 12",
        "棋牌默认全部开放，群成员发送 /games 即可；管理员可单独关闭。启用房间邀请卡后，新建房才自动发到原群，状态同步更新。",
        "关闭大厅/游戏只暂停该功能，未完成房间会在时限后结束；不影响广告查杀。"
    ]
    if notice:lines.append(notice)
    rows=[[btn("关闭大厅" if on else "开启大厅","toggle",cid)]]
    rows.extend([[btn("群内房间邀请卡："+("开启" if room_cards else "关闭"),"invites",cid)],
                 [btn("直开 Mini App："+("开启" if direct else "关闭"),"direct",cid)]])
    ttl=service.invites.entry_ttl(cid)
    lines.append("临时游戏入口： "+entry_ttl_label(ttl)+"（棋牌与世界共用；仅后续群内入口回复）")
    rows.append([btn("🗑 入口自动清理："+entry_ttl_label(ttl),"entryttl",cid)])
    lines.append(service.invites.recent(cid,"room"))
    lines.append("直开状态："+("已验证 BotFather 主应用" if service.invites.direct(cid) else "备用私聊入口（直开需配置 BotFather）"))
    rows.extend([[btn(("✅ " if k in modes else "⏸ ")+v[0],"mode",cid,k)] for k,v in KINDS.items()])
    rows.extend([[btn(("✅ " if v==seconds else "")+f"{v}秒","seconds",cid,str(v)) for v in TURN_SECONDS],
                 [btn("广东麻将胡牌及荣誉分规则","gd",cid)],
                 [btn("房间管理","rooms",cid)],
                 [InlineKeyboardButton("⬅️ 娱乐与群运营",callback_data=f"cfg:cat_community:{cid}"),
                  InlineKeyboardButton("主面板",callback_data=f"cfg:open:{cid}")]])
    return "\n".join(lines),InlineKeyboardMarkup(rows)


def rooms_view(service,cid,notice=""):
    lines=["🀄 本群活跃牌桌（仅管理员）"]
    rows=[]
    for r in service.store.conn.execute("""SELECT * FROM game_rooms WHERE chat_id=?
            AND phase IN ('waiting','playing') ORDER BY created LIMIT 12""",(cid,)):
        count=len(service.store.seats(r["id"]))
        suffix=r["id"][-6:]
        lines.append(f"{suffix} · {KINDS[r['kind']][0]} · {count}/{KINDS[r['kind']][1]} · "+("等待" if r["phase"]=="waiting" else "对局中"))
        rows.append([btn(f"结束房间 {suffix}","cancel",cid,r["id"])])
    if not rows:lines.append("暂无活跃房间。")
    if notice: lines.append(notice)
    rows.append([btn("返回","home",cid)])
    return "\n".join(lines),InlineKeyboardMarkup(rows)


GD_LABELS={"seven_pairs":"七对胡牌","orphans":"十三幺胡牌","discard_hu":"放铳胡（含抢补杠）",
           "self_draw_points":"自摸每人分","discard_points":"放铳分"}

def gd_view(service,cid,notice=""):
    rules=service.store.gd_rules(cid)
    text="🀄 广东麻将规则 · 下次开局生效\n每项为独立免费荣誉分，仅记录战绩。关闭放铳胡时只允许自摸。"
    rows=[]
    for key,label in GD_LABELS.items():
        val=rules[key]
        display=("开" if val else "关") if type(val) is bool else str(val)
        rows.append([btn(f"{label}：{display}","gdrule",cid,key)])
    if notice:text+="\n"+notice
    rows.append([btn("返回","home",cid)])
    return text,InlineKeyboardMarkup(rows)


async def handle_games_panel(update,context):
    engine=context.application.bot_data["engine"]
    q=update.callback_query
    if not q or not q.data or not re.fullmatch(PATTERN,q.data):
        return
    data=q.data.split(":")
    op,cid=data[1],int(data[2])
    suffix=data[3] if len(data)>3 else ""
    chat=getattr(q.message,"chat",None)
    uid=q.from_user.id
    valid_chat=bool(chat and ((chat.id==cid and chat.type in (ChatType.GROUP,ChatType.SUPERGROUP))
                              or (chat.type==ChatType.PRIVATE and chat.id==uid)))
    if not valid_chat or getattr(q.from_user,"is_bot",False) or not engine.games.allowed_group(cid):
        await q.answer("请在原群或本人私聊管理棋牌大厅",show_alert=True)
        return
    from .module_roles import live_member
    member=await live_member(context.bot,cid,uid)
    if (not member or member.status not in {"creator","administrator"}
            or not (member.status=="creator" or getattr(member,"can_restrict_members",False))
            or not await module_allowed(engine,context.bot,cid,uid,"community",member=member,require_restrict=True)
            or not engine.games.allowed_group(cid)):
        await q.answer("需要本群管理员及群运营权限",show_alert=True)
        return
    store=engine.games.store
    notice=""
    if op=="entryttl":
        if not suffix:
            current=engine.games.invites.entry_ttl(cid)
            text="🗑 临时游戏入口自动删除（本群共用）\n当前："+entry_ttl_label(current)+"\n仅影响之后 /games、/worlds 产生的普通入口回复，不清理历史消息、私聊、房间邀请卡或活动邀请卡。"
            rows=[[btn(("✅ " if current==v else "")+entry_ttl_label(v),"entryttl",cid,str(v)) for v in ENTRY_TTLS[i:i+3]] for i in range(0,len(ENTRY_TTLS),3)]
            rows.append([btn("返回","home",cid)])
            await q.answer();await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup(rows));return
        if not suffix.isdigit() or int(suffix) not in ENTRY_TTLS:
            await q.answer("无效清理时间",show_alert=True);return
        engine.games.invites.set_entry_ttl(cid,int(suffix));notice="✅ 入口自动清理已保存："+entry_ttl_label(int(suffix))
    elif op=="invites":
        old=engine.games.invites.settings(cid)[0]
        engine.games.invites.set(cid,"rooms",not old)
        notice="✅ 群内房间邀请卡已"+("关闭" if old else "开启")
    elif op=="direct":
        old=engine.games.invites.settings(cid)[2]
        if not old and not await engine.games.invites.detect_main_app():
            await q.answer("请先在 BotFather 配置 Main Mini App 为游戏 HTTPS 地址，再开启。",show_alert=True);return
        if not engine.games.allowed_group(cid):
            await q.answer("本群已暂停或迁移，请重新打开面板",show_alert=True);return
        engine.games.invites.set(cid,"direct",not old)
        notice="✅ 群内直开已"+("关闭（使用私聊）" if old else "开启（棋牌及世界共用）")
    elif op=="toggle":
        on,modes,seconds=store.settings(cid)
        store.configure(cid,enabled=not on)
        notice="✅ 已"+("关闭" if on else "开启")+"本群棋牌大厅。"
    elif op=="mode":
        if suffix not in KINDS:
            await q.answer("未知游戏",show_alert=True);return
        _,modes,_=store.configure(cid,kind=suffix)
        notice=f"✅ {KINDS[suffix][0]} 已"+("开启" if suffix in modes else "暂停")
    elif op=="seconds":
        if not suffix.isdigit() or int(suffix) not in TURN_SECONDS:
            await q.answer("无效时限",show_alert=True);return
        store.configure(cid,seconds=int(suffix))
        notice=f"✅ 后续回合倒计时设为{suffix}秒"
    if op=="gdrule":
        if suffix not in GD_LABELS:
            await q.answer("无效广东麻将规则",show_alert=True);return
        rules=store.gd_rules(cid); val=rules[suffix]
        rules[suffix]=not val if type(val) is bool else val%4+1
        store.set_gd_rules(cid,rules)
        notice=f"✅ {GD_LABELS[suffix]} 已保存，下次开局生效"
    if op in {"cancel","confirm"}:
        room=store.room(cid,suffix)
        if not room or room["phase"] not in {"waiting","playing"}:
            await q.answer("此房间已结束",show_alert=True);return
        if op=="cancel":
            await q.answer()
            await q.edit_message_text(
                f"确定结束 {KINDS[room['kind']][0]} 房间 {suffix[-6:]}？本局不会计入战绩。",
                reply_markup=InlineKeyboardMarkup([[btn("确定结束","confirm",cid,suffix)],
                                                   [btn("返回房间列表","rooms",cid)]]))
            return
        store.cancel(room,time.time(),"管理员结束对局，未计战绩")
        notice="✅ 已结束房间。"
    text,kb=(rooms_view(engine.games,cid,notice) if op in {"rooms","confirm"} else gd_view(engine.games,cid,notice) if op in {"gd","gdrule"} else panel_view(engine,cid,notice))
    await q.answer(notice[:120] or "已打开")
    try:
        await q.edit_message_text(text,reply_markup=kb)
    except TelegramError:
        # Same-text click: show toast already sent; do not claim another change.
        pass


async def private_entry(update,context,cid,rid=None):
    engine=context.application.bot_data["engine"]
    service=engine.games
    msg=update.message;user=update.effective_user
    if not msg or not user or user.is_bot or msg.chat.type!=ChatType.PRIVATE or msg.chat.id!=user.id:
        return
    if not service.active(cid):
        await msg.reply_text("本群棋牌大厅暂未开放。请在原群联系管理员。")
        return
    if not await service.current_member(cid,user.id) or not service.active(cid):
        await msg.reply_text("无法确认你是本群当前成员，请返回原群重试。")
        return
    # The room join is not executed by the link itself. The authenticated user chooses join.
    if rid:
        r=service.store.room(cid,rid)
        if not r or not service.mode_active(cid,r["kind"]):
            await msg.reply_text("该房间已结束或未开放，请从原群 /games 打开。")
            return
    await msg.reply_text("🀄 免费棋牌娱乐大厅\n点击下方进入真人牌桌。仅荣誉战绩，不涉及下注、充值或现金。",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("打开可视化牌桌",
                            web_app=WebAppInfo(service.url(cid,rid)))]]))


async def games_start(update,context):
    args=getattr(context,"args",[]) or []
    if len(args)!=1 or not args[0].startswith("games_"):
        return False
    m=START.fullmatch(args[0])
    if not m or not 0<int(m[1])<2**63:
        await update.message.reply_text("无效游戏链接，请从原群 /games 打开。")
        return True
    await private_entry(update,context,-int(m[1]),m[2])
    return True


async def cmd_games(update,context):
    engine=context.application.bot_data["engine"]
    msg=update.message;user=update.effective_user
    if not msg or not user or user.is_bot:return
    if msg.chat.type==ChatType.PRIVATE:
        await msg.reply_text("请在已开启棋牌大厅的原群发送 /games，再点击机器人私聊入口。")
        return
    if msg.chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP) or getattr(msg,"sender_chat",None):
        return
    if getattr(context,"args",None):return  # extra text is not a trusted game command
    cid=msg.chat.id
    if not engine.games.allowed_group(cid):return
    if not engine.games.permit_entry(cid,user.id):return
    engine.mark_command_handled(cid,msg.message_id)
    if not engine.games.active(cid):
        await engine.games.invites.reply_entry(msg,context.bot,"本群棋牌大厅未开放。管理员可通过 /config 设置。")
        return
    if not await engine.games.current_member(cid,user.id) or not engine.games.active(cid):
        return
    link=engine.games.invite_url(cid)
    if not link:
        await engine.games.invites.reply_entry(msg,context.bot,"无法生成机器人私聊入口，请稍后重试。")
        return
    await engine.games.invites.reply_entry(msg,context.bot,"🀄 进入本群免费棋牌大厅，选择创建或加入房间。",
                         reply_markup=InlineKeyboardMarkup(engine.games.invites.buttons(cid,f"games_{-cid}","打开棋牌大厅")))
