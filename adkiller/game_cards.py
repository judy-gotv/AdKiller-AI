"""Server-authoritative, free climbing-card games. JSON state, no stake or money."""
from collections import Counter
from itertools import product
from secrets import SystemRandom

KINDS = {"landlord": 3, "guandan": 4, "paodekuai": 3}
SUITS = "SHCD"
LABELS = {**{n:str(n) for n in range(2, 11)}, 11:"J",12:"Q",13:"K",14:"A",16:"小王",17:"大王"}
SYMBOLS={"S":"♠","H":"♥","C":"♣","D":"♦","J":""}


def _card(c):
    # Identifiers are immutable per physical card, including duplicate decks.
    return int(c.split(":")[1]), c.split(":")[2]


def _show(c):
    r,s = _card(c)
    return {"id":c,"label":SYMBOLS[s]+LABELS[r], "suit":s}


def _deck(kind):
    d = [f"{i}:{r}:{s}" for i in range(2 if kind=="guandan" else 1)
         for r in range(2,15) for s in SUITS]
    if kind=="paodekuai":
        d=[c for c in d if _card(c) not in {(2,"H"),(2,"D"),(2,"C"),(14,"S")}]
    else:
        d += [f"{i}:{r}:J" for i in range(2 if kind=="guandan" else 1) for r in (16,17)]
    SystemRandom().shuffle(d)
    return d


def _strength(r, kind, level):
    if r>=16:
        return r+1
    if kind=="guandan":
        if r==level: return 16
        return r
    return 15 if r==2 else r


def _sort(cards, kind, level):
    return sorted(cards,key=lambda c:(_strength(_card(c)[0],kind,level), c))


def new_game(kind):
    if kind not in KINDS: raise ValueError("未知游戏")
    s={"kind":kind,"turn":0,"finished":False,"phase":"bid" if kind=="landlord" else "play",
       "result":None,"round":0,"levels":[2,2],"score":[0]*KINDS[kind]}
    _deal(s,0,0)
    return s


def _deal(s, first, team):
    kind=s["kind"]; n=KINDS[kind]; d=_deck(kind); size={"landlord":17,"paodekuai":16,"guandan":27}[kind]
    s.update(round=s["round"]+1,level=s["levels"][team] if kind=="guandan" else 2,
             hands=[d[i*size:(i+1)*size] for i in range(n)], bottom=d[n*size:],
             table=[], pattern=None, leader=None, passes=0, order=[], turn=first,
             phase="bid" if kind=="landlord" else "play", bid=0, bidder=None, bids=0,
             landlord=None, opening=True, redeals=s.get("redeals",0),
             status="请选择叫分" if kind=="landlord" else "请选择出牌", active_team=team,result=None)
    if kind=="paodekuai":
        s["turn"]=next(i for i,h in enumerate(s["hands"]) if "0:3:S" in h)


def _seq(rs, minimum, kind):
    rs=sorted(rs)
    if len(rs)<minimum or any(r>=16 for r in rs):
        return None
    if kind=="guandan":
        # A2345 is low, otherwise natural consecutive numbers. Only guandan
        # allows sequences containing 2 (whose level status does not break order).
        if len(rs) in (2,3,5) and rs==list(range(2,len(rs)+1))+[14]: return rs[-2]
    elif 2 in rs:
        return None
    return rs[-1] if rs==list(range(rs[0],rs[-1]+1)) else None


