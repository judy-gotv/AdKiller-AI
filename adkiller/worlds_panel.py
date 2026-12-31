"""World game group admission and global owner configuration Telegram panels."""
from __future__ import annotations

import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ChatType
from telegram.error import TelegramError

from .game_invites import ENTRY_TTLS, entry_ttl_label
from .module_roles import module_allowed, live_member
from .worlds_store import WORLD_KINDS, WORLD_START, valid_invite

PATTERN=r"^worlds:(?:home|enable|disable|on|off|admin|ask|confirm|invites|direct|entryttl):-[1-9][0-9]{0,18}(?::[A-Za-z0-9_]{1,40}){0,2}$"
START=WORLD_START


def btn(label,op,cid,*args):
    data=":".join(("worlds",op,str(cid),*args))
    if len(data.encode())>64:raise ValueError("世界设置入口过长")
    return InlineKeyboardButton(label,callback_data=data)


def panel_view(service,cid,owner,notice=""):
    on,modes=service.store.settings(cid)
    _,cards,direct=service.games.invites.settings(cid)
    lines=["🌏 大型联机世界 · 可视化游戏", "同一机器人下、准入群之间共享全服世界。所有玩法独立免费、无下注与现金兑换。",
           f"本群大厅：{'开启' if on else '关闭'}",f"全局试点：{'准入' if service.pilot(cid) else '未准入或暂停'}",
           f"Mini App 服务：{'已启动（需 HTTPS 反代）' if service.games.ready and service.assets_ready() else '未配置、资源缺失或未启动'}",
           "联机世界默认全部开放，成员在本群发送 /worlds；启用活动邀请卡后，可按世界直达。关闭本群开关只停止本群入口，其他群和共享赛季不重置。"]
    if not service.pilot(cid):lines.append("主人：返回群设置 → 模板、自检与试点 → 功能试点与本群暂停 → 大型联机世界。")
    if notice:lines.append(notice)
    rows=[[btn("关闭本群世界大厅" if on else "开启本群世界大厅","disable" if on else "enable",cid)]]
    rows.extend([[btn("群内活动邀请卡："+("开启" if cards else "关闭"),"invites",cid)],
                 [btn("直开 Mini App："+("开启" if direct else "关闭"),"direct",cid)]])
    ttl=service.games.invites.entry_ttl(cid)
    lines.append("临时游戏入口： "+entry_ttl_label(ttl)+"（棋牌与世界共用；仅后续群内入口回复）")
    rows.append([btn("🗑 入口自动清理："+entry_ttl_label(ttl),"entryttl",cid)])
    lines.append(service.games.invites.recent(cid,"world"))
    lines.append("直开状态："+("已验证 BotFather 主应用" if service.games.invites.direct(cid) else "备用私聊入口"))
    for k,(label,_) in WORLD_KINDS.items():
        row=[btn(("✅ " if k in modes else "⏸ ")+label,"off" if k in modes else "on",cid,k)]
        if owner:row.append(btn("全服设置","admin",cid,k))
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ 娱乐与群运营",callback_data=f"cfg:cat_community:{cid}"),
                 InlineKeyboardButton("主面板",callback_data=f"cfg:open:{cid}")])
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
    valid_chat=bool(chat and ((chat.id==cid and chat.type in (ChatType.GROUP,ChatType.SUPERGROUP))
                              or (chat.type==ChatType.PRIVATE and chat.id==uid)))
    if not valid_chat or getattr(q.from_user,"is_bot",False) or not engine.games.allowed_group(cid):
        await q.answer("请在原群或本人私聊使用世界管理面板",show_alert=True);return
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
        if op=="entryttl":
            if not args:
                current=s.games.invites.entry_ttl(cid)
                text="🗑 临时游戏入口自动删除（本群共用）\n当前："+entry_ttl_label(current)+"\n仅影响之后 /games、/worlds 产生的普通入口回复，不清理历史消息、私聊、房间邀请卡或活动邀请卡。"
                rows=[[btn(("✅ " if current==v else "")+entry_ttl_label(v),"entryttl",cid,str(v)) for v in ENTRY_TTLS[i:i+3]] for i in range(0,len(ENTRY_TTLS),3)]
                rows.append([btn("返回世界大厅设置","home",cid)])
                await q.answer();await q.edit_message_text(text,reply_markup=InlineKeyboardMarkup(rows));return
            if len(args)!=1 or not args[0].isdigit() or int(args[0]) not in ENTRY_TTLS:raise ValueError("无效清理时间")
            s.games.invites.set_entry_ttl(cid,int(args[0]));notice="✅ 入口自动清理已保存："+entry_ttl_label(int(args[0]))
        elif op=="invites" and not args:
            old=s.games.invites.settings(cid)[1];s.games.invites.set(cid,"worlds",not old)
            notice="✅ 群内活动邀请卡已"+("关闭" if old else "开启")
        elif op=="direct" and not args:
            old=s.games.invites.settings(cid)[2]
            if not old and not await s.games.invites.detect_main_app():
                await q.answer("请先在 BotFather 配置 Main Mini App 为游戏 HTTPS 地址，再开启。",show_alert=True);return
            if not s.games.allowed_group(cid):
                await q.answer("本群已暂停或迁移，请重新打开面板",show_alert=True);return
            s.games.invites.set(cid,"direct",not old);notice="✅ 群内直开已"+("关闭" if old else "开启（棋牌及世界共用）")
        elif op in {"enable","disable"} and not args:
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
    cid=-int(match[1]);kind=match[2];invite_type=match[3];code=match[4]
    if invite_type and not valid_invite(kind,invite_type,code):
        await msg.reply_text("无效游戏邀请链接，请重新索取。");return True
    if not uid or uid.is_bot or not msg or msg.chat.type!=ChatType.PRIVATE or msg.chat.id!=uid.id:return True
    if not s.active(cid) or not await s.games.current_member(cid,uid.id) or not s.active(cid):
        await msg.reply_text("本群大型联机世界未开放，或无法确认成员身份。");return True
    if kind and not s.mode_active(cid,kind):
        await msg.reply_text("此世界暂未开放，请返回原群重试。");return True
    await msg.reply_text("🌏 大型联机世界 · "+(WORLD_KINDS[kind][0] if kind else "选择免费可视化游戏"),reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("打开"+(WORLD_KINDS[kind][0] if kind else "大型联机世界"),web_app=WebAppInfo(s.url(cid,kind,invite_type,code)))]]));return True


