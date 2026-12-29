"""World game group admission and global owner configuration Telegram panels."""
from __future__ import annotations

import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ChatType
from telegram.error import TelegramError

from .module_roles import module_allowed, live_member
from .worlds_store import WORLD_KINDS

PATTERN=r"^worlds:(?:home|enable|disable|on|off|admin|ask|confirm):-[1-9][0-9]{0,18}(?::[A-Za-z0-9_]{1,40}){0,2}$"
START=re.compile(r"worlds_([1-9][0-9]{0,18})\Z")


def btn(label,op,cid,*args):
    data=":".join(("worlds",op,str(cid),*args))
    if len(data.encode())>64:raise ValueError("世界设置入口过长")
    return InlineKeyboardButton(label,callback_data=data)


def panel_view(service,cid,owner,notice=""):
    on,modes=service.store.settings(cid)
    lines=["🌏 大型联机世界 · 可视化游戏", "同一机器人下、准入群之间共享全服世界。所有玩法独立免费、无下注与现金兑换。",
           f"本群大厅：{'开启' if on else '关闭'}",f"全局试点：{'准入' if service.pilot(cid) else '未准入或暂停'}",
           f"Mini App 服务：{'已启动（需 HTTPS 反代）' if service.games.ready and service.assets_ready() else '未配置、资源缺失或未启动'}",
           "成员在本群发送 /worlds，通过私聊进入。关闭本群开关只停止本群入口，其他群和共享赛季不重置。"]
    if not service.pilot(cid):lines.append("主人：返回群设置 → 模板、自检与试点 → 功能试点与本群暂停 → 大型联机世界。")
    if notice:lines.append(notice)
    rows=[[btn("关闭本群世界大厅" if on else "开启本群世界大厅","disable" if on else "enable",cid)]]
    for k,(label,_) in WORLD_KINDS.items():
        row=[btn(("✅ " if k in modes else "⏸ ")+label,"off" if k in modes else "on",cid,k)]
        if owner:row.append(btn("全服设置","admin",cid,k))
        rows.append(row)
    rows.append([InlineKeyboardButton("返回群设置",callback_data=f"cfg:open:{cid}")])
    return "\n".join(lines),InlineKeyboardMarkup(rows)


def global_view(service,cid,kind,notice=""):
    text,actions=service.store.admin_view(kind,time.time())
    rows=[]
    # Store a one-time confirmation key rather than embedding long engine
    # actions directly in a Telegram callback (64-byte callback limit).
    for key,label in actions:
        try:rows.append([btn(label,"ask",cid,kind,key)])
        except ValueError:continue
    rows.append([btn("返回世界大厅设置","home",cid)])
    return f"🌏 {WORLD_KINDS[kind][0]} · 主人全服设置\n影响所有已准入群，不重置其他模块。\n\n{text}\n{notice}",InlineKeyboardMarkup(rows)