def _patterns(rs, suits, kind, level):
    n=len(rs); counts=Counter(rs); groups=sorted(counts.values()); out=[]
    def add(tag,rank,span=1):
        out.append([tag,n,rank,span])
    guan=kind=="guandan"
    strength=lambda r:_strength(r,kind,level)
    if n==1: add("single",strength(rs[0]))
    if n==2:
        if not guan and set(rs)=={16,17}: add("rocket",0)
        if len(counts)==1: add("pair",strength(rs[0]))
    if n==3 and len(counts)==1: add("triple",strength(rs[0]))
    if len(counts)==1 and n>=4 and rs[0]<16 and (guan or n==4):
        add("bomb",strength(rs[0]))
    if guan and n==4 and counts==Counter({16:2,17:2}): add("rocket",0)
    if not guan and n==4 and groups==[1,3]:
        add("triple_single",strength(next(r for r,c in counts.items() if c==3)))
    if n==5 and groups==[2,3]:
        add("full_house",strength(next(r for r,c in counts.items() if c==3)))
    if not guan and n in (6,8) and 4 in groups:
        for r,c in counts.items():
            rem=counts.copy(); del rem[r]
            if c==4 and ((n==6 and sum(rem.values())==2) or (n==8 and sorted(rem.values())==[2,2])):
                add("four_wings",strength(r))
    if len(counts)==n and (not guan or n==5):
        top=_seq(counts,5,kind)
        if top:
            if guan and len(set(suits))==1 and suits[0] in SUITS:
                add("flush",top,n)
            else:
                add("straight",top,n)
    if all(c==2 for c in counts.values()) and (not guan or n==6):
        top=_seq(counts,3 if guan or kind=="landlord" else 2,kind)
        if top: add("pairs",top,len(counts))
    if all(c==3 for c in counts.values()) and (not guan or n==6):
        top=_seq(counts,2,kind)
        if top: add("triples",top,len(counts))
    if not guan:
        # Enumerate possible consecutive triple bodies. The wings must be
        # outside the body; in the pair variant they are distinct pairs.
        body=[r for r,c in counts.items() if c>=3 and r not in (2,16,17)]
        for width, unit, tag in ((4,1,"air_single"),(5,2,"air_pair")):
            if n%width or n//width<2: continue
            k=n//width
            for start in body:
                segment=list(range(start,start+k))
                if not all(r in body for r in segment): continue
                rem=counts.copy()
                if any(rem[r]!=3 for r in segment): continue
                for r in segment: del rem[r]
                if (unit==1 and sum(rem.values())==k and max(rem.values(),default=0)<=2) or (unit==2 and len(rem)==k and all(c==2 for c in rem.values())):
                    add(tag,segment[-1],k)
    return out


def _candidates(cards, kind, level):
    faces=[_card(c) for c in cards]
    wild=[i for i,v in enumerate(faces) if kind=="guandan" and v==(level,"H")]
    # At most two wildcards, 52^2 bounded substitutions; a wild may retain
    # its original face but never stand for a joker.
    opts=[(r,s) for r in range(2,15) for s in SUITS]
    out=set()
    for substitutions in product(opts,repeat=len(wild)):
        f=faces[:]
        for i,replacement in zip(wild,substitutions): f[i]=replacement
        for p in _patterns([r for r,s in f],[s for r,s in f],kind,level):
            out.add(tuple(p))
    return [list(p) for p in sorted(out)]


def _tier(p, kind):
    if p[0]=="rocket": return 100
    if p[0]=="bomb": return p[1]*2 if kind=="guandan" else 2
    if p[0]=="flush": return 11
    return 0


def _beats(p, q, kind):
    if q is None: return True
    a,b=_tier(p,kind),_tier(q,kind)
    if a!=b: return a>b
    return p[0]==q[0] and p[1]==q[1] and p[3]==q[3] and p[2]>q[2]


def _next(s, after):
    n=len(s["hands"])
    return next((i for j in range(1,n+1) if (i:=(after+j)%n) not in s["order"]), None)


