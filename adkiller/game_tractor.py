"""Free two-deck 升级 game, server-side rules; see docs/rules-tractor.md."""
from __future__ import annotations

from collections import Counter
from itertools import combinations
from random import SystemRandom

SUITS = ("S", "H", "C", "D")
SYMBOL = dict(zip(SUITS, "♠♥♣♦"))
RANKS = ("2","3","4","5","6","7","8","9","10","J","Q","K","A")
TRUMP = "T"


def _deck():
    return [f"{s}{r}-{i}" for i in range(2) for s in SUITS for r in RANKS] + [
        f"J{j}-{i}" for i in range(2) for j in ("L","H")]


def _face(card):
    return card.split("-")[0]


def _effective(state, card):
    face = _face(card)
    if face in ("JL", "JH") or face[1:] == state["level"] or face[0] == state["trump"]:
        return TRUMP
    return face[0]


def _strength(state, card):
    face = _face(card)
    ordinary = tuple(r for r in RANKS if r != state["level"])
    if face == "JH":
        return len(ordinary)+(2 if state["trump"]=="NT" else 3)
    if face == "JL":
        return len(ordinary)+(1 if state["trump"]=="NT" else 2)
    if face[1:] == state["level"]:
        return len(ordinary)+(face[0] == state["trump"])
    return ordinary.index(face[1:])


def _pairfaces(cards):
    by_face = {}
    for card in cards:
        by_face.setdefault(_face(card), []).append(card)
    return [group for group in by_face.values() if len(group) == 2]


def _longest_run(state, pairs):
    ranks = sorted({_strength(state, group[0]) for group in pairs})
    longest = run = 0
    prev = -2
    for rank in ranks:
        run = run+1 if prev+1 == rank else 1
        longest = max(longest, run)
        prev = rank
    return longest


def _shape(state, cards):
    """Return legal lead shape, or None for mixed or unsupported throw."""
    if not cards or len({_effective(state,c) for c in cards}) != 1:
        return None
    if len(cards) == 1:
        return "single"
    pairs = _pairfaces(cards)
    if len(cards) != 2*len(pairs):
        return None
    if len(pairs) == 1:
        return "pair"
    if _longest_run(state, pairs) == len(pairs):
        return "tractor"
    return None


