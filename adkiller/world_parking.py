"""Free social parking: private friendship, server-timed integer virtual currency.

Every mutation runs in the WorldStore transaction. Car and space uniqueness
are also enforced by SQLite; stale or replayed requests cannot settle twice.
"""
from __future__ import annotations

import secrets
import math
import unicodedata

CARS = (
    ("奥拓", 0, 2, "mint"),
    ("夏利", 180, 4, "cream"),
    ("桑塔纳", 500, 7, "blue"),
    ("宝马", 1200, 12, "silver"),
    ("兰博基尼", 3200, 20, "gold"),
)
INITIAL_SPACES = 3
MAX_SPACES = 12
MAX_SECONDS = 8 * 3600
FINE_PERCENT = 30
MAX_FRIENDS = 100
MAX_PLAYERS = 20000
SCHEMA = """
CREATE TABLE IF NOT EXISTS pk_config(id INTEGER PRIMARY KEY CHECK(id=1),
 enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN(0,1)));
INSERT OR IGNORE INTO pk_config(id) VALUES(1);
CREATE TABLE IF NOT EXISTS pk_player(uid INTEGER PRIMARY KEY, alias TEXT NOT NULL UNIQUE,
 code TEXT NOT NULL UNIQUE, nickname TEXT NOT NULL DEFAULT '', coins INTEGER NOT NULL DEFAULT 100 CHECK(coins>=0),
 car INTEGER NOT NULL DEFAULT 0 CHECK(car BETWEEN 0 AND 4),
 spaces INTEGER NOT NULL DEFAULT 3 CHECK(spaces BETWEEN 3 AND 12),
 rev INTEGER NOT NULL DEFAULT 0, visit TEXT NOT NULL DEFAULT '',
 earned INTEGER NOT NULL DEFAULT 0, fines INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pk_friend(a INTEGER NOT NULL,b INTEGER NOT NULL,requester INTEGER NOT NULL,
 accepted INTEGER NOT NULL DEFAULT 0 CHECK(accepted IN(0,1)),PRIMARY KEY(a,b),CHECK(a<b));
CREATE INDEX IF NOT EXISTS pk_friend_b ON pk_friend(b);
CREATE TABLE IF NOT EXISTS pk_parking(driver INTEGER PRIMARY KEY, host INTEGER NOT NULL,
 slot INTEGER NOT NULL CHECK(slot BETWEEN 0 AND 11), token TEXT NOT NULL UNIQUE,
 car INTEGER NOT NULL CHECK(car BETWEEN 0 AND 4), started INTEGER NOT NULL,
 UNIQUE(host,slot),CHECK(driver<>host));
CREATE INDEX IF NOT EXISTS pk_parking_start ON pk_parking(started);
CREATE TABLE IF NOT EXISTS pk_log(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL,
 kind TEXT NOT NULL, peer TEXT NOT NULL DEFAULT '', amount INTEGER NOT NULL DEFAULT 0, stamp INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS pk_log_uid_id ON pk_log(uid,id DESC);
"""


def need(test, message):
    if not test:
        raise ValueError(message)


def pair(a, b):
    return tuple(sorted((a,b)))


def expand_cost(spaces):
    return 250 + (spaces-INITIAL_SPACES)*100