def _finish(s, seat):
    kind=s["kind"]
    s["order"].append(seat)
    if kind!="guandan":
        winners=[seat] if kind=="paodekuai" or seat==s["landlord"] else [i for i in range(3) if i!=s["landlord"]]
        for i in winners: s["score"][i]+=1
        s.update(finished=True,turn=None,phase="finished",result={"winners":winners,"first":seat,"score":s["score"][:],"summary":("地主获胜" if seat==s["landlord"] else "农民获胜") if kind=="landlord" else f"玩家{seat+1}获胜"},status="对局结束")
        return
    if len(s["order"])<3: return
    last=next(i for i in range(4) if i not in s["order"])
    order=s["order"]+[last]; first=order[0]; team=first%2; partner=(first+2)%4
    promotion=4-order.index(partner)
    old=s["levels"][team]
    for i in (team,team+2): s["score"][i]+=promotion
    s["levels"][team]=min(14,old+promotion)
    # A team's A-level round must win first and not have last-place partner.
    s["result"]={"order":order,"winning_team":team,"promotion":promotion,"levels":s["levels"][:],"score":s["score"][:],"summary":f"队伍{team+1}首胜，升{promotion}级"}
    if old==14 and promotion>=2:
        s["result"]["winners"]=[team,team+2]
        s["result"]["summary"]=f"队伍{team+1}通过A级，获胜"
        s.update(finished=True,turn=None,phase="finished",status="A级过关，对局结束")
    else:
        # Bounded match length prevents perpetual stalled A-level games.
        if s["round"]>=60:
            s["result"]["winners"]=[]
            s["result"]["summary"]="达到60局上限，本场平局"
            s.update(finished=True,turn=None,phase="finished",status="达到60局上限，友谊赛结束")
        else:
            s.update(phase="next_round",turn=first,status="本局完成，等待下一局")


def _reset_trick(s):
    leader=s["leader"]
    # In Guandan exhausted winner's partner receives the lead, if still active.
    if leader in s["order"]:
        partner=(leader+2)%4
        leader=partner if partner not in s["order"] else _next(s,leader)
    s.update(pattern=None,table=[],passes=0,turn=leader,status="新一轮出牌")


def apply(s, seat, action):
    if type(seat) is not int or s["finished"] or seat!=s["turn"] or not isinstance(action,dict):
        raise ValueError("未轮到你操作")
    typ=action.get("type")
    kind=s["kind"]
    if s["phase"]=="next_round":
        if typ!="continue": raise ValueError("等待开始下一局")
        _deal(s,seat,seat%2)
        return s
    if s["phase"]=="bid":
        points=action.get("value")
        if typ!="bid" or type(points) is not int or points not in (0,1,2,3) or points and points<=s["bid"]:
            raise ValueError("叫分必须高于当前叫分或不叫")
        if points: s.update(bid=points,bidder=seat)
        s["bids"]+=1
        if points==3 or s["bids"]==3:
            if s["bidder"] is None:
                # All pass: redeal with next opener, never force a real player's bid.
                s["redeals"]+=1
                if s["redeals"]>=10:
                    s.update(finished=True,turn=None,phase="finished",result={"winners":[],"reason":"连续流局","summary":"连续流局，本场平局"},status="流局结束")
                else: _deal(s,(seat+1)%3,0)
            else:
                landlord=s["bidder"]; s["hands"][landlord].extend(s["bottom"])
                s.update(phase="play",turn=landlord,landlord=landlord,status="地主已确定")
        else:
            s.update(turn=(seat+1)%3,status="继续叫分")
        return s
    if s["phase"]!="play": raise ValueError("当前不是出牌阶段")
    if typ=="pass":
        if s["pattern"] is None: raise ValueError("领出不能过牌")
        s["passes"]+=1
        active=len(s["hands"])-len(s["order"])
        needed=active-(s["leader"] not in s["order"])
        if s["passes"]>=needed: _reset_trick(s)
        else: s.update(turn=_next(s,seat),status="玩家过牌")
        return s
    cards=action.get("cards")
    if typ!="play" or not isinstance(cards,list) or not cards or len(cards)>len(s["hands"][seat]) or any(not isinstance(c,str) for c in cards) or len(set(cards))!=len(cards) or not set(cards)<=set(s["hands"][seat]):
        raise ValueError("请选择自己的有效手牌")
    if kind=="paodekuai" and s["opening"] and "0:3:S" not in cards:
        raise ValueError("首手必须包含黑桃3")
    choices=[p for p in _candidates(cards,kind,s["level"]) if _beats(p,s["pattern"],kind)]
    if not choices: raise ValueError("牌型无效或未压过上一手")
    # Prefer ordinary weakest legal interpretation; when leading a wild card
    # combination, choose a natural interpretation if legal, then lowest tier.
    faces=[_card(c) for c in cards]
    natural=_patterns([r for r,t in faces],[t for r,t in faces],kind,s["level"])
    natural=[x for x in natural if x in choices]
    pattern=min(natural or choices,key=lambda p:(_tier(p,kind),p[2],p[0]))
    for c in cards: s["hands"][seat].remove(c)
    s.update(table=cards[:],pattern=pattern,leader=seat,passes=0,opening=False,status="玩家已出牌")
    if not s["hands"][seat]:
        _finish(s,seat)
    if s["phase"]=="play":
        s["turn"]=_next(s,seat)
    return s


