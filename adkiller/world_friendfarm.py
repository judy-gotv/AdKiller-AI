"""Server-authoritative, free social farm. All mutations run in WorldStore transaction."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
import math
import unicodedata

CROPS = {
    "cabbage": ("白菜", "🥬", 600, 5, 5),
    "tomato": ("番茄", "🍅", 3600, 10, 12),
    "pumpkin": ("南瓜", "🎃", 28800, 15, 25),
    "rare": ("棋缘灵果", "🍇", 28800, 20, 0),
    "dumpling": ("饺子菜", "🥟", 3600, 10, 10),
    "moonmelon": ("月饼瓜", "🥮", 7200, 15, 15),
}
# Calendar windows are explicitly restricted to these known festival years.
HOLIDAYS = {
    "dumpling": ("2027-02-05", "2027-02-12", "2028-01-25", "2028-02-01"),
    "moonmelon": ("2027-09-14", "2027-09-17", "2028-10-02", "2028-10-05"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS ff_config(id INTEGER PRIMARY KEY CHECK(id=1), theft INTEGER NOT NULL DEFAULT 1,
 weather TEXT NOT NULL DEFAULT 'auto', latest_day INTEGER NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO ff_config(id) VALUES(1);
CREATE TABLE IF NOT EXISTS ff_player(uid INTEGER PRIMARY KEY, alias TEXT UNIQUE NOT NULL, invite TEXT UNIQUE NOT NULL,
 created REAL NOT NULL, rev INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ff_friend(a INTEGER NOT NULL,b INTEGER NOT NULL, requester INTEGER NOT NULL,
 accepted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(a,b));
CREATE TABLE IF NOT EXISTS ff_guild(id TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL, owner INTEGER NOT NULL,
 rev INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ff_guild_member(uid INTEGER PRIMARY KEY,gid TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ff_guild_members ON ff_guild_member(gid);
CREATE TABLE IF NOT EXISTS ff_reward(uid INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(uid,source));
CREATE TABLE IF NOT EXISTS ff_chess_vote(uid INTEGER NOT NULL, match_id INTEGER NOT NULL, city TEXT NOT NULL,
 PRIMARY KEY(uid,match_id));
CREATE TABLE IF NOT EXISTS ff_steal(actor INTEGER NOT NULL, target TEXT NOT NULL, day INTEGER NOT NULL,
 PRIMARY KEY(actor,target,day));
CREATE TABLE IF NOT EXISTS ff_help(actor INTEGER NOT NULL,target INTEGER NOT NULL, plot TEXT NOT NULL, day INTEGER NOT NULL,
 kind TEXT NOT NULL, PRIMARY KEY(actor,target,plot,day,kind));
CREATE INDEX IF NOT EXISTS ff_friend_b ON ff_friend(b);
CREATE INDEX IF NOT EXISTS ff_steal_day ON ff_steal(actor,day);
CREATE INDEX IF NOT EXISTS ff_help_day ON ff_help(actor,day);
CREATE INDEX IF NOT EXISTS ff_rank_xp ON ff_player(json_extract(data,'$.xp') DESC,alias) WHERE json_extract(data,'$.rank')=1;
CREATE INDEX IF NOT EXISTS ff_rank_stolen ON ff_player(json_extract(data,'$.stolen') DESC,alias) WHERE json_extract(data,'$.rank')=1;
CREATE INDEX IF NOT EXISTS ff_rank_victim ON ff_player(json_extract(data,'$.victim') DESC,alias) WHERE json_extract(data,'$.rank')=1;
CREATE TABLE IF NOT EXISTS ff_reminder(uid INTEGER PRIMARY KEY, origin INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
 last REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ff_reminder_due ON ff_reminder(enabled,last);
"""
def dump(x): return json.dumps(x,ensure_ascii=False,separators=(",",":"))
def token(): return secrets.token_hex(8)
def day(now): return int((now+28800)//86400)
def date(now): return dt.datetime.fromtimestamp(now,dt.timezone(dt.timedelta(hours=8))).date().isoformat()
def level(p): return 1+p["xp"]//100
def pair(a,b): return tuple(sorted((a,b)))
def need(test,msg):
    if not test: raise ValueError(msg)
def initial():
    return dict(coins=100,xp=0,slots=6,seeds={k:6 if k=="cabbage" else 0 for k in CROPS},
                goods=dict.fromkeys(CROPS,0),plots={},safe=[],items=dict.fromkeys(("dog","scarecrow","shield"),0),
                dog=False,scarecrow=False,shield=0,decor=0,stolen=0,victim=0,notes=[],rank=False,revenge={},
                order_day=-1,visit="",guild_visit="",nickname="")
class FriendFarm:
    def __init__(self,conn):
        self.conn=conn
        self._last_cleanup=None
        conn.executescript(SCHEMA)
    def _row(self,uid):
        return self.conn.execute("SELECT * FROM ff_player WHERE uid=?",(uid,)).fetchone()
    def _p(self,uid):
        r=self._row(uid)
        need(r is not None,"请先创建农场")
        return json.loads(r["data"])
    def _save(self,uid,p):
        # Limit state growth and use revision CAS at action entry.
        self.conn.execute("UPDATE ff_player SET data=?,rev=rev+1 WHERE uid=?",(dump(p),uid))
    def _cfg(self): return self.conn.execute("SELECT * FROM ff_config WHERE id=1").fetchone()
    def _day(self,now):
        previous=self._cfg()["latest_day"]
        d=max(day(now),previous)
        # Ordinary polling must not write this singleton for every player.
        if d>previous:self.conn.execute("UPDATE ff_config SET latest_day=? WHERE id=1",(d,))
        return d
    def _weather(self,d):
        w=self._cfg()["weather"]
        return w if w!="auto" else ("sun","rain","sun","drought","sun","pests")[int(hashlib.sha256(str(d).encode()).hexdigest(),16)%6]
    def _plot(self,p,slot,ident=None):
        need(type(slot) is int and 0<=slot<p["slots"],"无效田格")
        plot=p["plots"].get(str(slot))
        need(plot is not None and isinstance(ident,str) and ident==plot["id"],"作物已经变化，请刷新")
        return plot
    def _available(self,k,now):
        if k not in HOLIDAYS:return True
        a,b,c,d=HOLIDAYS[k];today=date(now)
        return a<=today<=b or c<=today<=d
    def _price(self,k,d):
        return max(1,CROPS[k][4]//2+2+int(hashlib.sha256(f"{k}:{d}".encode()).hexdigest(),16)%6)
    def _plotview(self,plot,now):
        # A planting's output is fenced to at least half of baseline yield.
        if not plot:return None
        return {k:v for k,v in plot.items() if k!="notified"} | {"mature":now>=plot["ready"],"remaining":max(0,math.ceil(plot["ready"]-now)), "output":self._output(plot)}
    @staticmethod
    def _output(plot):
        base=plot["base"]
        water_loss=max(0,plot["need"]-plot["water"])
        gross=max(math.ceil(base/2),base-water_loss-plot["pest"]+plot["fert"])
        return max(math.ceil(base/2),gross-plot["stolen"])
    def _note(self,p,label):
        p["notes"]=(p["notes"]+[label])[-24:]
    def _activity(self,p,label):
        p["activity"]=(p.get("activity",[])+[label])[-24:]
    def _friend(self,uid,alias):
        need(isinstance(alias,str) and len(alias)<=32,"无效好友")
        r=self.conn.execute("SELECT p.* FROM ff_player p JOIN ff_friend f ON ((f.a=? AND f.b=p.uid) OR (f.b=? AND f.a=p.uid)) WHERE f.accepted=1 AND p.alias=?",(uid,uid,alias)).fetchone()
        need(r is not None,"仅已互相确认的好友可访问")
        return r
    def _limits(self,uid,target,d):
        need(self.conn.execute("SELECT count(*) FROM ff_steal WHERE actor=? AND day=?",(uid,d)).fetchone()[0]<5,"今天最多访问偷菜5次")
        need(not self.conn.execute("SELECT 1 FROM ff_steal WHERE actor=? AND target=? AND day=?",(uid,target,d)).fetchone(),"同一好友或公会每天仅一次")
        self.conn.execute("INSERT INTO ff_steal VALUES(?,?,?)",(uid,target,d))
    def _stealable(self,plot):
        return max(0,min(plot["base"]//5-plot["stolen"],self._output(plot)-math.ceil(plot["base"]/2)))
    def _protected(self,uid,p,other,op,now):
        return not self._cfg()["theft"] or now-self._row(uid)["created"]<259200 or p["shield"]>now or other in p["safe"] or self._row(uid)["alias"] in op["safe"]
    def _guild(self,uid):
        return self.conn.execute("SELECT g.* FROM ff_guild g JOIN ff_guild_member m ON m.gid=g.id WHERE m.uid=?",(uid,)).fetchone()
    def _g_save(self,g,data):
        self.conn.execute("UPDATE ff_guild SET data=?,rev=rev+1 WHERE id=?",(dump(data),g["id"]))
    def _g_view(self,g,uid,now,own=False):
        if not g:return None
        x=json.loads(g["data"]); members=self.conn.execute("SELECT count(*) FROM ff_guild_member WHERE gid=?",(g["id"],)).fetchone()[0]
        return dict(alias=g["id"],code=g["code"] if own else "",rev=g["rev"],members=members, owner=own and uid==g["owner"],
                    seeds=x["seeds"],plot=self._plotview(x["plot"],now),dog=x["dog"],protected=now-x["created"]<259200,notes=x.get("notes",[]) if own else [])
    def _reward(self,uid,p,now):
        found=[]
        # Participants must have cast at least one legal vote, and their city must win.
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='wc_matches'").fetchone():
            for row in self.conn.execute("SELECT v.match_id FROM ff_chess_vote v JOIN wc_matches m ON m.id=v.match_id WHERE v.uid=? AND m.state='finished' AND m.winner=v.city AND NOT EXISTS(SELECT 1 FROM ff_reward r WHERE r.uid=v.uid AND r.source='chess:'||v.match_id) ORDER BY v.match_id LIMIT 30",(uid,)):
                source=f"chess:{row[0]}";self.conn.execute("INSERT INTO ff_reward VALUES(?,?)",(uid,source));p["seeds"]["rare"]+=1;found.append("稀有种子")
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='game_rooms'").fetchone():
            for row in self.conn.execute("SELECT r.id,r.result,s.seat FROM game_rooms r JOIN game_seats s ON r.id=s.room_id WHERE s.user_id=? AND r.phase='finished' AND r.started>0 AND NOT EXISTS(SELECT 1 FROM ff_reward f WHERE f.uid=s.user_id AND f.source='cards:'||r.id) ORDER BY r.touched LIMIT 30",(uid,)):
                try: result=json.loads(row["result"])
                except (ValueError,TypeError):continue
                source=f"cards:{row['id']}";self.conn.execute("INSERT INTO ff_reward VALUES(?,?)",(uid,source))
                if result.get("cancelled") or row["seat"] not in result.get("winners",[]):continue
                item=("dog","scarecrow","shield")[int(hashlib.sha256(source.encode()).hexdigest(),16)%3]
                p["items"][item]+=1;found.append(item)
        return found
    def view(self,uid,now):
        d=self._day(now);w=self._weather(d);r=self._row(uid)
        state=dict(revision=r["rev"] if r else 0,weather=w,season=("冬","春","夏","秋")[(dt.date.fromisoformat(date(now)).month%12)//3],
                   crops={k:dict(label=v[0],icon=v[1],seconds=v[2],price=self._price(k,d),seed=v[4],available=self._available(k,now)) for k,v in CROPS.items()})
        if not r:return state|{"own":None}
        p=json.loads(r["data"])
        friends=[];requests=[];outgoing=[]
        used_targets={x[0] for x in self.conn.execute("SELECT target FROM ff_steal WHERE actor=? AND day=?",(uid,d))}
        # Summaries are computed only for accepted friends. Counts already respect
        # protection, today's shared limit, per-target usage and guaranteed yield.
        def availability(fr,fp):
            protected=self._protected(fr["uid"],fp,r["alias"],p,now)
            allowed=not protected and len(used_targets)<5 and fr["alias"] not in used_targets
            mature=sum(now>=plot["ready"] for plot in fp["plots"].values())
            stealable=sum(now>=plot["ready"] and self._stealable(plot)>0 for plot in fp["plots"].values()) if allowed else 0
            return protected,allowed,mature,stealable
        for f in self.conn.execute("SELECT f.*,p.alias,p.uid FROM ff_friend f JOIN ff_player p ON p.uid=CASE WHEN f.a=? THEN f.b ELSE f.a END WHERE f.a=? OR f.b=? LIMIT 100",(uid,uid,uid)):
            info=dict(alias=f["alias"])
            if f["accepted"]:
                fp=self._p(f["uid"])
                protected,allowed,mature,stealable=availability(f,fp)
                friends.append(info|dict(nickname=fp.get("nickname",""),level=level(fp),stolen=fp["stolen"],victim=fp["victim"],safe=f["alias"] in p["safe"],guild=self._g_view(self._guild(f["uid"]),uid,now),
                    protected=protected,mature=mature,stealable=stealable,dog=fp["dog"]))
            elif f["requester"]!=uid:requests.append(info)
            else:outgoing.append(info)
        visit=None
        if p["visit"]:
            try:
                fr=self._friend(uid,p["visit"]);fp=json.loads(fr["data"])
                protected,allowed,mature,stealable=availability(fr,fp)
                plots=[self._plotview(fp["plots"].get(str(i)),now) for i in range(fp["slots"])]
                for plot in plots:
                    if plot:plot["may_steal"]=bool(allowed and plot["mature"] and self._stealable(plot)>0)
                visit=dict(alias=fr["alias"],nickname=fp.get("nickname",""),rev=fr["rev"],level=level(fp),plots=plots,protected=protected,dog=fp["dog"],stealable=stealable,
                    may_pest=allowed and fr["alias"] in p.get("revenge",{}))
            except ValueError:pass
        ranking={}
        for field in ("xp","stolen","victim"):
            ranking["level" if field=="xp" else field]=[]
            for fr in self.conn.execute(f"SELECT alias,data FROM ff_player WHERE json_extract(data,'$.rank')=1 ORDER BY json_extract(data,'$.{field}') DESC,alias LIMIT 10"):
                fp=json.loads(fr["data"]);ranking["level" if field=="xp" else field].append(dict(alias=fr["alias"],level=level(fp),stolen=fp["stolen"],victim=fp["victim"]))
        order=("cabbage","tomato","pumpkin")[d%3];qty=10
        return state|dict(own={k:v for k,v in p.items() if k not in ("plots","safe","visit","guild_visit")}|dict(alias=r["alias"],invite=r["invite"],level=level(p),shield_remaining=max(0,int(p["shield"]-now)),protected=max(0,int(r["created"]+259200-now)),plots=[self._plotview(p["plots"].get(str(i)),now) for i in range(p["slots"])],remind=bool(self.conn.execute("SELECT 1 FROM ff_reminder WHERE uid=? AND enabled=1",(uid,)).fetchone())),
                          friends=friends,requests=requests,outgoing=outgoing,visit=visit,ranking=ranking,guild=self._g_view(self._guild(uid),uid,now,True),
                          order=dict(crop=order,qty=qty,reward=qty*self._price(order,d)+20,done=p["order_day"]>=d))
    def action(self,uid,data,now,cid=None):
        op=data.get("type");need(isinstance(op,str) and len(op)<=24,"无效操作");r=self._row(uid);d=self._day(now)
        if op=="join":
            need(r is None and type(data.get("revision")) is int and data.get("revision")==0,"玩家已存在")
            need(self.conn.execute("SELECT count(*) FROM ff_player").fetchone()[0]<20000,"农场名额已满")
            self.conn.execute("INSERT INTO ff_player VALUES(?,?,?,?,0,?)",(uid,"农友-"+token(),token(),now,dump(initial())))
            return "创建成功！"
        need(r is not None and type(data.get("revision")) is int and r["rev"]==data["revision"],"状态已变化，请刷新")
        p=json.loads(r["data"]); k=data.get("crop");slot=data.get("slot");message="操作成功";p.setdefault("revenge",{})
        if op in {"buy","plant","sell"}:need(isinstance(k,str) and k in CROPS,"未知作物")
        if op=="buy":
            need(k in CROPS and CROPS[k][4]>0 and self._available(k,now),"种子不可购买")
            cost=CROPS[k][4];need(p["coins"]>=cost,"金币不足");p["coins"]-=cost;p["seeds"][k]+=1
        elif op=="plant":
            need(type(slot) is int and 0<=slot<p["slots"] and str(slot) not in p["plots"],"田格不可种植")
            need(k in CROPS and p["seeds"][k]>0 and self._available(k,now),"种子不足或不在节日窗口")
            p["seeds"][k]-=1;weather=self._weather(d)
            p["plots"][str(slot)]=dict(id=token(),crop=k,ready=now+CROPS[k][2],base=CROPS[k][3],stolen=0,
                water=1 if weather=="rain" else 0,need=2 if weather=="drought" else 1,pest=1 if weather=="pests" else 0,fert=0,notified=False)
            p["xp"]+=2
            message=f"已种下{CROPS[k][0]}"
            self._activity(p,{"kind":"plant","text":message,"at":int(now)})
        elif op=="harvest":
            plot=self._plot(p,slot,data.get("id"));need(now>=plot["ready"],"尚未成熟")
            qty=self._output(plot)
            p["goods"][plot["crop"]]+=qty;del p["plots"][str(slot)];p["xp"]+=10
            message=f"收获 {qty} 个{CROPS[plot['crop']][0]}"
            self._activity(p,{"kind":"harvest","text":message,"at":int(now)})
        elif op in ("water","deworm","fertilize"):
            plot=self._plot(p,slot,data.get("id"));self._help(plot,op);p["xp"]+=2
        elif op=="sell":
            need(k in CROPS and p["goods"][k]>0,"没有此作物")
            price=self._price(k,d);p["goods"][k]-=1;p["coins"]+=price
            message=f"卖出{CROPS[k][0]} ×1，获得 {price} 金币"
            self._activity(p,{"kind":"sell","text":message,"at":int(now)})
        elif op=="order":
            k=("cabbage","tomato","pumpkin")[d%3];need(p["order_day"]<d and p["goods"][k]>=10,"订单已完成或库存不足")
            reward=10*self._price(k,d)+20
            p["goods"][k]-=10;p["coins"]+=reward;p["order_day"]=d;p["xp"]+=25
            message=f"订单完成，获得 {reward} 金币"
            self._activity(p,{"kind":"order","text":message,"at":int(now)})
        elif op=="expand":
            need(p["slots"]<24 and level(p)>=1+(p["slots"]-6)//3+1 and p["coins"]>=80,"未满足等级或金币条件")
            p["slots"]+=3;p["coins"]-=80
        elif op=="decor":
            need(p["decor"]<5 and p["coins"]>=50,"金币不足或装饰已满");p["coins"]-=50;p["decor"]+=1
        elif op=="reminder":
            need(type(data.get("enabled")) is bool and isinstance(cid,int) and cid<0,"从本群入口设置")
            self.conn.execute("INSERT INTO ff_reminder(uid,origin,enabled) VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE SET origin=excluded.origin, enabled=excluded.enabled",(uid,cid,int(data["enabled"])))
        elif op=="rank":
            need(type(data.get("enabled")) is bool,"无效设置");p["rank"]=data["enabled"]
        elif op=="nickname":
            name=data.get("nickname")
            need(isinstance(name,str) and len(name)<=16,"昵称最多16个字符")
            name=" ".join(name.split())
            need(all(c==" " or unicodedata.category(c)[0] in {"L","M","N"} for c in name),"昵称仅限文字、数字和空格")
            p["nickname"]=name;message="好友可见昵称已保存（公开榜仍匿名）"
        elif op=="friend":
            target=self.conn.execute("SELECT uid FROM ff_player WHERE invite=?",(str(data.get("code",""))[:32],)).fetchone()
            need(target is not None and target[0]!=uid,"邀请码无效")
            need(all(self.conn.execute("SELECT count(*) FROM ff_friend WHERE a=? OR b=?",(x,x)).fetchone()[0]<100 for x in (uid,target[0])),"好友名额已满")
            need(self.conn.execute("INSERT OR IGNORE INTO ff_friend(a,b,requester) VALUES(?,?,?)",(*pair(uid,target[0]),uid)).rowcount==1,"好友关系或申请已存在")
            message="好友申请已保存，等待对方确认"
        elif op=="rotate_invite":
            self.conn.execute("UPDATE ff_player SET invite=? WHERE uid=?",(token(),uid))
        elif op in ("accept","reject"):
            target=self.conn.execute("SELECT uid FROM ff_player WHERE alias=?",(str(data.get("alias",""))[:32],)).fetchone()
            need(target is not None,"邀请不存在")
            if op=="accept":need(self.conn.execute("UPDATE ff_friend SET accepted=1 WHERE a=? AND b=? AND requester=? AND accepted=0",(*pair(uid,target[0]),target[0])).rowcount==1,"邀请已失效")
            else:need(self.conn.execute("DELETE FROM ff_friend WHERE a=? AND b=? AND accepted=0",pair(uid,target[0])).rowcount==1,"邀请已失效")
        elif op=="home":
            p["visit"]=""
            message="已回到自己的农场"
        elif op in ("visit","safe","remove"):
            fr=self._friend(uid,data.get("alias"))
            if op=="visit":p["visit"]=fr["alias"]
            elif op=="safe":
                if fr["alias"] in p["safe"]:p["safe"].remove(fr["alias"])
                else:p["safe"].append(fr["alias"])
            else:
                self.conn.execute("DELETE FROM ff_friend WHERE a=? AND b=?",pair(uid,fr["uid"]));p["visit"]=""
                fp=json.loads(fr["data"]);p["safe"]=[x for x in p["safe"] if x!=fr["alias"]];fp["safe"]=[x for x in fp["safe"] if x!=r["alias"]];self._save(fr["uid"],fp)
        elif op in ("steal","pest","help"):
            fr=self._friend(uid,p["visit"]);fp=json.loads(fr["data"]);plot=self._plot(fp,slot,data.get("id"))
            need(type(data.get("target_rev")) is int and fr["rev"]==data.get("target_rev"),"好友田地已变化")
            if op=="help":
                h=data.get("help");need(isinstance(h,str) and h in ("water","deworm","fertilize"),"无效帮助")
                need(self.conn.execute("SELECT count(*) FROM ff_help WHERE actor=? AND day=?",(uid,d)).fetchone()[0]<10,"每日帮助最多10次")
                need(self.conn.execute("INSERT OR IGNORE INTO ff_help VALUES(?,?,?,?,?)",(uid,fr["uid"],plot["id"],d,h)).rowcount==1,"已帮助过")
                self._help(plot,h);p["xp"]+=3;fp["xp"]+=3
                message="帮助好友"+{"water":"浇水","deworm":"除虫","fertilize":"施肥"}[h]
                self._activity(p,{"kind":"help","from":fr["alias"],"text":message,"at":int(now)})
            else:
                need(not self._protected(fr["uid"],fp,r["alias"],p,now),"好友受保护或在免偷名单")
                if op=="steal":need(now>=plot["ready"] and self._stealable(plot)>0,"未成熟或已达偷菜上限")
                else:
                    need(fr["alias"] in p.get("revenge",{}),"仅可对实际偷菜者放虫回访")
                    need(plot["pest"]<plot["base"]//5,"虫害已达上限")
                self._limits(uid,fr["alias"],d)
                if fp["dog"] and secrets.randbelow(100)<35:
                    p["coins"]=max(0,p["coins"]-5);message="被看门狗拦住，最多扣5金币";self._note(fp,{"from":r["alias"],"kind":"dog","text":"看门狗保护成功"})
                elif op=="steal":
                    n=self._stealable(plot);plot["stolen"]+=n;p["goods"][plot["crop"]]+=n;p["stolen"]+=n;fp["victim"]+=n
                    rev=fp.setdefault("revenge",{});rev[r["alias"]]=rev.pop(r["alias"],0)+n
                    while len(rev)>100:rev.pop(next(iter(rev)))
                    message=f"偷得 {n} 个{CROPS[plot['crop']][0]}"
                    self._note(fp,{"from":r["alias"],"kind":"steal","text":f"被偷 {n} 个{CROPS[plot['crop']][0]}","at":int(now)})
                    self._activity(p,{"from":fr["alias"],"kind":"steal-out","text":message,"at":int(now)})
                else:
                    if not fp["scarecrow"]:plot["pest"]+=1;message="回访放虫成功"
                    else:message="被稻草人挡住"
                    self._note(fp,{"from":r["alias"],"kind":"pest","text":"回访虫害（稻草人可阻挡）"})
            self._save(fr["uid"],fp)
        elif op=="reward":
            found=self._reward(uid,p,now);self._save(uid,p);return "领取："+("、".join(found) if found else "暂无已核实胜局掉落")
        elif op=="equip":
            item=data.get("item");need(isinstance(item,str) and item in p["items"] and p["items"][item]>0,"道具不足")
            need(item=="shield" or not p[item],"已装备，保留道具")
            p["items"][item]-=1
            if item=="shield":p["shield"]=max(now,p["shield"])+86400
            else:p[item]=True
        elif op.startswith("guild_"):
            message=self._guild_action(uid,p,r,op,data,now,d) or message
        else:raise ValueError("未知农场操作")
        self._save(uid,p)
        return message
    @staticmethod
    def _help(plot,op):
        if op=="water":need(plot["water"]<plot["need"],"已浇足");plot["water"]+=1
        elif op=="deworm":need(plot["pest"]>0,"没有虫害");plot["pest"]-=1
        else:need(plot["fert"]<1,"已经施肥");plot["fert"]=1
    def _guild_action(self,uid,p,r,op,data,now,d):
        g=self._guild(uid)
        if op=="guild_create":
            need(g is None,"已加入公会");gid="公会-"+token()
            self.conn.execute("INSERT INTO ff_guild VALUES(?,?,?,0,?)",(gid,token(),uid,dump(dict(seeds=0,plot=None,dog=0,created=now,snapshot=[],notes=[]))))
            self.conn.execute("INSERT INTO ff_guild_member VALUES(?,?)",(uid,gid));return
        if op=="guild_join":
            need(g is None,"已加入公会")
            target=self.conn.execute("SELECT * FROM ff_guild WHERE code=?",(str(data.get("code",""))[:32],)).fetchone()
            need(target is not None and self.conn.execute("SELECT count(*) FROM ff_guild_member WHERE gid=?",(target["id"],)).fetchone()[0]<20,"公会不存在或满员")
            self.conn.execute("INSERT INTO ff_guild_member VALUES(?,?)",(uid,target["id"]))
            self.conn.execute("UPDATE ff_guild SET rev=rev+1 WHERE id=?",(target["id"],));return
        if op=="guild_steal":
            fr=self._friend(uid,data.get("alias"));target=self._guild(fr["uid"])
            need(target and (not g or target["id"]!=g["id"]) and type(data.get("target_rev")) is int and target["rev"]==data.get("target_rev"),"无效公会或状态变化")
            x=json.loads(target["data"]);plot=x["plot"];need(self._cfg()["theft"] and now-x["created"]>=259200 and plot and now>=plot["ready"] and self._stealable(plot)>0,"公会菜受保护或不可偷")
            need(not self._protected(fr["uid"],self._p(fr["uid"]),r["alias"],p,now),"好友保护生效")
            self._limits(uid,target["id"],d)
            if secrets.randbelow(100)<min(80,x["dog"]*25):p["coins"]=max(0,p["coins"]-5);note="狗群保护成功"
            else:
                n=self._stealable(plot);plot["stolen"]+=n;p["goods"]["rare"]+=n;p["stolen"]+=n;note=f"被偷 {n} 个灵果"
            x["notes"]=(x.get("notes",[])+[{"from":r["alias"],"text":note}])[-24:]
            self._g_save(target,x);return ("被公会狗群拦住，最多扣5金币" if note=="狗群保护成功" else f"偷得 {n} 个公会灵果")
        need(g is not None and type(data.get("guild_rev")) is int and g["rev"]==data.get("guild_rev"),"公会状态已变化")
        x=json.loads(g["data"])
        if op=="guild_leave":
            need(not x["plot"],"种植中不能退出")
            if uid==g["owner"]:
                next_owner=self.conn.execute("SELECT uid FROM ff_guild_member WHERE gid=? AND uid!=? ORDER BY uid LIMIT 1",(g["id"],uid)).fetchone()
                if next_owner:self.conn.execute("UPDATE ff_guild SET owner=? WHERE id=?",(next_owner[0],g["id"]))
                else:
                    self.conn.execute("DELETE FROM ff_guild_member WHERE uid=?",(uid,));self.conn.execute("DELETE FROM ff_guild WHERE id=?",(g["id"],));return
            self.conn.execute("DELETE FROM ff_guild_member WHERE uid=?",(uid,));self._g_save(g,x);return
        elif op=="guild_seed":
            need(p["seeds"]["rare"]>0 and x["seeds"]<20,"种子不足或公会库存满")
            p["seeds"]["rare"]-=1;x["seeds"]+=1
        elif op=="guild_dog":
            need(p["items"]["dog"]>0 and x["dog"]<3,"看门狗不足或已满");p["items"]["dog"]-=1;x["dog"]+=1
        elif op=="guild_plant":
            need(uid==g["owner"] and x["seeds"]>=3 and not x["plot"],"会长需3颗稀有种子且田地空闲")
            x["seeds"]-=3;x["snapshot"]=[v[0] for v in self.conn.execute("SELECT uid FROM ff_guild_member WHERE gid=? ORDER BY uid",(g["id"],))]
            x["plot"]=dict(id=token(),crop="rare",ready=now+28800,base=5*len(x["snapshot"]),stolen=0,water=1,need=1,pest=0,fert=0)
        elif op=="guild_harvest":
            plot=x["plot"];need(plot and now>=plot["ready"],"公会作物未成熟")
            total=self._output(plot);members=x["snapshot"];share,extra=divmod(total,len(members))
            for i,mid in enumerate(members):
                mp=p if mid==uid else self._p(mid);mp["goods"]["rare"]+=share+(i<extra);mp["xp"]+=10
                if mid!=uid:self._save(mid,mp)
            x["plot"]=None;x["snapshot"]=[]
        else:raise ValueError("未知公会操作")
        self._g_save(g,x)
    def tick(self,now):
        d=self._day(now)
        # Large receipt histories are pruned hourly, not on each 5-second world tick.
        if self._last_cleanup is not None and 0<=now-self._last_cleanup<3600:return
        self.conn.execute("DELETE FROM ff_steal WHERE day<?",(d-2,))
        self.conn.execute("DELETE FROM ff_help WHERE day<?",(d-2,))
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='wc_matches'").fetchone():
            self.conn.execute("DELETE FROM ff_chess_vote WHERE NOT EXISTS(SELECT 1 FROM wc_matches m WHERE m.id=ff_chess_vote.match_id)")
            self.conn.execute("DELETE FROM ff_reward WHERE source LIKE 'chess:%' AND NOT EXISTS(SELECT 1 FROM wc_matches m WHERE m.id=CAST(substr(ff_reward.source,7) AS INTEGER))")
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='game_rooms'").fetchone():
            self.conn.execute("DELETE FROM ff_reward WHERE source LIKE 'cards:%' AND NOT EXISTS(SELECT 1 FROM game_rooms r WHERE r.id=substr(ff_reward.source,7))")
        self._last_cleanup=now
    def reminder_candidates(self,now):
        return self.conn.execute("SELECT r.uid,r.origin FROM ff_reminder r JOIN ff_player p ON p.uid=r.uid WHERE r.enabled=1 AND r.last<=? AND EXISTS(SELECT 1 FROM json_each(p.data,'$.plots') j WHERE json_extract(j.value,'$.ready')<=? AND json_extract(j.value,'$.notified')=0) ORDER BY r.last LIMIT 20",(now-3600,now)).fetchall()
    def defer_reminder(self,uid,now):
        with self.conn:
            self.conn.execute("UPDATE ff_reminder SET last=? WHERE uid=?",(now,uid))
    def claim_reminder(self,uid,now):
        p=self._p(uid);count=0
        for plot in p["plots"].values():
            if plot["ready"]<=now and not plot["notified"]:plot["notified"]=True;count+=1
        if count:self._save(uid,p);self.conn.execute("UPDATE ff_reminder SET last=? WHERE uid=?",(now,uid))
        return count
    def admin_view(self,now):
        c=self._cfg();n=self.conn.execute("SELECT count(*) FROM ff_player").fetchone()[0]
        return {"text":f"好友农场 · {n} 位农友\n偷菜互动：{'开启' if c['theft'] else '关闭'}；全服天气：{c['weather']}\n上限固定，金币仅游戏内使用。","actions":[("theft_off" if c["theft"] else "theft_on","切换好友偷菜"),*[(f"weather_{w}",f"天气：{w}") for w in ("auto","rain","sun","drought","pests")]]}
    def admin(self,key,now):
        if key in ("theft_on","theft_off"):self.conn.execute("UPDATE ff_config SET theft=?",(int(key.endswith("on")),))
        elif key in tuple("weather_"+w for w in ("auto","rain","sun","drought","pests")):self.conn.execute("UPDATE ff_config SET weather=?",(key[8:],))
        else:raise ValueError("未知设置")
        return "已保存"