async def cmd_worlds(update,context):
    engine=context.application.bot_data["engine"];s=engine.games.worlds;msg=update.message;user=update.effective_user
    if not msg or not user or user.is_bot:return
    if msg.chat.type==ChatType.PRIVATE:
        await msg.reply_text("请在已开放大型联机世界的原群发送 /worlds。");return
    if msg.chat.type not in (ChatType.GROUP,ChatType.SUPERGROUP) or getattr(msg,"sender_chat",None):return
    args=getattr(context,"args",[]) or []
    if len(args)>1 or (args and args[0] not in WORLD_KINDS):return
    kind=args[0] if args else None
    cid=msg.chat.id
    if not s.games.allowed_group(cid) or not s.games.permit_entry(cid,user.id):return
    engine.mark_command_handled(cid,msg.message_id)
    if not await s.games.current_member(cid,user.id):return
    if not kind:
        # Preserve opt-in durable activity cards, but ordinary command replies
        # always enumerate every enabled game even when cards are disabled.
        if s.active(cid) and s.games.invites.settings(cid)[1]:
            if s.games.invites.queue_world(cid,"all",user.id,getattr(msg,"message_thread_id",None),time.time()):return
        text,rows=s.games.invites.directory(cid)
        await s.games.invites.reply_entry(msg,context.bot,text or "本群没有开放的游戏，请联系管理员。",**({"reply_markup":InlineKeyboardMarkup(rows)} if rows else {}))
        return
    if not s.active(cid):await s.games.invites.reply_entry(msg,context.bot,"大型联机世界未开放，可联系管理员通过 /config 开启。");return
    if kind and not s.mode_active(cid,kind):
        await s.games.invites.reply_entry(msg,context.bot,"本群未开放此世界。");return
    if s.games.invites.settings(cid)[1]:
        queued=s.games.invites.queue_world(cid,kind or "all",user.id,getattr(msg,"message_thread_id",None),time.time())
        if queued:return
        # Repeated commands still offer a usable bounded link without reposting
        # the live status cards.
    link=s.invite_url(cid,kind)
    if not link:await s.games.invites.reply_entry(msg,context.bot,"暂时无法生成私聊入口，请稍后重试");return
    label=WORLD_KINDS[kind][0] if kind else "大型联机世界"
    await s.games.invites.reply_entry(msg,context.bot,"🌏 免费"+label+"：进入可视化游戏。",reply_markup=InlineKeyboardMarkup(s.games.invites.buttons(cid,f"worlds_{-cid}"+(f"_{kind}" if kind else ""),"打开"+label)))