def _obligation(state, suited, n, shape):
    """Select strongest required structure for a follow (not highest cards)."""
    pairs = _pairfaces(suited)
    wanted = min(n//2, len(pairs))
    if shape == "single" or wanted == 0:
        return (0,0), []
    best = (-1,-1)
    chosen = []
    # At most 12 disjoint pairs per 25-card hand. Only pair subsets matter.
    for group in combinations(pairs, wanted):
        score = (wanted, _longest_run(state, group) if shape == "tractor" else 0)
        if score > best:
            best = score
            chosen = [c for p in group for c in p]
    return best, chosen


def _selected(state, seat, action, size=None):
    cards = action.get("cards")
    if not isinstance(cards,list) or not cards or not all(isinstance(c,str) for c in cards):
        raise ValueError("请选择手牌")
    if len(set(cards)) != len(cards) or not set(cards).issubset(state["hands"][seat]):
        raise ValueError("手牌不存在或重复")
    if size is not None and len(cards) != size:
        raise ValueError(f"需要选择 {size} 张")
    return cards


def new_game(kind):
    if kind != "tractor":
        raise ValueError("未知游戏")
    deck = _deck()
    SystemRandom().shuffle(deck)
    return {"kind":kind,"turn":0,"finished":False,"phase":"bid","result":None,
            "level":"2","trump":None,"dealer":None,"bids":0,
            "hands":[deck[i*25:(i+1)*25] for i in range(4)],
            "kitty":deck[100:],"trick":[],"last_trick":[],"points":[0,0],
            "kitty_bonus":0,"round":0,"history":[]}


def _callable(state, seat):
    faces=Counter(_face(c) for c in state["hands"][seat])
    result = [s for s in SUITS if faces[s+state["level"]]]
    if faces["JL"]==2 or faces["JH"]==2:
        result.append("NT")
    return result


def _start_kitty(state, seat, trump):
    state["dealer"]=seat
    state["trump"]=trump
    state["phase"]="bury"
    state["turn"]=seat
    state["hands"][seat].extend(state["kitty"])
    state["kitty"]=[]


def _validate_follow(state, hand, cards):
    lead=state["trick"][0]["cards"]
    n=len(lead)
    if len(cards)!=n:
        raise ValueError("跟牌张数必须与领牌一致")
    suit=_effective(state, lead[0])
    suited=[c for c in hand if _effective(state,c)==suit]
    followed=[c for c in cards if _effective(state,c)==suit]
    if len(followed)!=min(n,len(suited)):
        raise ValueError("必须优先跟足领牌花色（主牌为同一花色）")
    if len(suited)>=n:
        shape=_shape(state,lead)
        required,_=_obligation(state,suited,n,shape)
        pairs=_pairfaces(followed)
        actual=(len(pairs),_longest_run(state,pairs) if shape=="tractor" else 0)
        if shape!="single" and actual<required:
            raise ValueError("有对子或拖拉机必须尽量按牌型跟牌")


def _winner(state):
    lead=state["trick"][0]
    suit=_effective(state,lead["cards"][0])
    shape=_shape(state,lead["cards"])
    winner=lead["seat"]
    best=(int(suit==TRUMP),max(_strength(state,c) for c in lead["cards"]))
    for p in state["trick"][1:]:
        cards=p["cards"]
        if _shape(state,cards)!=shape:
            continue
        effective=_effective(state,cards[0])
        if effective not in (suit,TRUMP):
            continue
        candidate=(int(effective==TRUMP),max(_strength(state,c) for c in cards))
        if candidate>best:
            best=candidate
            winner=p["seat"]
    return winner


def _points(cards):
    values={"5":5,"10":10,"K":10}
    return sum(values.get(_face(c)[1:],0) for c in cards)


def _finish(state,winner):
    defenders=1-state["dealer"]%2
    if winner%2==defenders:
        factor=2**len(state["last_trick"][0]["cards"])
        state["kitty_bonus"]=factor*_points(state["kitty"])
        state["points"][defenders]+=state["kitty_bonus"]
    points=state["points"][defenders]
    if points==0:
        winning=1-defenders; levels=3
    elif points<40:
        winning=1-defenders; levels=2
    elif points<80:
        winning=1-defenders; levels=1
    else:
        winning=defenders; levels=1+(points-80)//40
    idx=min(len(RANKS)-1,RANKS.index(state["level"])+levels)
    summary=f"{winning+1}队获胜，升级{levels}级；下一级 {RANKS[idx]}（本桌单局）"
    state["result"]={"winner_team":winning,"winners":[i for i in range(4) if i%2==winning],"summary":summary,"defender_points":points,
                    "team_points":list(state["points"]),"level_up":levels,
                    "next_level":RANKS[idx],"kitty_bonus":state["kitty_bonus"],
                    "text":summary}
    state["turn"]=None
    state["phase"]="done"
    state["finished"]=True


def apply(state,seat,action):
    if not isinstance(action,dict) or not isinstance(seat,int) or isinstance(seat,bool) or not 0<=seat<4:
        raise ValueError("无效操作")
    if state["finished"] or seat!=state["turn"]:
        raise ValueError("当前不能行动")
    kind=action.get("type")
    phase=state["phase"]
    if phase=="bid":
        if kind=="call":
            trump=action.get("suit")
            if trump not in _callable(state,seat):
                raise ValueError("没有可亮主的牌")
            _start_kitty(state,seat,trump)
        elif kind=="pass":
            state["bids"]+=1
            if state["bids"]==4:
                _start_kitty(state,0,"NT")
            else:
                state["turn"]=(seat+1)%4
        else:
            raise ValueError("当前应叫主或过")
    elif phase=="bury":
        if kind!="bury":
            raise ValueError("当前应扣底")
        cards=_selected(state,seat,action,8)
        state["kitty"]=list(cards)
        state["hands"][seat]=[c for c in state["hands"][seat] if c not in cards]
        state["phase"]="play"
    elif phase=="play":
        if kind!="play":
            raise ValueError("当前应出牌")
        cards=_selected(state,seat,action)
        if state["trick"]:
            _validate_follow(state,state["hands"][seat],cards)
        elif _shape(state,cards) is None:
            raise ValueError("领牌只支持同花色单张、对子、连续对子拖拉机")
        state["hands"][seat]=[c for c in state["hands"][seat] if c not in cards]
        state["trick"].append({"seat":seat,"cards":list(cards)})
        if len(state["trick"])==4:
            winner=_winner(state)
            pts=sum(_points(p["cards"]) for p in state["trick"])
            state["points"][winner%2]+=pts
            state["last_trick"]=state["trick"]
            state["trick"]=[]
            state["round"]+=1
            state["history"].append({"winner":winner,"points":pts})
            state["turn"]=winner
            if not any(state["hands"]):
                _finish(state,winner)
        else:
            state["turn"]=(seat+1)%4
    else:
        raise ValueError("未知阶段")
    return state


def auto(state):
    """Timeout policy is deterministic, legal, and uses actor's hand only."""
    if state["finished"]:
        return state
    seat=state["turn"]
    phase=state["phase"]
    hand=state["hands"][seat]
    if phase=="bid":
        calls=_callable(state,seat)
        action={"type":"call","suit":calls[0]} if calls else {"type":"pass"}
    elif phase=="bury":
        ordered=sorted(hand,key=lambda c:(_effective(state,c)==TRUMP,_points([c]),_strength(state,c),c))
        action={"type":"bury","cards":ordered[:8]}
    elif phase=="play":
        key=lambda c: (_effective(state,c)==TRUMP,_strength(state,c),c)
        if not state["trick"]:
            cards=[min(hand,key=key)]
        else:
            lead=state["trick"][0]["cards"]
            n=len(lead)
            suit=_effective(state,lead[0])
            suited=sorted([c for c in hand if _effective(state,c)==suit],key=key)
            if len(suited)<n:
                cards=suited+sorted([c for c in hand if c not in suited],key=key)[:n-len(suited)]
            else:
                _,chosen=_obligation(state,suited,n,_shape(state,lead))
                cards=chosen+[c for c in suited if c not in chosen][:n-len(chosen)]
        action={"type":"play","cards":cards}
    else:
        raise ValueError("未知阶段")
    return apply(state,seat,action)


def _display(card):
    face=_face(card)
    if face=="JH": return {"id":card,"label":"大王","suit":"joker"}
    if face=="JL": return {"id":card,"label":"小王","suit":"joker"}
    return {"id":card,"label":SYMBOL[face[0]]+face[1:],"suit":face[0]}


def view(state,seat):
    if not isinstance(seat,int) or isinstance(seat,bool) or not 0<=seat<4:
        raise ValueError("无效座位")
    phase=state["phase"]
    actions=[]
    if state["turn"]==seat and not state["finished"]:
        if phase=="bid":
            actions=[{"label":"叫"+SYMBOL.get(s,"无主"),"action":{"type":"call","suit":s}} for s in _callable(state,seat)]
            actions.append({"label":"过","action":{"type":"pass"}})
        elif phase=="bury":
            actions=[{"label":"扣底8张","action":{"type":"bury"},"select":{"min":8,"max":8}}]
        elif phase=="play":
            n=len(state["trick"][0]["cards"]) if state["trick"] else None
            actions=[{"label":"出牌","action":{"type":"play"},"select":{"min":n or 1,"max":n or len(state["hands"][seat])}}]
    trump=state["trump"]
    statuses={"bid":"叫主：持级牌可亮其花色，持相同双王可叫无主；首个叫主者坐庄",
              "bury":"庄家扣底8张","play":"领牌、跟牌；同花色对子/拖拉机必须尽量跟牌",
              "done":"本局结束"}
    table=[]
    for p in (state["trick"] or state["last_trick"]):
        for c in p["cards"]:
            table.append({**_display(c),"seat":p["seat"]})
    return {"phase":phase,"status":statuses[phase]+f"｜级牌 {state['level']}｜主花色 {SYMBOL.get(trump,'无主' if trump=='NT' else '未定')}",
            "turn":state["turn"],"finished":state["finished"],
            "hand":[_display(c) for c in sorted(state["hands"][seat],key=lambda c:(_effective(state,c)==TRUMP,_effective(state,c),_strength(state,c),c))],
            "players":[{"seat":i,"count":len(h),"score":state["points"][i%2],
                        "label":f"{i+1}号·{i%2+1}队"+("·庄家" if i==state["dealer"] else "")}
                       for i,h in enumerate(state["hands"])],
            "table":table,"actions":actions,"result":state["result"]}
