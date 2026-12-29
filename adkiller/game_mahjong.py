"""Server-authoritative, non-wagering Mahjong, explicit Sichuan/Guangdong variants."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from secrets import SystemRandom

KINDS = ("sichuan", "guangdong")
SUITS = ("万", "筒", "条")
HONORS = ("东", "南", "西", "北", "中", "发", "白")
NUMBERS = "一二三四五六七八九"
DEFAULT_GD_RULES = {
    "seven_pairs": True, "orphans": True, "discard_hu": True,
    "self_draw_points": 2, "discard_points": 1,
}


def validate_gd_rules(rules):
    """Accept only documented field names/types, return a fresh normalized dict."""
    if rules is None:
        return dict(DEFAULT_GD_RULES)
    if not isinstance(rules, dict) or set(rules) - set(DEFAULT_GD_RULES):
        raise ValueError("广东麻将规则字段无效")
    result = dict(DEFAULT_GD_RULES)
    for k, value in rules.items():
        if isinstance(DEFAULT_GD_RULES[k], bool):
            if type(value) is not bool:
                raise ValueError("广东麻将开关必须为布尔值")
        elif type(value) is not int or not 1 <= value <= 4:
            raise ValueError("广东麻将荣誉分须为1至4的整数")
        result[k] = value
    return result


def kind(tile):
    return tile // 4


def suit(tile):
    return kind(tile) // 9 if kind(tile) < 27 else 3


def tile_view(tile):
    k = kind(tile)
    label = NUMBERS[k % 9] + SUITS[k // 9] if k < 27 else HONORS[k - 27]
    return {"id": str(tile), "label": label, "suit": SUITS[k // 9] if k < 27 else "字"}


@lru_cache(maxsize=4096)
def _sets(counts, n):
    if n == 0:
        return not any(counts)
    try:
        i = next(i for i, c in enumerate(counts) if c)
    except StopIteration:
        return False
    if counts[i] >= 3:
        c = list(counts)
        c[i] -= 3
        if _sets(tuple(c), n - 1):
            return True
    if i < 27 and i % 9 <= 6 and counts[i + 1] and counts[i + 2]:
        c = list(counts)
        for j in range(i, i + 3):
            c[j] -= 1
        if _sets(tuple(c), n - 1):
            return True
    return False


def winning(tiles, meld_count=0, *, guangdong=False, seven_pairs=True, orphans=True):
    """Regular four melds + pair; seven pairs; Guangdong thirteen orphans."""
    if not 0 <= meld_count <= 4 or len(tiles) != 14 - 3 * meld_count:
        return False
    c = Counter(kind(t) for t in tiles)
    if any(not 0 <= k < 34 or v > 4 for k, v in c.items()):
        return False
    if not meld_count:
        if seven_pairs and sum(v // 2 for v in c.values()) == 7 and all(v % 2 == 0 for v in c.values()):
            return True
        if guangdong and orphans and set(c) == {0, 8, 9, 17, 18, 26, *range(27, 34)}:
            return True
    counts = [c[i] for i in range(34)]
    for i, v in c.items():
        if v >= 2:
            counts[i] -= 2
            if _sets(tuple(counts), 4 - meld_count):
                return True
            counts[i] += 2
    return False


def _player():
    return {"hand": [], "melds": [], "discards": [], "missing": None, "won": False, "score": 0}


def new_game(kind, rules=None):
    if kind not in KINDS:
        raise ValueError("未知麻将玩法")
    if kind == "sichuan" and rules is not None:
        raise ValueError("四川麻将不接受广东规则")
    gd_rules = validate_gd_rules(rules) if kind == "guangdong" else None
    wall = list(range(108 if kind == "sichuan" else 136))
    SystemRandom().shuffle(wall)
    players = [_player() for _ in range(4)]
    for _ in range(13):
        for p in players:
            p["hand"].append(wall.pop())
    state = {"kind": kind, "wall": wall, "players": players, "turn": 0,
             "dealer": 0, "phase": "dingque" if kind == "sichuan" else "discard",
             "finished": False, "result": None, "drawn": False, "last": None,
             "pending": None, "winners": []}
    if kind == "guangdong":
        state["rules"] = gd_rules
        _draw(state, 0)
    return state


def _active_after(state, seat):
    return [(seat + i) % 4 for i in range(1, 4) if not state["players"][(seat + i) % 4]["won"]]


def _finish(state, reason):
    state["finished"], state["turn"], state["phase"] = True, None, "finished"
    state["pending"] = None
    winners = list(state["winners"])
    names = "、".join(f"{i+1}号座位" for i in winners) if winners else "无人胡牌"
    scores = [p["score"] for p in state["players"]]
    state["result"] = {"reason": reason, "summary": f"{reason}｜胡牌：{names}｜荣誉分：{scores}",
                       "winners": winners, "scores": scores}


def _draw(state, seat, *, supplement=False):
    if not state["wall"]:
        _finish(state, "牌墙已空，流局结算")
        return
    state["players"][seat]["hand"].append(state["wall"].pop(0 if supplement else -1))
    state["phase"], state["turn"], state["drawn"] = "discard", seat, True
    state["pending"] = None


def _can_hu(state, seat, extra=None):
    p = state["players"][seat]
    h = p["hand"] + ([] if extra is None else [extra])
    if p["won"] or any(suit(t) == p["missing"] for t in h):
        return False
    gd = state["kind"] == "guangdong"
    rules = state.get("rules", DEFAULT_GD_RULES) if gd else DEFAULT_GD_RULES
    if gd and extra is not None and not rules["discard_hu"]:
        return False
    return winning(h, len(p["melds"]), guangdong=gd, seven_pairs=rules["seven_pairs"], orphans=rules["orphans"])


def _score_hu(state, seat, payer=None):
    players = state["players"]
    rules = state.get("rules", DEFAULT_GD_RULES) if state["kind"] == "guangdong" else DEFAULT_GD_RULES
    if payer is None:
        for i, other in enumerate(players):
            if i != seat and not other["won"]:
                players[seat]["score"] += rules["self_draw_points"]
                other["score"] -= rules["self_draw_points"]
    else:
        players[seat]["score"] += rules["discard_points"]
        players[payer]["score"] -= rules["discard_points"]
    players[seat]["won"] = True
    state["winners"].append(seat)


def _complete_hu(state, source, winners):
    for seat in winners:
        _score_hu(state, seat, None if source == seat else source)
    if state["kind"] == "guangdong" or len(state["winners"]) >= 3:
        _finish(state, "胡牌结算")
    else:
        _draw(state, _active_after(state, source)[0])


def _desc(label, action, select=None):
    r = {"label": label, "action": action}
    if select is not None:
        r["select"] = {"min": select, "max": select}
    return r


def _claim_options(state, seat, tile, source, rob=False):
    p = state["players"][seat]
    if p["won"] or seat == source:
        return []
    out = []
    if _can_hu(state, seat, tile):
        out.append(_desc("胡", {"type": "hu"}))
    if rob or p["missing"] == suit(tile):
        return out
    matching = [t for t in p["hand"] if kind(t) == kind(tile)]
    if len(matching) >= 2:
        out.append(_desc("碰", {"type": "pong"}))
    if len(matching) >= 3 and state["wall"]:
        out.append(_desc("杠", {"type": "kong"}))
    if state["kind"] == "guangdong" and seat == (source + 1) % 4 and kind(tile) < 27:
        k = kind(tile)
        for start in range(k - 2, k + 1):
            if start < 0 or start // 9 != k // 9 or start % 9 > 6:
                continue
            needed = [i for i in range(start, start + 3) if i != k]
            if all(any(kind(t) == i for t in p["hand"]) for i in needed):
                out.append(_desc("吃 " + "".join(NUMBERS[i % 9] for i in range(start, start + 3)),
                                 {"type": "chi", "start": start}))
    return out


def _open_claims(state, source, tile, *, rob=False, meld_index=None):
    # Sequential response order does not decide priority. Collect privately, then resolve.
    claimants = [i for i in _active_after(state, source) if _claim_options(state, i, tile, source, rob)]
    state["pending"] = {"source": source, "tile": tile, "rob": rob, "meld_index": meld_index,
                        "queue": claimants, "choices": []}
    if not claimants:
        _resolve(state)
    else:
        state["phase"], state["turn"], state["drawn"] = "claims", claimants[0], False


def _take(p, ks):
    selected = []
    for k in ks:
        t = next(t for t in p["hand"] if kind(t) == k)
        p["hand"].remove(t)
        selected.append(t)
    return selected


def _resolve(state):
    pending = state["pending"]
    source, tile = pending["source"], pending["tile"]
    choices = pending["choices"]
    state["pending"] = None
    winners = [i for i, a in choices if a["type"] == "hu"]
    if winners:
        if pending["rob"]:
            state["players"][source]["hand"].remove(tile)
        # Record the winning exposure; claimed tile remains public in discard history.
        if state["kind"] == "guangdong":
            winners = winners[:1]
        _complete_hu(state, source, winners)
        return
    if pending["rob"]:
        p = state["players"][source]
        p["hand"].remove(tile)
        meld = p["melds"][pending["meld_index"]]
        meld["tiles"].append(tile)
        meld["type"] = "kong"
        _draw(state, source, supplement=True)
        return
    # Kong/pong override chi. Equal priority nearest by seating order.
    for group in ({"kong", "pong"}, {"chi"}):
        chosen = next(((i, a) for i, a in choices if a["type"] in group), None)
        if chosen:
            i, a = chosen
            p = state["players"][i]
            name = a["type"]
            ks = ([kind(tile)] * (3 if name == "kong" else 2) if name != "chi"
                  else [k for k in range(a["start"], a["start"] + 3) if k != kind(tile)])
            hand_tiles = _take(p, ks)
            state["players"][source]["discards"].pop()
            p["melds"].append({"type": name, "tiles": hand_tiles + [tile], "source": source})
            if name == "kong":
                _draw(state, i, supplement=True)
            else:
                state["phase"], state["turn"], state["drawn"] = "discard", i, False
            return
    _draw(state, _active_after(state, source)[0])


def _actions(state, seat):
    if state["finished"] or seat != state["turn"]:
        return []
    p = state["players"][seat]
    if state["phase"] == "dingque":
        return [_desc("定缺" + name, {"type": "dingque", "suit": i}) for i, name in enumerate(SUITS)]
    if state["phase"] == "claims":
        pending = state["pending"]
        return _claim_options(state, seat, pending["tile"], pending["source"], pending["rob"]) + [
            _desc("过", {"type": "pass"})]
    actions = [_desc("打出选中的牌", {"type": "discard"}, 1)]
    if state["drawn"] and _can_hu(state, seat):
        actions.append(_desc("自摸胡", {"type": "hu"}))
    if state["wall"]:
        c = Counter(kind(t) for t in p["hand"] if suit(t) != p["missing"])
        if state["drawn"]:
            for k, v in sorted(c.items()):
                if v == 4:
                    actions.append(_desc("暗杠 " + tile_view(k * 4)["label"], {"type": "concealed_kong", "kind": k}))
            for j, meld in enumerate(p["melds"]):
                if meld["type"] == "pong" and c[kind(meld["tiles"][0])]:
                    actions.append(_desc("补杠 " + tile_view(meld["tiles"][0])["label"],
                                         {"type": "added_kong", "meld": j}))
    return actions


def apply(state, seat, action):
    if isinstance(seat, bool) or not isinstance(seat, int) or not 0 <= seat < 4 or not isinstance(action, dict):
        raise ValueError("操作格式错误")
    # Type-sensitive JSON equality (bool must not alias integers).
    import json
    def exact(a, b):
        return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)
    permitted = _actions(state, seat)
    if action.get("type") == "discard":
        cards = action.get("cards")
        if not any(x["action"]["type"] == "discard" for x in permitted) or set(action) != {"type", "cards"}:
            raise ValueError("不能打牌")
        p = state["players"][seat]
        if not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], str):
            raise ValueError("选择一张手牌")
        tile = next((t for t in p["hand"] if str(t) == cards[0]), None)
        if tile is None or (any(suit(t) == p["missing"] for t in p["hand"]) and suit(tile) != p["missing"]):
            raise ValueError("无此手牌或须先打缺门牌")
        p["hand"].remove(tile)
        p["discards"].append(tile)
        state["last"] = {"seat": seat, "tile": tile}
        _open_claims(state, seat, tile)
        return state
    if not any("select" not in x and exact(action, x["action"]) for x in permitted):
        raise ValueError("当前不可执行此操作")
    if state["phase"] == "dingque":
        state["players"][seat]["missing"] = action["suit"]
        if seat == 3:
            _draw(state, state["dealer"])
        else:
            state["turn"] += 1
    elif state["phase"] == "claims":
        pend = state["pending"]
        pend["choices"].append([seat, action])
        pend["queue"].pop(0)
        if pend["queue"]:
            state["turn"] = pend["queue"][0]
        else:
            _resolve(state)
    elif action["type"] == "hu":
        _complete_hu(state, seat, [seat])
    elif action["type"] == "concealed_kong":
        p = state["players"][seat]
        p["melds"].append({"type": "concealed_kong", "tiles": _take(p, [action["kind"]] * 4), "source": seat})
        _draw(state, seat, supplement=True)
    elif action["type"] == "added_kong":
        p = state["players"][seat]
        k = kind(p["melds"][action["meld"]]["tiles"][0])
        tile = next(t for t in p["hand"] if kind(t) == k)
        state["last"] = {"seat": seat, "tile": tile}
        _open_claims(state, seat, tile, rob=True, meld_index=action["meld"])
    return state


def auto(state):
    """Deterministic safe timeout: choose fewest suit, hu if available, else pass/discard."""
    if state["finished"]:
        return state
    seat = state["turn"]
    p = state["players"][seat]
    if state["phase"] == "dingque":
        action = {"type": "dingque", "suit": min(range(3), key=lambda s: sum(suit(t) == s for t in p["hand"]))}
    elif any(x["action"]["type"] == "hu" for x in _actions(state, seat)):
        action = {"type": "hu"}
    elif state["phase"] == "claims":
        action = {"type": "pass"}
    else:
        preferred = [t for t in p["hand"] if suit(t) == p["missing"]] or p["hand"]
        action = {"type": "discard", "cards": [str(max(preferred))]}
    return apply(state, seat, action)


def view(state, seat):
    if isinstance(seat, bool) or not isinstance(seat, int) or not 0 <= seat < 4:
        raise ValueError("座位错误")
    visible = []
    for i, p in enumerate(state["players"]):
        melds = []
        for m in p["melds"]:
            tiles = ([{"id": "hidden-" + str(j), "label": "🀫", "suit": "暗"} for j in range(4)]
                     if m["type"] == "concealed_kong" and i != seat else [tile_view(t) for t in m["tiles"]])
            melds.append({"type": m["type"], "tiles": tiles})
        missing = p["missing"] if i == seat or state["phase"] != "dingque" else None
        visible.append({"seat": i, "count": len(p["hand"]), "label": f"座位 {i+1}" + (" 已胡" if p["won"] else ""),
                        "score": p["score"], "melds": melds, "missing": SUITS[missing] if missing is not None else None,
                        "discards": [tile_view(t) for t in p["discards"]]})
    status = {"dingque": "定缺阶段", "discard": "出牌阶段", "claims": "响应碰杠胡/吃", "finished": "本局已结束"}[state["phase"]]
    return {"phase": state["phase"], "status": f"{status}｜余牌 {len(state['wall'])}", "turn": state["turn"],
            "finished": state["finished"], "hand": [tile_view(t) for t in sorted(state["players"][seat]["hand"])],
            "players": visible, "table": [tile_view(state["last"]["tile"])] if state["last"] else [],
            "actions": _actions(state, seat), "result": state["result"]}