class ParkingWorld:
    # Fixed trusted class constants only: no client input becomes SQL.
    prefix="pk_"
    mode="parking"
    cars=CARS
    max_seconds=MAX_SECONDS

    def __init__(self, conn):
        self.conn = conn
        conn.executescript(SCHEMA.replace("pk_",self.prefix))

    def _execute(self,sql,parameters=()):
        return self.conn.execute(sql.replace("pk_",self.prefix),parameters)

    def _row(self, uid):
        return self._execute("SELECT * FROM pk_player WHERE uid=?", (uid,)).fetchone()

    def _enabled(self):
        return bool(self._execute("SELECT enabled FROM pk_config WHERE id=1").fetchone()[0])

    def _friend(self, uid, alias):
        need(isinstance(alias,str) and len(alias)<=32,"无效好友")
        target=self._execute("SELECT p.* FROM pk_player p JOIN pk_friend f ON ((f.a=? AND f.b=p.uid) OR (f.b=? AND f.a=p.uid)) WHERE f.accepted=1 AND p.alias=?", (uid,uid,alias)).fetchone()
        need(target is not None,"需要双方确认好友")
        return target

    def _bump(self,*uids):
        for uid in set(uids):
            self._execute("UPDATE pk_player SET rev=rev+1 WHERE uid=?", (uid,))

    def _log(self,uid,kind,now,peer="",amount=0):
        self._execute("INSERT INTO pk_log(uid,kind,peer,amount,stamp) VALUES(?,?,?,?,?)",(uid,kind,peer,amount,int(now)))
        self._execute("DELETE FROM pk_log WHERE uid=? AND id IN (SELECT id FROM pk_log WHERE uid=? ORDER BY id DESC LIMIT -1 OFFSET 30)",(uid,uid))

    def _gross(self, row, now):
        elapsed=max(0,min(self.max_seconds,math.floor(now)-row["started"]))
        return elapsed, elapsed//60*self.cars[row["car"]][2]

    def _settle(self,row,now,reason):
        """Consume the specific token once; never deduct the driver's balance."""
        gross=self._gross(row,now)[1]
        fine=gross*FINE_PERCENT//100 if reason=="ticket" else 0
        net=gross-fine
        if not self._execute("DELETE FROM pk_parking WHERE token=?",(row["token"],)).rowcount:
            raise ValueError("车辆已经离开")
        driver=self._row(row["driver"]); host=self._row(row["host"])
        self._execute("UPDATE pk_player SET coins=coins+?,earned=earned+?,rev=rev+1 WHERE uid=?",(net,net,row["driver"]))
        self._execute("UPDATE pk_player SET coins=coins+?,fines=fines+?,rev=rev+1 WHERE uid=?",(fine,fine,row["host"]))
        self._log(row["driver"],reason,now,host["alias"],net)
        self._log(row["host"],"fine" if reason=="ticket" else "departed",now,driver["alias"],fine)
        return net,fine

    def tick(self,now):
        # Indexed and bounded; on a quiet server offline earnings are settled
        # on the next view too. No persistent per-minute rows or timers.
        rows=self._execute("SELECT * FROM pk_parking WHERE started<=? ORDER BY started LIMIT 200",(math.floor(now)-self.max_seconds,)).fetchall()
        for row in rows:self._settle(row,now,"expired")

    def _settle_relevant(self,uid,now):
        # Always settle the current player's own car and lot, even with a
        # global tick backlog. Visiting a different lot is checked in action.
        rows=self._execute("SELECT * FROM pk_parking WHERE (driver=? OR host=?) AND started<=?",(uid,uid,math.floor(now)-self.max_seconds)).fetchall()
        for row in rows:self._settle(row,now,"expired")

    def _slot(self,row,viewer,owner,now):
        elapsed,gross=self._gross(row,now)
        driver=self._row(row["driver"])
        return dict(slot=row["slot"],occupied=True,car=row["car"],driver=driver["alias"] if owner or row["driver"]==viewer else "其他车友",
                    mine=row["driver"]==viewer,elapsed=elapsed,remaining=self.max_seconds-elapsed,
                    gross=gross,fine=gross*FINE_PERCENT//100,token=row["token"] if owner or row["driver"]==viewer else "")

    def _lot(self,p,viewer,now):
        rows={r["slot"]:r for r in self._execute("SELECT * FROM pk_parking WHERE host=?",(p["uid"],))}
        return [self._slot(rows[i],viewer,p["uid"]==viewer,now) if i in rows else dict(slot=i,occupied=False)
                for i in range(p["spaces"])]

    def view(self,uid,now):
        self.tick(now)
        self._settle_relevant(uid,now)
        state=dict(mode=self.mode,revision=0,enabled=self._enabled(),max_spaces=MAX_SPACES,max_seconds=self.max_seconds,
                   fine_percent=FINE_PERCENT,cars=[dict(name=n,cost=cost,rate=rate,color=color) for n,cost,rate,color in self.cars])
        p=self._row(uid)
        if not p:return state|dict(own=None)
        visit=None;friends=[];requests=[];outgoing=[]
        rows=self._execute("SELECT f.*,p.uid,p.alias,p.nickname,p.spaces FROM pk_friend f JOIN pk_player p ON p.uid=CASE WHEN f.a=? THEN f.b ELSE f.a END WHERE f.a=? OR f.b=? ORDER BY p.alias LIMIT ?",(uid,uid,uid,MAX_FRIENDS)).fetchall()
        for f in rows:
            info=dict(alias=f["alias"])
            if f["accepted"]:
                # The selected lot is settled before displaying; other lots
                # only show their current number of active (not expired) cars.
                n=self._execute("SELECT count(*) FROM pk_parking WHERE host=? AND started>?",(f["uid"],math.floor(now)-self.max_seconds)).fetchone()[0]
                friends.append(info|dict(nickname=f["nickname"],slots=f["spaces"],free=f["spaces"]-n))
                if p["visit"]==f["alias"]:
                    self._settle_relevant(f["uid"],now)
                    fp=self._row(f["uid"])
                    visit=info|dict(nickname=fp["nickname"],slots=self._lot(fp,uid,now))
            elif f["requester"]==uid:outgoing.append(info)
            else:requests.append(info)
        # Settlements during visit may have advanced our revision/balance.
        p=self._row(uid)
        parked=self._execute("SELECT * FROM pk_parking WHERE driver=?",(uid,)).fetchone()
        parking=None
        if parked:
            host=self._row(parked["host"])
            parking=self._slot(parked,uid,False,now)|dict(host=host["alias"],host_name=host["nickname"])
        return state|dict(revision=p["rev"],own=dict(alias=p["alias"],nickname=p["nickname"],code=p["code"],coins=p["coins"],car=p["car"],
            spaces=p["spaces"],slots=self._lot(p,uid,now),expand_cost=expand_cost(p["spaces"]),earned=p["earned"],fines=p["fines"],parking=parking),
            friends=friends,requests=requests,outgoing=outgoing,visit=visit,
            logs=[dict(kind=r["kind"],peer=r["peer"],amount=r["amount"],stamp=r["stamp"]) for r in self._execute("SELECT kind,peer,amount,stamp FROM pk_log WHERE uid=? ORDER BY id DESC LIMIT 30",(uid,))])

    def action(self,uid,data,now):
        op=data.get("type")
        need(isinstance(op,str) and len(op)<=24,"无效操作")
        self._settle_relevant(uid,now)
        p=self._row(uid)
        if op=="join":
            need(p is None and type(data.get("revision")) is int and data["revision"]==0,"玩家已存在")
            need(self._execute("SELECT count(*) FROM pk_player").fetchone()[0]<MAX_PLAYERS,"车库名额已满")
            self._execute("INSERT INTO pk_player(uid,alias,code) VALUES(?,?,?)",(uid,"车友-"+secrets.token_hex(6),secrets.token_hex(8)))
            return f"车库已创建，获得{self.cars[0][0]}和3个车位"
        need(p is not None and type(data.get("revision")) is int and data["revision"]==p["rev"],"状态已变化，请刷新")
        if op=="nickname":
            name=data.get("nickname")
            need(isinstance(name,str) and len(name)<=16,"昵称最多16个字符")
            name=" ".join(name.split())
            need(all(c==" " or unicodedata.category(c)[0] in {"L","M","N"} for c in name),"昵称仅限文字、数字和空格")
            self._execute("UPDATE pk_player SET nickname=? WHERE uid=?",(name,uid))
        elif op=="rotate_code":
            self._execute("UPDATE pk_player SET code=? WHERE uid=?",(secrets.token_hex(8),uid))
        elif op=="friend":
            code=data.get("code")
            need(isinstance(code,str) and len(code)==16,"无效好友邀请码")
            f=self._execute("SELECT uid FROM pk_player WHERE code=?",(code,)).fetchone()
            need(f is not None and f[0]!=uid,"无效好友邀请码")
            other=f[0]
            need(all(self._execute("SELECT count(*) FROM pk_friend WHERE a=? OR b=?",(x,x)).fetchone()[0]<MAX_FRIENDS for x in (uid,other)),"好友名额已满")
            need(self._execute("INSERT OR IGNORE INTO pk_friend(a,b,requester) VALUES(?,?,?)",(*pair(uid,other),uid)).rowcount==1,"已是好友或已有申请")
            self._bump(uid,other)
            return "好友申请已保存，等待对方确认"
        elif op in {"accept","reject"}:
            alias=data.get("alias")
            need(isinstance(alias,str) and len(alias)<=32,"无效好友")
            f=self._execute("SELECT uid FROM pk_player WHERE alias=?",(alias,)).fetchone()
            need(f is not None,"好友申请不存在")
            other=f[0]
            if op=="accept":
                changed=self._execute("UPDATE pk_friend SET accepted=1 WHERE a=? AND b=? AND requester=? AND accepted=0",(*pair(uid,other),other)).rowcount
            else:changed=self._execute("DELETE FROM pk_friend WHERE a=? AND b=? AND accepted=0",pair(uid,other)).rowcount
            need(changed==1,"好友申请已失效")
            self._bump(uid,other)
            return "好友关系已确认" if op=="accept" else "申请已取消"
        elif op in {"visit","remove"}:
            other=self._friend(uid,data.get("alias"))
            if op=="visit":self._execute("UPDATE pk_player SET visit=? WHERE uid=?",(other["alias"],uid))
            else:
                # Removing consent immediately clears vehicles in either
                # direction at accrued net earnings, without a surprise fine.
                for row in self._execute("SELECT * FROM pk_parking WHERE (driver=? AND host=?) OR (driver=? AND host=?)",(uid,other["uid"],other["uid"],uid)).fetchall():
                    self._settle(row,now,"unfriended")
                self._execute("DELETE FROM pk_friend WHERE a=? AND b=?",pair(uid,other["uid"]))
                self._execute("UPDATE pk_player SET visit='' WHERE (uid=? AND visit=?) OR (uid=? AND visit=?)",(uid,other["alias"],other["uid"],p["alias"]))
                self._bump(uid,other["uid"])
                return "好友已解除，双方相互停放的车辆已结算"
        elif op=="home":
            self._execute("UPDATE pk_player SET visit='' WHERE uid=?",(uid,))
        elif op=="park":
            need(self._enabled(),"主人已暂停新停车")
            other=self._friend(uid,data.get("alias"))
            need(p["visit"]==other["alias"],"请先访问此好友停车场")
            slot=data.get("slot")
            need(type(slot) is int and 0<=slot<other["spaces"],"无效车位")
            need(not self._execute("SELECT 1 FROM pk_parking WHERE driver=?",(uid,)).fetchone(),"请先收回自己的车辆")
            self._settle_relevant(other["uid"],now)
            need(not self._execute("SELECT 1 FROM pk_parking WHERE host=? AND slot=?",(other["uid"],slot)).fetchone(),"车位已被占用，请刷新")
            self._execute("INSERT INTO pk_parking(driver,host,slot,token,car,started) VALUES(?,?,?,?,?,?)",(uid,other["uid"],slot,secrets.token_hex(12),p["car"],math.floor(now)))
            self._log(uid,"park",now,other["alias"]);self._log(other["uid"],"visitor",now,p["alias"])
            self._bump(uid,other["uid"])
            return "停车成功，按服务器时间每整分钟计费"
        elif op in {"recall","ticket"}:
            token=data.get("token")
            need(isinstance(token,str) and len(token)==24,"无效停车凭证")
            row=self._execute("SELECT * FROM pk_parking WHERE token=? AND "+("driver=?" if op=="recall" else "host=?"),(token,uid)).fetchone()
            need(row is not None,"车辆已离开或无权操作")
            net,fine=self._settle(row,now,op)
            return f"收车成功，获得 {net} 金币" if op=="recall" else f"贴条成功，获得 {fine} 金币；车辆已离开"
        elif op=="upgrade":
            need(not self._execute("SELECT 1 FROM pk_parking WHERE driver=?",(uid,)).fetchone(),"收车后才能换车")
            car=p["car"]+1
            need(car<len(self.cars) and p["coins"]>=self.cars[car][1],"金币不足或已达最高车型")
            cost=self.cars[car][1]
            self._execute("UPDATE pk_player SET car=?,coins=coins-? WHERE uid=?",(car,cost,uid))
            self._log(uid,"upgrade",now,amount=cost)
        elif op=="expand":
            cost=expand_cost(p["spaces"])
            need(p["spaces"]<MAX_SPACES and p["coins"]>=cost,"金币不足或车位已满")
            self._execute("UPDATE pk_player SET spaces=spaces+1,coins=coins-? WHERE uid=?",(cost,uid))
            self._log(uid,"expand",now,amount=cost)
        else:raise ValueError("未知停车操作")
        self._bump(uid)
        return "操作成功"

    def stats(self,now):
        return dict(players=self._execute("SELECT count(*) FROM pk_player").fetchone()[0],
                    parked=self._execute("SELECT count(*) FROM pk_parking WHERE started>?",(math.floor(now)-self.max_seconds,)).fetchone()[0])

    def admin_view(self,now):
        stats=self.stats(now)
        return dict(text=f"同年回忆-抢车位 · 新停车 {'开放' if self._enabled() else '暂停'}\n玩家 {stats['players']} 人 · 停放 {stats['parked']} 辆\n3–12 个车位；单车每分钟收益；8 小时自动结算；贴条分走 30%。暂停不阻止收车、贴条和结算。",
                    actions=[("parking_off" if self._enabled() else "parking_on","暂停新停车" if self._enabled() else "开放新停车")])

    def admin(self,key,now):
        need(key in {"parking_off","parking_on"},"无效停车管理配置")
        self._execute("UPDATE pk_config SET enabled=? WHERE id=1",(int(key=="parking_on"),))
        return "新停车设置已保存"