async def callback(update,context):
    q=update.callback_query
    if not q or not q.data or not re.fullmatch(PATTERN,q.data):return
    engine=context.application.bot_data["engine"]
    s=engine.games.worlds
    _,op,cid_s,*args=q.data.split(":")
    cid=int(cid_s);uid=q.from_user.id
    chat=getattr(q.message,"chat",None)
    if not chat or chat.id!=cid or chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP) or not engine.games.allowed_group(cid):
        await q.answer("请在原群使用世界管理面板",show_alert=True);return
    member=await live_member(context.bot,cid,uid)
    if (not member or member.status not in {"creator","administrator"} or
        not (member.status=="creator" or getattr(member,"can_restrict_members",False)) or
        not await module_allowed(engine,context.bot,cid,uid,"community",member=member,require_restrict=True) or not engine.games.allowed_group(cid)):
        await q.answer("需要本群管理员及群运营权限",show_alert=True);return
    owner=engine.is_owner(uid)
    if op in {"admin","ask","confirm"} and not owner:
        await q.answer("全服设置仅机器人所有者可操作",show_alert=True);return
    notice="";now=time.time()
    try:
        if op in {"enable","disable"} and not args:
            s.store.configure(cid,"lobby",op=="enable");notice="✅ 本群世界大厅已"+("开启" if op=="enable" else "关闭")
        elif op in {"on","off"} and len(args)==1 and args[0] in WORLD_KINDS:
            s.store.configure(cid,args[0],op=="on");notice=f"✅ {WORLD_KINDS[args[0]][0]} 已"+("开启" if op=="on" else "暂停")
        elif op=="admin" and len(args)==1 and args[0] in WORLD_KINDS:
            text,kb=global_view(s,cid,args[0]);await q.answer();await q.edit_message_text(text,reply_markup=kb);return
        elif op=="ask" and len(args)==2 and args[0] in WORLD_KINDS:
            kind,key=args
            label,snapshot=s.store.admin_offer(kind,key,now)
            for token,entry in list(s.confirms.items()):
                if entry[-1]<now:s.confirms.pop(token,None)
            if len(s.confirms)>=256:s.confirms.pop(next(iter(s.confirms)),None)
            token=secrets.token_hex(8);s.confirms[token]=(uid,cid,kind,key,snapshot,now+180)
            await q.answer();await q.edit_message_text(f"确认全服 {WORLD_KINDS[kind][0]}：{label}？\n此操作只影响该世界，需主人确认。",reply_markup=InlineKeyboardMarkup([[btn("确认操作","confirm",cid,token)],[btn("取消","admin",cid,kind)]]));return
        elif op=="confirm" and len(args)==1:
            entry=s.confirms.get(args[0])
            if not entry or entry[:2]!=(uid,cid) or entry[-1]<now:raise ValueError("确认已过期，请重新打开")
            s.confirms.pop(args[0],None);kind,key=entry[2:4]
            notice="✅ "+s.store.admin(kind,key,now,expected_snapshot=entry[4]);text,kb=global_view(s,cid,kind,notice)
            await q.answer(notice[:120]);await q.edit_message_text(text,reply_markup=kb);return
        elif op!="home" or args:raise ValueError("世界游戏入口无效")
        text,kb=panel_view(s,cid,owner,notice);await q.answer(notice[:120] or "已打开");await q.edit_message_text(text,reply_markup=kb)
    except ValueError as exc:await q.answer(str(exc)[:120],show_alert=True)
    except TelegramError:pass


async def worlds_start(update,context):
    args=getattr(context,"args",[]) or []
    if len(args)!=1 or not args[0].startswith("worlds_"):return False
    msg=update.message;uid=update.effective_user
    match=START.fullmatch(args[0]);s=context.application.bot_data["engine"].games.worlds
    if not match or not 0<int(match[1])<2**63:
        await msg.reply_text("无效世界入口，请从原群 /worlds 打开");return True
    cid=-int(match[1])
    if not uid or uid.is_bot or not msg or msg.chat.type!=ChatType.PRIVATE or msg.chat.id!=uid.id:return True
    if not s.active(cid) or not await s.games.current_member(cid,uid.id) or not s.active(cid):
        await msg.reply_text("本群大型联机世界未开放，或无法确认成员身份。");return True
    await msg.reply_text("🌏 大型联机世界 · 选择免费可视化游戏",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("打开大型联机世界",web_app=WebAppInfo(s.url(cid)))]]));return True


async def cmd_worlds(update,context):
    engine=context.application.bot_data["engine"];s=engine.games.worlds;msg=update.message;user=update.effective_user
    if not msg or not user or user.is_bot:return
    if msg.chat.type==ChatType.PRIVATE:
        await msg.reply_text("请在已开放大型联机世界的原群发送 /worlds。");return
    if msg.chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP) or getattr(msg,"sender_chat",None) or getattr(context,"args",None):return
    cid=msg.chat.id
    if not s.games.allowed_group(cid) or not s.games.permit_entry(cid,user.id):return
    engine.mark_command_handled(cid,msg.message_id)
    if not s.active(cid):await msg.reply_text("大型联机世界未开放，可联系管理员通过 /config 开启。");return
    if not await s.games.current_member(cid,user.id) or not s.active(cid):return
    link=s.invite_url(cid)
    if not link:await msg.reply_text("暂时无法生成私聊入口，请稍后重试");return
    await msg.reply_text("🌏 免费大型联机世界：通过私聊进入可视化游戏。",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("打开大型联机世界",url=link)]]))
