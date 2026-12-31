"""Telegram check-in, contribution tasks and opt-in pseudonymous leaderboard."""
from __future__ import annotations

import asyncio
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ChatType

from .points_store import PointsStore, parse_zone, zone_label

TITLE = "🎖 签到与贡献积分"
LABELS = {"pending": "待审核", "approved": "已通过", "rejected": "未通过"}
PAGE = 6


def reward_label(settings):
    if settings["reward_mode"] == "random":
        return f"随机 +{settings['random_min']}～{settings['random_max']} 分"
    return f"固定 +{settings['daily']} 分"


def _button(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def _markup(rows):
    return InlineKeyboardMarkup(rows)


def _id(value):
    if not value.isascii() or not value.isdigit() or len(value) > 16:
        raise ValueError
    num = int(value)
    if not 0 < num < 2**53:
        raise ValueError
    return num


def _offset(value):
    return 0 if value == "0" else _id(value)


def _nav(rows, offset, extra, callback):
    buttons = []
    if offset:
        buttons.append(_button("上一页", callback(max(0, offset-PAGE))))
    if extra:
        buttons.append(_button("下一页", callback(offset+PAGE)))
    if buttons:
        rows.append(buttons)


class CommunityPoints:
    def __init__(self, ext):
        self.ext = ext
        self.store = PointsStore(ext.engine.storage.conn)

    def enabled(self, chat):
        return bool(self.ext._pilot(chat) and self.store.settings(chat)["enabled"])

    async def eligible(self, bot, cid, uid):
        member = await self.ext._member(bot, cid, uid)
        return bool(member is not None and member.status in (
            ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER
        ) and not getattr(getattr(member, "user", None), "is_bot", False))

    async def save_input(self, draft, raw):
        cid = draft.chat
        if draft.field == "points_daily":
            amount = raw.strip()
            if not amount.isascii() or not amount.isdigit() or len(amount) > 3 or not 1 <= int(amount) <= 100:
                raise ValueError("签到积分需为 1–100 的整数。")
            self.store.set(cid, "daily", int(amount))
            return f"✅ 每日签到奖励已保存：固定 {int(amount)} 分。"
        if draft.field == "points_random":
            match = re.fullmatch(r"([0-9]{1,3})[ \t]*[-–—~～至][ \t]*([0-9]{1,3})", raw.strip())
            if not match:
                raise ValueError("请输入随机积分范围，例如 1-10（1–100 的整数）。")
            low, high = map(int, match.groups())
            self.store.set_random(cid, low, high)
            return f"✅ 每日签到奖励已保存：随机 {low}～{high} 分（含上下限）。"
        if draft.field == "points_zone":
            zone = parse_zone(raw)
            self.store.set(cid, "zone", zone)
            return f"✅ 签到时区已保存：UTC{zone_label(zone)}。已签到的日期不会重复发放。"
        lines = raw.strip().splitlines()
        if draft.field != "points_task" or len(lines) < 3:
            raise ValueError("请填写任务名称、奖励积分、完成要求（至少三行）。")
        raw_award = lines[1].strip()
        if not raw_award.isascii() or not raw_award.isdigit() or len(raw_award) > 4:
            raise ValueError("奖励积分需为 1–1000 的整数。")
        task = self.store.add_task(cid, lines[0], "\n".join(lines[2:]), int(raw_award), draft.actor, int(time.time()))
        return f"✅ 贡献任务 #{task} 已建好。" + (
            "成员可在 /community 签到与贡献积分中查看，完成后申请审核。"
            if self.enabled(cid) else "积分功能当前未开放，将在开启后对本群成员显示。"
        )

    def admin_view(self, cid, page="home", arg=0):
        values = self.store.settings(cid)
        prefix = f"ce:pa:{cid}"
        back = [_button("返回积分管理", f"{prefix}:home")]
        if page == "home":
            text = (
                f"{TITLE}管理 · {'开启' if values['enabled'] else '关闭'}\n"
                f"实际状态：{'运行中' if self.enabled(cid) else '未开放'}\n"
                f"每日签到：{reward_label(values)} · UTC{zone_label(values['zone'])}\n"
                f"待审核贡献：{self.store.pending_count(cid)} 项\n"
                "积分仅为社区荣誉；不兑换商品、现金或抽奖机会。\n"
                "不根据聊天次数计分；贡献须由其他有权限的管理员人工核实、批准。\n"
                "排行榜默认不公开，成员自行选择匿名参与或撤回。\n"
                "积分运行还需主人开放本群的「群运营」试点。"
            )
            rows = [
                [_button("关闭（保留记录）" if values["enabled"] else "开启", f"{prefix}:{'off' if values['enabled'] else 'on'}")],
                [_button("设置固定积分", f"ce:in:{cid}:points_daily:0"), _button("设置随机积分", f"ce:in:{cid}:points_random:0")],
                [_button("设置时区", f"ce:in:{cid}:points_zone:0")],
                [_button("新增贡献任务", f"ce:in:{cid}:points_task:0"), _button("管理开放任务", f"{prefix}:tasks:0")],
                [_button("待审核申请", f"{prefix}:pending:0"), _button("最近积分流水", f"{prefix}:history")],
                [_button("返回群运营管理", f"ce:admin:{cid}")],
            ]
            return text, _markup(rows)
        if page == "tasks":
            entries = self.store.tasks(cid, arg, PAGE+1)
            rows = [[_button(f"#{r['id']} {r['title'][:32]} +{r['award']} 分", f"{prefix}:task:{r['id']}")] for r in entries[:PAGE]]
            _nav(rows, arg, len(entries)>PAGE, lambda x: f"{prefix}:tasks:{x}")
            rows += [back]
            return "开放的贡献任务" + ("（暂无）" if not entries else ""), _markup(rows)
        if page == "task":
            task = self.store.task(cid, arg)
            if not task:
                return "这条任务不存在。", _markup([back])
            rows = [] if task["closed"] else [[_button("关闭任务（保留已有申请）", f"{prefix}:closeask:{arg}")]]
            return (
                f"贡献任务 #{arg} · {'已关闭' if task['closed'] else '开放'}\n"
                f"{task['title']} · +{task['award']} 分\n\n{task['details']}\n"
                "关闭后不再接受新申请。已有申请仍按原定分值审核。"
            ), _markup(rows+[back])
        if page == "pending":
            entries = self.store.pending(cid, arg, PAGE+1)
            rows = [
                [_button(f"#{r['id']} {r['title'][:25]} · {r['user_id']}", f"{prefix}:claim:{r['id']}")]
                for r in entries[:PAGE]
            ]
            _nav(rows, arg, len(entries)>PAGE, lambda x: f"{prefix}:pending:{x}")
            return "待审核申请" + ("（暂无）" if not entries else "") + "\n仅当前有管理权限的群管理员可批准。", _markup(rows+[back])
        if page == "claim":
            claim = self.store.claim(cid, arg)
            if not claim:
                return "这条申请不存在。", _markup([back])
            rows = [] if claim["state"] != "pending" else [
                [_button("核实后批准", f"{prefix}:approveask:{arg}"), _button("不通过", f"{prefix}:rejectask:{arg}")]
            ]
            return (
                f"申请 #{arg} · {LABELS[claim['state']]}\n成员 ID：{claim['user_id']}\n"
                f"任务：{claim['title']} · +{claim['award']} 分\n\n要求：{claim['details']}\n"
                "请自行核对任务完成凭据，不能仅凭成员点击申请发放积分。"
            ), _markup(rows+[[ _button("返回待审核", f"{prefix}:pending:0") ]])
        if page == "history":
            history = self.store.recent(cid)
            lines = ["最近 8 条群积分流水（仅管理面板）"]
            lines.extend(
                f"#{r['id']} 成员 {r['user_id']} · {('签到 '+r['source']) if r['kind']=='checkin' else ('任务 #'+r['source'])} "
                f"+{r['amount']} 分" + (f" · 审核人 {r['approved_by']}" if r["approved_by"] else "")
                for r in history
            )
            if not history:
                lines.append("暂无流水")
            return "\n".join(lines), _markup([back])
        return "此面板已失效。", _markup([back])

    async def admin_callback(self, query, bot, parts):
        if len(parts) not in (4, 5) or query.message.chat.type != ChatType.PRIVATE:
            await query.answer("请从本群 /config 打开私聊运营面板。", show_alert=True)
            return
        try:
            if not parts[2].startswith("-"):
                raise ValueError
            cid, arg = -_id(parts[2][1:]), _offset(parts[4]) if len(parts)==5 else 0
        except ValueError:
            await query.answer("面板已失效。", show_alert=True)
            return
        actor = query.from_user.id
        if (query.message.chat.id != actor or getattr(query.from_user, "is_bot", False)
                or not await self.ext._allowed(bot, cid, actor) or not self.ext._known(cid)):
            await query.answer("需要本群管理员权限。", show_alert=True)
            return
        action = parts[3]
        if action in ("home", "tasks", "task", "pending", "claim", "history"):
            self.ext.cancel_input(query.message.chat.id,actor,cid)
            await query.answer()
            await self.ext._edit(query, *self.admin_view(cid, action, arg))
        elif action in ("on", "off"):
            self.store.set(cid, "enabled", action=="on")
            notify = ("已开启。" if self.enabled(cid) else "已保存开关。未运行，请检查群运营试点。") if action == "on" else "已关闭，历史积分保留。"
            await query.answer(notify, show_alert=True)
            await self.ext._edit(query, *self.admin_view(cid))
        elif action in ("closeask", "approveask", "rejectask"):
            if action != "closeask" and not self.enabled(cid):
                await query.answer("积分功能未开放，不能审核申请。", show_alert=True)
                return
            claim = self.store.claim(cid, arg) if action != "closeask" else self.store.task(cid, arg)
            if claim is None or (action == "closeask" and claim["closed"]) or (action != "closeask" and claim["state"] != "pending"):
                await query.answer("条目不存在或已处理。", show_alert=True)
                return
            prompt = "关闭该任务？" if action == "closeask" else (
                f"确定已核实并给成员 {claim['user_id']} 发放 {claim['award']} 分？"
                if action == "approveask" else f"确定不通过成员 {claim['user_id']} 的申请？此申请不能自动重提。"
            )
            await query.answer()
            await self.ext._edit(query, prompt, _markup([[
                _button("确认", f"ce:pa:{cid}:{action[:-3]}:{arg}"),
                _button("返回", f"ce:pa:{cid}:{'task' if action == 'closeask' else 'claim'}:{arg}"),
            ]]))
        elif action == "close":
            done = self.store.close_task(cid, arg)
            await query.answer("已关闭该任务。" if done else "该任务已关闭或不存在。", show_alert=True)
            await self.ext._edit(query, *self.admin_view(cid, "tasks"))
        elif action in ("approve", "reject"):
            claim = self.store.claim(cid, arg)
            if not claim or claim["state"] != "pending" or not self.enabled(cid):
                await query.answer("申请已处理、不存在或功能已暂停。", show_alert=True)
                return
            if action == "approve":
                if claim["user_id"] == actor:
                    await query.answer("不能审批自己的贡献任务，请由另一名管理员核实。", show_alert=True)
                    return
                if not await self.eligible(bot, cid, claim["user_id"]):
                    await query.answer("申请者不在群中、受限制或无法核实。未发放积分。", show_alert=True)
                    return
                if not await self.ext._allowed(bot, cid, actor) or not self.enabled(cid):
                    await query.answer("权限或功能状态已改变。未发放积分。", show_alert=True)
                    return
            result = self.store.decide(cid, arg, actor, action == "approve", int(time.time()))
            feedback = {"approved": f"✅ 已批准并发放 {claim['award']} 分。", "rejected": "已拒绝该申请，未发放积分。"}
            await query.answer(feedback.get(result, "申请已处理、功能关闭或状态已变化，未重复发放。"), show_alert=True)
            await self.ext._edit(query, *self.admin_view(cid, "pending"))
        else:
            await query.answer("面板已失效。", show_alert=True)

    def member_view(self, cid, page="home", arg=0):
        prefix = "ce:pm"
        back = [_button("返回积分菜单", f"{prefix}:home")]
        if page == "home":
            settings = self.store.settings(cid)
            return (
                f"{TITLE}\n每日签到：{reward_label(settings)} · UTC{zone_label(settings['zone'])}\n"
                "完成贡献任务后申请，由管理员核实批准，不能通过反复聊天赚取积分。\n"
                "积分仅供社区荣誉，不可兑换或下注。成员界面的个人积分、申请和流水仅在本人弹窗显示；管理员可审核和查看近期流水。\n"
                "排行榜默认不参加，自愿加入后仅在群成员主动查看时展示随机昵称及总分，可撤回。",
                _markup([
                    [_button("今日签到", f"{prefix}:sign"), _button("我的积分", f"{prefix}:mine")],
                    [_button("贡献任务", f"{prefix}:tasks:0"), _button("我的申请", f"{prefix}:claims")],
                    [_button("最近积分流水", f"{prefix}:history"), _button("查看排行榜", f"{prefix}:rank")],
                    [_button("同意匿名参与排行榜", f"{prefix}:show"), _button("退出排行榜", f"{prefix}:hide")],
                    [_button("返回群运营菜单", "ce:home")],
                ]),
            )
        if page == "tasks":
            entries = self.store.tasks(cid, arg, PAGE+1)
            rows = [[_button(f"{r['title'][:40]} · +{r['award']} 分", f"{prefix}:task:{r['id']}")] for r in entries[:PAGE]]
            _nav(rows, arg, len(entries)>PAGE, lambda x: f"{prefix}:tasks:{x}")
            return "群贡献任务" + ("（暂无开放任务）" if not entries else ""), _markup(rows+[back])
        if page == "task":
            task = self.store.task(cid, arg)
            if not task:
                return "这条任务不存在。", _markup([back])
            rows = [] if task["closed"] else [[_button("完成后申请管理员审核", f"{prefix}:request:{arg}")]]
            rows += [[_button("查看其他任务", f"{prefix}:tasks:0")], back]
            return (
                f"{task['title']} · +{task['award']} 分 · {'已关闭' if task['closed'] else '开放'}\n\n"
                f"{task['details']}\n\n请按要求完成并备好凭据。管理员核实后方可获得积分。"
            ), _markup(rows)
        return "积分菜单已失效。", _markup([back])

    async def member_callback(self, query, bot, parts):
        if len(parts) not in (3, 4) or query.message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            await query.answer("请在本群 /community 使用此功能。", show_alert=True)
            return
        actor, cid, action = query.from_user.id, query.message.chat.id, parts[2]
        try:
            arg = _offset(parts[3]) if len(parts)==4 else 0
        except ValueError:
            await query.answer("入口已失效。", show_alert=True)
            return
        if not self.ext._known(cid) or getattr(query.from_user, "is_bot", False):
            await query.answer("需要未受限制的真实本群成员。", show_alert=True)
            return
        # A privacy withdrawal is available from an old group card even when
        # points are paused, membership can't be confirmed or the user is muted.
        # The action can remove only this verified caller's own alias.
        if action == "hide":
            self.store.opt_out(cid, actor)
            await query.answer("已退出匿名排行榜。已发放积分不变。", show_alert=True)
            return
        if not await self.eligible(bot,cid,actor):
            await query.answer("需要未受限制的真实本群成员。", show_alert=True)
            return
        if not self.enabled(cid):
            await query.answer("积分功能未开放或已暂停。", show_alert=True)
            return
        if action in ("home", "tasks", "task"):
            await query.answer()
            await self.ext._edit(query, *self.member_view(cid, action, arg))
        elif action == "sign":
            state, amount, total, day = self.store.checkin(cid, actor, int(time.time()))
            notice = {
                "awarded": f"✅ {day} 签到成功，+{amount} 分；本群总积分 {total}。",
                "duplicate": f"{day} 已签到，不重复计分。总积分 {total}。",
                "disabled": "积分功能已暂停，未发放积分。",
            }
            await query.answer(notice[state], show_alert=True)
        elif action == "mine":
            alias = self.store.alias(cid, actor)
            await query.answer(
                f"本群积分：{self.store.balance(cid,actor)} 分。\n"
                + (f"已参加匿名排行榜，昵称：{alias}" if alias else "未参加排行榜，个人积分仅自己可查。"), show_alert=True,
            )
        elif action == "history":
            rows = self.store.history(cid, actor, 4)
            lines = [
                f"+{r['amount']} 分 · {('签到 '+r['source']) if r['kind']=='checkin' else ('任务 '+str(r['title'] or r['source'])[:18])}"
                for r in rows
            ]
            await query.answer(("最近积分流水\n"+"\n".join(lines) if lines else "暂无积分流水。")[:195], show_alert=True)
        elif action == "request":
            result = self.store.request(cid,arg,actor,int(time.time()))
            notice = {
                "submitted": "✅ 申请已保存，等待管理员审核；尚未发放积分。",
                "pending": "已提交过申请，正在等待审核。",
                "approved": "本项任务已批准发放过积分，不重复奖励。",
                "rejected": "本项任务未通过，不可重复申请；请联系管理员。",
                "closed": "任务已关闭或不存在。", "full": "待审核队列已满，请等待已有申请处理。",
                "disabled": "积分功能已暂停，未创建申请。",
            }
            await query.answer(notice[result], show_alert=True)
        elif action == "claims":
            claims = self.store.user_claims(cid, actor)
            lines = [f"{r['title'][:18]} · {LABELS[r['state']]} (+{r['award']})" for r in claims]
            await query.answer(("你的最近申请\n"+"\n".join(lines) if lines else "暂无贡献任务申请。")[:195], show_alert=True)
        elif action == "show":
            alias = self.store.opt_in(cid, actor)
            await query.answer(f"已同意匿名参与。本群随机昵称：{alias}。可随时退出。" if alias else "积分功能已暂停。", show_alert=True)
        elif action == "rank":
            if not self.ext._rate(cid, f"pointsrank:{actor}", 5):
                await query.answer("请稍后再查看排行榜。", show_alert=True)
                return
            # Fresh membership checks for up to five leading pseudonyms. Never expose any IDs,
            # and recheck visibility after awaiting Telegram (member may have withdrawn).
            rows = self.store.leaderboard(cid)
            eligible = await asyncio.gather(*(self.eligible(bot,cid,r["user_id"]) for r in rows))
            if not self.enabled(cid):
                await query.answer("积分功能已暂停。", show_alert=True)
                return
            visible = [r for r, ok in zip(rows,eligible) if ok and self.store.alias(cid,r["user_id"]) == r["alias"]]
            lines = [f"{i}. {r['alias']} · {r['points']}分" for i,r in enumerate(visible,1)]
            await query.answer(("匿名排行榜\n"+"\n".join(lines) if lines else "暂无可展示的自愿参与记录。")[:195], show_alert=True)
        else:
            await query.answer("入口已失效。", show_alert=True)
