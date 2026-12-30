"""Free, server-authoritative city Xiangqi voting matches, shared by admitted groups."""
from __future__ import annotations

from functools import lru_cache

CITIES = (
    ("beijing", "北京"), ("shanghai", "上海"), ("guangzhou", "广州"),
    ("shenzhen", "深圳"), ("chengdu", "成都"), ("chongqing", "重庆"),
    ("hangzhou", "杭州"), ("wuhan", "武汉"), ("xian", "西安"), ("nanjing", "南京"),
)
CITY_NAMES = dict(CITIES)
N_CITY = len(CITIES)
ROUNDS = N_CITY - 1
SECONDS = (30, 60, 120, 300, 600, 1800)
MAX_PLY = 120
MAX_MEMBERS = 200_000
INITIAL_BOARD = (
    "rheakaehr"
    "........."
    ".c.....c."
    "p.p.p.p.p"
    "........."
    "........."
    "P.P.P.P.P"
    ".C.....C."
    "........."
    "RHEAKAEHR"
)


def _valid_square(x):
    return type(x) is int and 0 <= x < 90


def _side(piece):
    return "r" if piece.isupper() else "b"


def _other(side):
    return "b" if side == "r" else "r"


def _palace(side, x, y):
    return 3 <= x <= 5 and (7 <= y <= 9 if side == "r" else 0 <= y <= 2)


def _home(side, y):
    return y >= 5 if side == "r" else y <= 4


def _between(board, src, dst):
    """Number of pieces strictly between two aligned intersections."""
    sx, sy = src % 9, src // 9
    dx, dy = dst % 9, dst // 9
    if sx != dx and sy != dy:
        return -1
    if src == dst:
        return -1
    step = (1 if dst > src else -1) * (9 if sx == dx else 1)
    return sum(board[i] != "." for i in range(src + step, dst, step))