def auto(s):
    if s["finished"]: return s
    seat=s["turn"]
    if s["phase"]=="next_round": return apply(s,seat,{"type":"continue"})
    if s["phase"]=="bid": return apply(s,seat,{"type":"bid","value":1 if s["bid"]==0 else 0})
    if s["pattern"] is not None: return apply(s,seat,{"type":"pass"})
    # Deterministic legal timeout, no strategy claim. Leads a single, passes
    # when following; opening PDK explicitly selects spade 3.
    card="0:3:S" if s["kind"]=="paodekuai" and s["opening"] else _sort(s["hands"][seat],s["kind"],s["level"])[0]
    return apply(s,seat,{"type":"play","cards":[card]})


def view(s,seat):
    if type(seat) is not int or not 0<=seat<len(s["hands"]): raise ValueError("无效座位")
    kind=s["kind"]; actions=[]
    if s["turn"]==seat:
        if s["phase"]=="bid":
            actions=[{"label":"不叫" if not p else f"叫{p}分","action":{"type":"bid","value":p}} for p in (0,1,2,3) if not p or p>s["bid"]]
        elif s["phase"]=="play":
            actions=[{"label":"出牌","action":{"type":"play"},"select":{"min":1,"max":len(s["hands"][seat])}}]
            if s["pattern"] is not None: actions.append({"label":"过牌","action":{"type":"pass"}})
        elif s["phase"]=="next_round":
            actions=[{"label":"下一局","action":{"type":"continue"}}]
    players=[]
    for i,h in enumerate(s["hands"]):
        label=(("地主" if i==s["landlord"] else "农民") if s["landlord"] is not None else "待叫分") if kind=="landlord" else (f"队伍{i%2+1}" if kind=="guandan" else f"玩家{i+1}")
        if i in s["order"]: label+=f" · 第{s['order'].index(i)+1}名"
        players.append({"seat":i,"count":len(h),"label":label,"score":s["score"][i]})
    # Copy all mutable structures. No private hands, undealt bottom, seed, or
    # other players' physical card IDs are disclosed.
    import copy
    status=s["status"]
    if kind=="guandan":
        status+=f" · 第{s['round']}局 · 当前级牌 {LABELS[s['level']]}"
    if kind=="landlord":
        if s["phase"]=="bid": status+=f" · 当前 {s['bid']} 分"
        elif s["landlord"] is not None: status+=" · 底牌 "+" ".join(_show(c)["label"] for c in s["bottom"])
    return {"phase":s["phase"],"status":status,"turn":s["turn"],"finished":s["finished"],"hand":[_show(c) for c in _sort(s["hands"][seat],kind,s["level"])],"players":players,"table":[_show(c) for c in s["table"]],"actions":actions,"result":copy.deepcopy(s["result"])}
