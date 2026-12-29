import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from adkiller.world_chess import (
    CITIES, INITIAL_BOARD, MAX_MEMBERS, ChessWorld, apply_move, in_check,
    legal_move, legal_moves, pseudo_legal, round_pairs,
)


def square(x, y):
    return y * 9 + x


def diagram(**pieces):
    board = ["."] * 90
    for coord, piece in pieces.items():
        x, y = map(int, coord[1:])
        board[square(x, y)] = piece
    return "".join(board)


class TestXiangqiRules(unittest.TestCase):
    def test_initial_board_and_rotation(self):
        self.assertEqual(len(INITIAL_BOARD), 90)
        self.assertEqual(len(legal_moves(INITIAL_BOARD, "r")), 44)
        self.assertEqual(len(legal_moves(INITIAL_BOARD, "b")), 44)
        pairs, reds = [], Counter()
        for rnd in range(1, 10):
            p = round_pairs(rnd)
            self.assertEqual(len(p), 5)
            self.assertEqual(len(set(sum((list(x) for x in p), []))), 10)
            pairs.extend(tuple(sorted(x)) for x in p)
            reds.update(r for r, _ in p)
        self.assertEqual(len(set(pairs)), 45)
        self.assertEqual(set(reds.values()), {4, 5})

    def test_horse_elephant_cannon_and_chariot_paths(self):
        b = diagram(p40="k", p49="K", p44="P", p19="H", p28="E", p02="r")
        self.assertTrue(pseudo_legal(b, square(1, 9), square(0, 7)))
        block = list(b); block[square(1, 8)] = "P"; block = "".join(block)
        self.assertFalse(pseudo_legal(block, square(1, 9), square(0, 7)))
        self.assertTrue(pseudo_legal(b, square(2, 8), square(0, 6)))
        block = list(b); block[square(1, 7)] = "P"; block = "".join(block)
        self.assertFalse(pseudo_legal(block, square(2, 8), square(0, 6)))
        b = diagram(p40="k", p49="K", p44="P", p25="E")
        self.assertFalse(pseudo_legal(b, square(2, 5), square(0, 3)))  # river
        b = diagram(p40="k", p49="K", p44="P", p17="C", p12="r", p15="P")
        self.assertTrue(pseudo_legal(b, square(1, 7), square(1, 2)))
        self.assertFalse(pseudo_legal(b, square(1, 7), square(1, 4)))
        self.assertTrue(pseudo_legal(b, square(1, 7), square(1, 6)))
        block = list(b); block[square(1, 4)] = "P"; block = "".join(block)
        self.assertFalse(pseudo_legal(block, square(1, 7), square(1, 2)))
        b = diagram(p40="k", p49="K", p44="P", p05="R", p02="r", p04="P")
        self.assertFalse(pseudo_legal(b, square(0, 5), square(0, 2)))
        self.assertTrue(pseudo_legal(b, square(0, 5), square(3, 5)))
        self.assertFalse(pseudo_legal(b, square(0, 5), square(1, 4)))

    def test_palace_soldier_and_flying_general(self):
        b = diagram(p40="k", p49="K", p44="R", p39="A")
        self.assertFalse(in_check(b, "r"))
        self.assertFalse(legal_move(b, "r", square(4, 4), square(5, 4)))  # opens file
        self.assertTrue(legal_move(b, "r", square(4, 4), square(4, 3)))
        self.assertFalse(pseudo_legal(b, square(3, 9), square(2, 8)))  # out of palace
        self.assertTrue(pseudo_legal(b, square(3, 9), square(4, 8)))
        self.assertFalse(pseudo_legal(b, square(4, 9), square(5, 8)))  # diagonal general
        bare = diagram(p40="k", p49="K")
        self.assertTrue(in_check(bare, "r"))
        self.assertTrue(in_check(bare, "b"))
        b = diagram(p40="k", p39="K", p26="P", p24="P", p62="p", p65="p")
        for a, z in [((2, 6), (2, 5)), ((2, 4), (3, 4)),
                     ((6, 2), (6, 3)), ((6, 5), (5, 5))]:
            self.assertTrue(pseudo_legal(b, square(*a), square(*z)))
        for a, z in [((2, 6), (3, 6)), ((2, 4), (2, 5)),
                     ((6, 2), (5, 2)), ((6, 5), (6, 4))]:
            self.assertFalse(pseudo_legal(b, square(*a), square(*z)))
        self.assertFalse(legal_move(b, "r", True, 10))

    def test_mate_stalemate(self):
        mate = diagram(p30="k", p49="K", p47="r", p38="r", p58="r")
        self.assertTrue(in_check(mate, "r"))
        self.assertFalse(legal_moves(mate, "r"))
        stale = diagram(p40="k", p49="K", p45="p", p38="r", p58="r")
        self.assertFalse(in_check(stale, "r"))
        self.assertFalse(legal_moves(stale, "r"))