def pseudo_legal(board, src, dst):
    """Movement/path validity, including flying generals for attack detection."""
    if not _valid_square(src) or not _valid_square(dst) or src == dst:
        return False
    piece, target = board[src], board[dst]
    if piece == "." or (target != "." and _side(piece) == _side(target)):
        return False
    side, role = _side(piece), piece.upper()
    sx, sy = src % 9, src // 9
    tx, ty = dst % 9, dst // 9
    dx, dy = tx - sx, ty - sy
    ax, ay = abs(dx), abs(dy)
    if role == "K":
        if target.upper() == "K" and sx == tx and _between(board, src, dst) == 0:
            return True
        return ax + ay == 1 and _palace(side, tx, ty)
    if role == "A":
        return ax == ay == 1 and _palace(side, tx, ty)
    if role == "E":
        return (ax == ay == 2 and _home(side, ty)
                and board[(sy + dy // 2) * 9 + sx + dx // 2] == ".")
    if role == "H":
        if (ax, ay) == (2, 1):
            return board[sy * 9 + sx + dx // 2] == "."
        if (ax, ay) == (1, 2):
            return board[(sy + dy // 2) * 9 + sx] == "."
        return False
    if role == "R":
        return _between(board, src, dst) == 0
    if role == "C":
        return _between(board, src, dst) == (0 if target == "." else 1)
    if role == "P":
        forward = -1 if side == "r" else 1
        return (dx == 0 and dy == forward
                or not _home(side, sy) and dy == 0 and ax == 1)
    return False


def apply_move(board, src, dst):
    result = list(board)
    result[dst], result[src] = result[src], "."
    return "".join(result)


def in_check(board, side):
    king = "K" if side == "r" else "k"
    pos = board.find(king)
    if pos < 0:
        return True
    return any(
        piece != "." and _side(piece) != side and pseudo_legal(board, src, pos)
        for src, piece in enumerate(board)
    )


def legal_move(board, side, src, dst):
    if not _valid_square(src) or not _valid_square(dst):
        return False
    if board[src] == "." or _side(board[src]) != side:
        return False
    # A legal game terminates at mate (or stalemate); no physical king capture.
    if board[dst].upper() == "K" or not pseudo_legal(board, src, dst):
        return False
    return not in_check(apply_move(board, src, dst), side)


@lru_cache(maxsize=256)
def legal_moves(board, side):
    return tuple((src, dst) for src, piece in enumerate(board)
            if piece != "." and _side(piece) == side
            for dst in range(90) if legal_move(board, side, src, dst))


def round_pairs(round_no):
    """One match per city per round, nine distinct opponents per season.

    Cyclic orientation makes each city red four or five times per season.
    """
    if type(round_no) is not int or not 1 <= round_no <= ROUNDS:
        raise ValueError("无效轮次")
    ring = list(range(N_CITY))
    for _ in range(round_no - 1):
        ring = [ring[0], ring[-1], *ring[1:-1]]
    pairs = []
    for ix in range(N_CITY // 2):
        a, b = ring[ix], ring[-ix - 1]
        d = (b - a) % N_CITY
        if d > N_CITY // 2 or (d == N_CITY // 2 and a > b):
            a, b = b, a
        pairs.append((CITIES[a][0], CITIES[b][0]))
    return pairs


class ChessWorld:
    """Global city season, with each ballot scoped to one active match and ply.

    The host service owns the transaction and authenticates group membership.
    No user identities or individual ballots are returned to other players.
    """
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS ff_chess_vote(uid INTEGER NOT NULL,match_id INTEGER NOT NULL,city TEXT NOT NULL,PRIMARY KEY(uid,match_id));
        CREATE TABLE IF NOT EXISTS wc_config(
            id INTEGER PRIMARY KEY CHECK(id=1), season INTEGER NOT NULL,
            round_no INTEGER NOT NULL, seconds INTEGER NOT NULL,
            member_count INTEGER NOT NULL DEFAULT 0);
        INSERT OR IGNORE INTO wc_config VALUES(1,1,0,120,0);
        CREATE TABLE IF NOT EXISTS wc_members(
            season INTEGER NOT NULL, uid INTEGER NOT NULL, city TEXT NOT NULL,
            PRIMARY KEY(season,uid));
        CREATE TABLE IF NOT EXISTS wc_matches(
            id INTEGER PRIMARY KEY AUTOINCREMENT, season INTEGER NOT NULL,
            round_no INTEGER NOT NULL, pair_no INTEGER NOT NULL,
            red TEXT NOT NULL, black TEXT NOT NULL, board TEXT NOT NULL,
            turn TEXT NOT NULL, ply INTEGER NOT NULL, deadline REAL NOT NULL,
            seconds INTEGER NOT NULL, state TEXT NOT NULL,
            winner TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
            last_src INTEGER, last_dst INTEGER, last_votes INTEGER NOT NULL DEFAULT 0,
            last_total INTEGER NOT NULL DEFAULT 0, empty_streak INTEGER NOT NULL DEFAULT 0,
            UNIQUE(season,round_no,pair_no));
        CREATE INDEX IF NOT EXISTS wc_active ON wc_matches(state,deadline);
        CREATE TABLE IF NOT EXISTS wc_votes(
            match_id INTEGER NOT NULL, ply INTEGER NOT NULL, uid INTEGER NOT NULL,
            src INTEGER NOT NULL, dst INTEGER NOT NULL,
            PRIMARY KEY(match_id,ply,uid));
        CREATE TABLE IF NOT EXISTS wc_tallies(
            match_id INTEGER NOT NULL, ply INTEGER NOT NULL, src INTEGER NOT NULL,
            dst INTEGER NOT NULL, votes INTEGER NOT NULL,
            PRIMARY KEY(match_id,ply,src,dst));
        CREATE INDEX IF NOT EXISTS wc_tally_order ON wc_tallies(match_id,ply,votes DESC,src,dst);
        CREATE TABLE IF NOT EXISTS wc_positions(
            match_id INTEGER NOT NULL, position TEXT NOT NULL, seen INTEGER NOT NULL,
            PRIMARY KEY(match_id,position));
        """)

    def _config(self):
        return self.conn.execute("SELECT * FROM wc_config WHERE id=1").fetchone()

    def _city(self, uid, season):
        row = self.conn.execute("SELECT city FROM wc_members WHERE season=? AND uid=?",
                                (season, uid)).fetchone()
        return row["city"] if row else ""

    def _active_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM wc_matches WHERE state='active'").fetchone()[0]

    def _match(self, match_id):
        return self.conn.execute("SELECT * FROM wc_matches WHERE id=?", (match_id,)).fetchone()

    def _top(self, row, limit=8):
        return self.conn.execute(
            """SELECT src,dst,votes FROM wc_tallies
               WHERE match_id=? AND ply=?
               ORDER BY votes DESC,src ASC,dst ASC LIMIT ?""",
            (row["id"], row["ply"], limit)).fetchall()

    def _total(self, row):
        return self.conn.execute(
            "SELECT COALESCE(SUM(votes),0) FROM wc_tallies WHERE match_id=? AND ply=?",
            (row["id"], row["ply"])).fetchone()[0]

    def _finish(self, row, winner, reason):
        self.conn.execute(
            "UPDATE wc_matches SET state='finished',winner=?,reason=?,deadline=0 WHERE id=?",
            (winner, reason, row["id"]))
        self.conn.execute("DELETE FROM wc_votes WHERE match_id=?", (row["id"],))
        self.conn.execute("DELETE FROM wc_tallies WHERE match_id=?", (row["id"],))
        self.conn.execute("DELETE FROM wc_positions WHERE match_id=?", (row["id"],))

    def tick(self, now):
        """Resolve at most one expired move per active city pair; no offline burst."""
        expired = self.conn.execute(
            """SELECT * FROM wc_matches WHERE state='active' AND deadline<=?
               ORDER BY id LIMIT ?""", (now, N_CITY // 2)).fetchall()
        for row in expired:
            board, side = row["board"], row["turn"]
            legal = legal_moves(board, side)
            if not legal:
                self._finish(row, row["black"] if side == "r" else row["red"],
                             "将死" if in_check(board, side) else "困毙")
                continue
            top = self._top(row, 1)
            total = self._total(row)
            if top:
                src, dst, count = top[0]["src"], top[0]["dst"], top[0]["votes"]
                if (src, dst) not in legal:
                    raise ValueError("票据与棋局不一致")
                empty_streak = 0
            else:
                src, dst = legal[0]
                count = 0
                empty_streak = row["empty_streak"] + 1
            board = apply_move(board, src, dst)
            side = _other(side)
            ply = row["ply"] + 1
            self.conn.execute(
                """UPDATE wc_matches SET board=?,turn=?,ply=?,deadline=?,
                   last_src=?,last_dst=?,last_votes=?,last_total=?,empty_streak=? WHERE id=?""",
                (board, side, ply, now + row["seconds"], src, dst, count, total,
                 empty_streak, row["id"]))
            self.conn.execute("DELETE FROM wc_votes WHERE match_id=?", (row["id"],))
            self.conn.execute("DELETE FROM wc_tallies WHERE match_id=?", (row["id"],))
            pos = board + ":" + side
            self.conn.execute(
                """INSERT INTO wc_positions VALUES(?,?,1)
                   ON CONFLICT(match_id,position) DO UPDATE SET seen=seen+1""",
                (row["id"], pos))
            seen = self.conn.execute(
                "SELECT seen FROM wc_positions WHERE match_id=? AND position=?",
                (row["id"], pos)).fetchone()[0]
            if not legal_moves(board, side):
                self._finish(row, row["black"] if side == "r" else row["red"],
                             "将死" if in_check(board, side) else "困毙")
            elif empty_streak >= 2:
                self._finish(row, "", "连续双方无票")
            elif seen >= 3:
                self._finish(row, "", "三次重复局面")
            elif ply >= MAX_PLY:
                self._finish(row, "", "120 半回合和棋")

    def _rankings(self, season):
        stats = {key: [0, 0, 0] for key, _ in CITIES}  # W/D/L
        for row in self.conn.execute(
                "SELECT red,black,winner FROM wc_matches WHERE season=? AND state='finished'",
                (season,)):
            red, black, winner = row["red"], row["black"], row["winner"]
            if not winner:
                stats[red][1] += 1
                stats[black][1] += 1
            else:
                loser = black if winner == red else red
                stats[winner][0] += 1
                stats[loser][2] += 1
        result = [{"city": key, "label": CITY_NAMES[key], "wins": w, "draws": d,
                   "losses": l, "honor": w * 3 + d}
                  for key, (w, d, l) in stats.items()]
        result.sort(key=lambda v: (-v["honor"], -v["wins"], v["city"]))
        return result

    def view(self, uid: int, now: float) -> dict:
        self.tick(now)
        config = self._config()
        season, round_no = config["season"], config["round_no"]
        city = self._city(uid, season)
        boards = []
        for row in self.conn.execute(
                "SELECT * FROM wc_matches WHERE season=? AND round_no=? ORDER BY pair_no",
                (season, round_no)):
            active = row["state"] == "active"
            turn_city = row["red"] if row["turn"] == "r" else row["black"]
            eligible = bool(active and city == turn_city and now < row["deadline"])
            personal = (self.conn.execute(
                "SELECT src,dst FROM wc_votes WHERE match_id=? AND ply=? AND uid=?",
                (row["id"], row["ply"], uid)).fetchone() if eligible else None)
            top = [[a["src"], a["dst"], a["votes"]] for a in self._top(row)] if active else []
            boards.append({
                "id": row["id"], "red": row["red"], "black": row["black"],
                "board": row["board"], "turn": row["turn"], "turn_city": turn_city,
                "ply": row["ply"], "deadline": round(row["deadline"], 3),
                "state": row["state"], "winner": row["winner"], "reason": row["reason"],
                "last_move": ([row["last_src"], row["last_dst"]]
                              if row["last_src"] is not None else None),
                "last_votes": row["last_votes"], "last_total": row["last_total"],
                "can_vote": eligible, "check": in_check(row["board"], row["turn"]),
                "legal": [list(m) for m in legal_moves(row["board"], row["turn"])] if eligible else [],
                "my_vote": [personal["src"], personal["dst"]] if personal else None,
                "top": top, "total": self._total(row) if active else 0,
            })
        return {
            "season": season, "round": round_no, "rounds": ROUNDS, "seconds": config["seconds"],
            "city": city, "cities": [{"id": key, "label": label} for key, label in CITIES],
            "boards": boards, "rankings": self._rankings(season),
        }

    def action(self, uid: int, data: dict, now: float) -> str:
        if type(uid) is not int or uid <= 0 or not isinstance(data, dict):
            raise ValueError("无效操作")
        op = data.get("op")
        config = self._config()
        season = config["season"]
        city = self._city(uid, season)
        if op == "choose":
            if type(data.get("season")) is not int or data["season"] != season:
                raise ValueError("赛季已经更新，请刷新后重新选择城市")
            choice = data.get("city")
            if not isinstance(choice, str) or choice not in CITY_NAMES:
                raise ValueError("请选择列表中的城市")
            if city:
                if choice != city:
                    raise ValueError("本赛季已经锁定城市，下赛季可重新选择")
                return "已加入此城市"
            if config["member_count"] >= MAX_MEMBERS:
                raise ValueError("本赛季玩家名额已满")
            self.conn.execute("INSERT INTO wc_members VALUES(?,?,?)", (season, uid, choice))
            self.conn.execute("UPDATE wc_config SET member_count=member_count+1 WHERE id=1")
            return f"已加入{CITY_NAMES[choice]}，本赛季城市已锁定"
        if op != "vote":
            raise ValueError("未知象棋操作")
        mid, ply, src, dst = (data.get(k) for k in ("match_id", "ply", "src", "dst"))
        if (type(mid) is not int or not 1 <= mid < 2**63 or type(ply) is not int
                or not 0 <= ply < MAX_PLY or not _valid_square(src) or not _valid_square(dst)):
            raise ValueError("无效回合或落点")
        row = self._match(mid)
        if (row is None or row["season"] != season or row["state"] != "active"
                or row["round_no"] != config["round_no"] or row["ply"] != ply
                or now >= row["deadline"]):
            raise ValueError("棋局回合已更新，请刷新后重新投票")
        if not city or city != (row["red"] if row["turn"] == "r" else row["black"]):
            raise ValueError("仅当前走棋的城市成员可投票")
        if not legal_move(row["board"], row["turn"], src, dst):
            raise ValueError("该象棋走法不合法")
        old = self.conn.execute("SELECT src,dst FROM wc_votes WHERE match_id=? AND ply=? AND uid=?",
                                (mid, ply, uid)).fetchone()
        if old and (old["src"], old["dst"]) == (src, dst):
            return "此票已保存，每人仅计一票"
        if old:
            self.conn.execute(
                "UPDATE wc_tallies SET votes=votes-1 WHERE match_id=? AND ply=? AND src=? AND dst=?",
                (mid, ply, old["src"], old["dst"]))
            self.conn.execute(
                "DELETE FROM wc_tallies WHERE match_id=? AND ply=? AND src=? AND dst=? AND votes<=0",
                (mid, ply, old["src"], old["dst"]))
        self.conn.execute(
            """INSERT INTO wc_votes VALUES(?,?,?,?,?)
               ON CONFLICT(match_id,ply,uid) DO UPDATE SET src=excluded.src,dst=excluded.dst""",
            (mid, ply, uid, src, dst))
        self.conn.execute(
            """INSERT INTO wc_tallies VALUES(?,?,?,?,1)
               ON CONFLICT(match_id,ply,src,dst) DO UPDATE SET votes=votes+1""",
            (mid, ply, src, dst))
        self.conn.execute("INSERT OR IGNORE INTO ff_chess_vote VALUES(?,?,?)",(uid,mid,city))
        return "投票已保存，可在截止前改票；每人只计最后一票"

    def admin_view(self, now: float) -> dict:
        self.tick(now)
        config = self._config()
        active = self._active_count()
        lines = [
            "万人投票象棋 · 家乡战",
            f"赛季 {config['season']} · 轮次 {config['round_no']}/{ROUNDS}",
            f"进行中 {active} 桌 · 后续轮次投票 {config['seconds']} 秒",
            "10 城市轮流对战；每轮 5 桌，各城市仅一局。新赛季重新选城。",
            "无票自动走棋，连续两方无票判和；三次重复或120半回合判和。"
        ]
        actions = [[f"seconds{s}", ("✅ " if s == config["seconds"] else "") + f"{s} 秒"]
                   for s in SECONDS]
        if not active and config["round_no"] < ROUNDS:
            actions.append(["round", "开启下一轮城市比赛"])
        if not active and config["round_no"] == ROUNDS:
            actions.append(["season", "开启下一赛季（重新选城）"])
        return {"text": "\n".join(lines), "actions": actions, "fence": [config["season"], config["round_no"], active, config["seconds"]]}

    def admin(self, key: str, now: float) -> str:
        if key in {f"seconds{s}" for s in SECONDS}:
            seconds = int(key[7:])
            self.conn.execute("UPDATE wc_config SET seconds=? WHERE id=1", (seconds,))
            return f"后续轮次每回合投票时限设为 {seconds} 秒，当前比赛不变"
        self.tick(now)
        config = self._config()
        if self._active_count():
            raise ValueError("须等待本轮所有比赛结束")
        if key == "season":
            if config["round_no"] != ROUNDS:
                raise ValueError("本赛季尚未完成")
            self.conn.execute("UPDATE wc_config SET season=season+1,round_no=0,member_count=0 WHERE id=1")
            # Retain only current and two previous seasons; no individual ballot archive.
            cutoff = config["season"] - 1
            self.conn.execute("DELETE FROM wc_members WHERE season<?", (cutoff,))
            self.conn.execute("DELETE FROM wc_matches WHERE season<?", (cutoff,))
            return "已开启下一赛季，玩家可重新选择城市"
        if key != "round" or config["round_no"] >= ROUNDS:
            raise ValueError("无效操作或本赛季已结束")
        round_no = config["round_no"] + 1
        seconds = config["seconds"]
        for pair_no, (red, black) in enumerate(round_pairs(round_no)):
            cursor = self.conn.execute(
                """INSERT INTO wc_matches(season,round_no,pair_no,red,black,board,
                   turn,ply,deadline,seconds,state) VALUES(?,?,?,?,?,?, 'r',0,?,?,'active')""",
                (config["season"], round_no, pair_no, red, black, INITIAL_BOARD,
                 now + seconds, seconds))
            self.conn.execute("INSERT INTO wc_positions VALUES(?,?,1)",
                              (cursor.lastrowid, INITIAL_BOARD + ":r"))
        self.conn.execute("UPDATE wc_config SET round_no=? WHERE id=1", (round_no,))
        return f"第{round_no}轮城市比赛已开启，共{N_CITY // 2}桌"