class TestChessWorld(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.w = ChessWorld(self.conn)
        self.now = 1000.
        self.w.admin("seconds30", self.now)

    def tearDown(self):
        self.conn.close()

    def start(self):
        self.w.admin("round", self.now)
        return self.conn.execute("SELECT * FROM wc_matches WHERE pair_no=0").fetchone()

    def choose(self, uid, city):
        return self.w.action(uid, {"op": "choose", "city": city, "season": self.w._config()["season"]}, self.now)

    def ballot(self, uid, row, move, timestamp=None):
        return self.w.action(uid, {
            "op": "vote", "match_id": row["id"], "ply": row["ply"],
            "src": move[0], "dst": move[1],
        }, self.now if timestamp is None else timestamp)

    def current(self, mid):
        return self.conn.execute("SELECT * FROM wc_matches WHERE id=?", (mid,)).fetchone()

    def test_votes_one_per_user_tie_and_replay(self):
        row = self.start()
        self.choose(1, row["red"])
        self.choose(2, row["red"])
        self.choose(3, row["black"])
        a, b = legal_moves(row["board"], row["turn"])[:2]
        self.ballot(1, row, a)
        self.ballot(1, row, a)
        self.ballot(1, row, b)  # change vote, no double credit
        self.ballot(2, row, a)
        with self.assertRaises(ValueError):
            self.ballot(3, row, a)
        with self.assertRaises(ValueError):
            self.ballot(4, row, a)
        with self.assertRaises(ValueError):
            self.ballot(1, row, (0, 1))
        with self.assertRaises(ValueError):
            self.choose(1, row["black"])
        state = self.w.view(1, 1001)
        board = state["boards"][0]
        self.assertEqual(board["total"], 2)
        self.assertEqual(board["my_vote"], list(b))
        self.assertEqual(board["top"], [[*a, 1], [*b, 1]])
        self.assertTrue(board["can_vote"])
        opponent = self.w.view(3, 1001)["boards"][0]
        self.assertFalse(opponent["can_vote"])
        self.assertEqual(opponent["legal"], [])
        self.assertIsNone(opponent["my_vote"])
        with self.assertRaises(ValueError):
            self.ballot(1, row, a, row["deadline"])
        self.w.tick(row["deadline"])
        updated = self.current(row["id"])
        self.assertEqual(updated["board"], apply_move(row["board"], *a))
        self.assertEqual(updated["turn"], "b")
        self.assertEqual(updated["last_total"], 2)
        self.assertEqual(updated["last_votes"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM wc_votes").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM wc_tallies").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.ballot(1, row, a, row["deadline"] + 1)

    def test_mate_awards_standings_and_stale_reason(self):
        row = self.start()
        self.conn.execute("UPDATE wc_matches SET board=? WHERE id=?",
                          (diagram(p30="k", p49="K", p47="r", p38="r", p58="r"), row["id"]))
        self.w.tick(row["deadline"])
        finished = self.current(row["id"])
        self.assertEqual(finished["state"], "finished")
        self.assertEqual(finished["winner"], row["black"])
        self.assertEqual(finished["reason"], "将死")
        rankings = self.w.view(42, row["deadline"])["rankings"]
        self.assertEqual(rankings[0]["city"], row["black"])
        self.assertEqual(rankings[0]["honor"], 3)

    def test_repetition_draw(self):
        row = self.start()
        board = diagram(p40="k", p49="K", p44="P", p09="R", p80="r")
        self.conn.execute("UPDATE wc_matches SET board=? WHERE id=?", (board, row["id"]))
        self.conn.execute("DELETE FROM wc_positions WHERE match_id=?", (row["id"],))
        self.conn.execute("INSERT INTO wc_positions VALUES(?,?,1)", (row["id"], board + ":r"))
        self.choose(1, row["red"])
        self.choose(2, row["black"])
        cycle = [(square(0,9), square(0,8)), (square(8,0), square(8,1)),
                 (square(0,8), square(0,9)), (square(8,1), square(8,0))]
        for i, move in enumerate(cycle * 2):
            current = self.current(row["id"])
            self.ballot(1 if i % 2 == 0 else 2, current, move, current["deadline"] - 1)
            self.w.tick(current["deadline"])
        result = self.current(row["id"])
        self.assertEqual(result["state"], "finished")
        self.assertEqual(result["reason"], "三次重复局面")
        self.assertEqual(result["winner"], "")

    def test_no_vote_fallback_settings_rounds_and_season(self):
        first = self.start()
        with self.assertRaises(ValueError):
            self.w.admin("round", self.now)
        self.w.admin("seconds600", self.now + 1)
        self.assertEqual(self.current(first["id"])["seconds"], 30)
        self.w.tick(self.now + 100000)
        self.assertEqual(self.current(first["id"])["ply"], 1)  # no timer burst
        self.w.tick(self.now + 100030)
        self.assertEqual(self.current(first["id"])["state"], "finished")
        self.assertEqual(self.current(first["id"])["reason"], "连续双方无票")
        self.assertEqual(self.w._active_count(), 0)
        self.choose(1, first["red"])
        self.w.admin("round", self.now + 100031)
        self.assertEqual(self.w._active_count(), 5)
        second = self.w.view(1, self.now + 100031)["boards"][0]
        self.assertEqual(second["deadline"], self.now + 100031 + 600)
        for rnd in range(2, 10):
            deadline = self.now + 100031 + (rnd - 2) * 1201 + 600
            self.w.tick(deadline)
            self.w.tick(deadline + 600)
            self.assertEqual(self.w._active_count(), 0)
            if rnd < 9:
                self.w.admin("round", deadline + 601)
        self.w.admin("season", deadline + 601)
        newstate = self.w.view(1, deadline + 601)
        self.assertEqual(newstate["season"], 2)
        self.assertEqual(newstate["city"], "")
        self.assertFalse(newstate["boards"])
        with self.assertRaises(ValueError):
            self.w.action(1, {"op": "choose", "city": first["red"], "season": 1}, deadline + 601)
        self.choose(1, first["black"])

    def test_ten_thousand_real_ballots_and_bounded_view(self):
        row = self.start()
        a, b = legal_moves(row["board"], "r")[:2]
        for uid in range(1, 10001):
            self.choose(uid, row["red"])
            self.ballot(uid, row, a if uid <= 6000 else b)
        self.ballot(1, row, b)
        view = self.w.view(9999, self.now + 1)
        first = view["boards"][0]
        self.assertEqual(first["total"], 10000)
        self.assertEqual(first["top"], [[*a, 5999], [*b, 4001]])
        self.assertEqual(view, json.loads(json.dumps(view)))  # JSON round trip
        self.assertLess(len(json.dumps(view)), 15000)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM wc_votes").fetchone()[0], 10000)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM wc_tallies").fetchone()[0], 2)
        self.conn.execute("UPDATE wc_config SET member_count=?", (MAX_MEMBERS,))
        with self.assertRaises(ValueError):
            self.choose(10001, row["red"])

    def test_reopen_sqlite_preserves_ballots_and_turn(self):
        with tempfile.TemporaryDirectory() as td:
            filename = Path(td) / "world.db"
            c = sqlite3.connect(filename); c.row_factory = sqlite3.Row
            obj = ChessWorld(c)
            with c:
                obj.admin("round", 500.)
                row = c.execute("SELECT * FROM wc_matches WHERE pair_no=0").fetchone()
                obj.action(555, {"op": "choose", "city": row["red"], "season": 1}, 501.)
                src, dst = legal_moves(row["board"], row["turn"])[10]
                obj.action(555, {"op": "vote", "match_id": row["id"], "ply": 0,
                                 "src": src, "dst": dst}, 501.)
            c.close()
            c = sqlite3.connect(filename); c.row_factory = sqlite3.Row
            try:
                obj = ChessWorld(c)
                with c:
                    state = obj.view(555, 502.)
                    self.assertEqual(state["boards"][0]["my_vote"], [src, dst])
                    obj.tick(620.)
                    board = obj.view(555, 621.)["boards"][0]
                    self.assertEqual(board["board"], apply_move(INITIAL_BOARD, src, dst))
                    self.assertEqual(board["ply"], 1)
                    self.assertIsNone(board["my_vote"])
            finally:
                c.close()


if __name__ == "__main__":
    unittest.main()
