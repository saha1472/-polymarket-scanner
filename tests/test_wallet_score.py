"""Offline tests for wallet_score.py: wallets judged against the price they paid, and the early-stop test."""
import contextlib
import io
import json
import math
import os
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wallet_score as ws  # noqa: E402


def bet(price, won, cost=1.0, fee=0.0):
    """A bet in the form fair_z / shrink read: pnl before fees."""
    shares = cost / price
    return {"cost": cost, "price": price, "pnl": (shares if won else 0.0) - cost}


def ledger_bet(price, won, opened, trader="w1", fee=0.01, event=None):
    shares = 1.0 / price
    pnl = (shares if won else 0.0) - 1.0 - fee
    return {"status": "won" if won else "lost", "price": price, "shares": shares, "stake": 1.0, "fee": fee,
            "pnl": pnl, "opened": opened.isoformat(), "traders": [trader], "event": event, "condition": f"c{opened.timestamp()}{price}"}


class FairZ(unittest.TestCase):
    def test_variance_formula(self):
        self.assertAlmostEqual(ws.null_var({"cost": 2.0, "price": 0.8}), 4 * 0.2 / 0.8)

    def test_a_longshot_win_counts_for_more_than_a_favourite_win(self):
        self.assertGreater(ws.fair_z([bet(0.2, True)]), ws.fair_z([bet(0.9, True)]))

    def test_buying_favourites_that_win_as_often_as_priced_scores_near_zero(self):
        rng = random.Random(3)
        bets = [bet(0.9, rng.random() < 0.9) for _ in range(4000)]
        self.assertLess(abs(ws.fair_z(bets)), 3.0)

    def test_no_bets_gives_none(self):
        self.assertIsNone(ws.fair_z([]))

    def test_certain_price_is_clipped_not_divided_by_zero(self):
        self.assertTrue(math.isfinite(ws.fair_z([bet(0.999999, True)])))


class Shrink(unittest.TestCase):
    def test_a_short_streak_ranks_below_a_long_record_with_the_same_return(self):
        rng = random.Random(1)
        pool = {f"p{i}": [bet(0.6, rng.random() < 0.62) for _ in range(40)] for i in range(8)}
        pool["streak"] = [bet(0.6, True)] * 5
        pool["steady"] = [bet(0.6, True)] * 25 + [bet(0.6, False)] * 15      # 62.5% wins, 40 bets
        rows, pooled, tau = ws.shrink(pool)
        by = {r["name"]: r for r in rows}
        self.assertGreater(by["streak"]["roi"], by["steady"]["roi"])           # raw ranking favours the streak
        self.assertLess(by["streak"]["p_pos"], 1.0)
        self.assertLess(abs(by["streak"]["post"] - pooled), abs(by["streak"]["roi"] - pooled))   # pulled toward the pool

    def test_wallets_no_different_from_noise_get_the_pool_average(self):
        rng = random.Random(5)
        pool = {f"w{i}": [bet(0.5, rng.random() < 0.5) for _ in range(30)] for i in range(12)}
        rows, pooled, tau = ws.shrink(pool)
        self.assertLess(tau, 0.15)
        self.assertTrue(all(abs(r["post"] - pooled) < 0.1 for r in rows))

    def test_a_real_spread_is_kept(self):
        rng = random.Random(7)
        pool = {f"good{i}": [bet(0.5, rng.random() < 0.75) for _ in range(300)] for i in range(4)}
        pool.update({f"bad{i}": [bet(0.5, rng.random() < 0.30) for _ in range(300)] for i in range(4)})
        rows, pooled, tau = ws.shrink(pool)
        self.assertGreater(tau, 0.3)
        self.assertGreater(rows[0]["post"], 0.3)
        self.assertLess(rows[-1]["post"], -0.2)
        self.assertEqual(rows[0]["name"][:4], "good")

    def test_two_wallets_match_a_hand_calculation(self):
        a, b = [bet(0.5, True)] * 2 + [bet(0.5, False)] * 2, [bet(0.5, True)] * 30 + [bet(0.5, False)] * 10
        rows, pooled, tau = ws.shrink({"a": a, "b": b})
        ya, yb = 0.0, 0.5                      # return per $: a breaks even, b +50%
        va, vb = 4 * 1.0 / 16, 40 * 1.0 / 1600  # sum of cost^2 (1-p)/p over bets, over cost^2
        w1, w2 = 1 / va, 1 / vb
        fixed = (w1 * ya + w2 * yb) / (w1 + w2)
        q = w1 * (ya - fixed) ** 2 + w2 * (yb - fixed) ** 2
        c = (w1 + w2) - (w1 ** 2 + w2 ** 2) / (w1 + w2)
        self.assertAlmostEqual(tau, math.sqrt(max(0.0, (q - 1) / c)), places=9)

    def test_empty_and_unpriceable_wallets_are_skipped(self):
        rows, pooled, tau = ws.shrink({"none": [], "x": [bet(0.5, True)]})
        self.assertEqual([r["name"] for r in rows], ["x"])
        self.assertEqual(ws.shrink({}), ([], None, None))

    def test_one_wallet_alone_is_not_shrunk_to_a_made_up_pool(self):
        rows, pooled, tau = ws.shrink({"only": [bet(0.5, True)] * 3})
        self.assertAlmostEqual(rows[0]["post"], rows[0]["roi"])


class Sequential(unittest.TestCase):
    def test_a_win_raises_the_evidence_and_a_loss_lowers_it(self):
        self.assertGreater(ws.llr(0.6, True), 0)
        self.assertLess(ws.llr(0.6, False), 0)

    def test_boundaries_match_wald(self):
        self.assertAlmostEqual(ws.UP, math.log(0.8 / 0.05))
        self.assertAlmostEqual(ws.DOWN, math.log(0.2 / 0.95))

    def test_decide(self):
        self.assertEqual(ws.decide(ws.UP + 0.01), "edge shown")
        self.assertEqual(ws.decide(ws.DOWN - 0.01), "no edge worth having")
        self.assertEqual(ws.decide(0.0), "keep going")

    def test_design_effect_divides_the_evidence(self):
        bets = [{"p0": 0.6, "won": True}] * 30
        full, _ = ws.sprt(bets)
        half, _ = ws.sprt(bets, deflate=2.0)
        self.assertAlmostEqual(half, full / 2)

    def test_a_boundary_crossed_once_stays_decided_even_if_the_sum_falls_back(self):
        bets = [{"p0": 0.5, "won": True}] * 30 + [{"p0": 0.5, "won": False}]
        total, verdict = ws.sprt(bets)
        self.assertLess(total, ws.UP)                    # the sum fell back under the line...
        self.assertEqual(verdict, "edge shown")           # ...but the test had already decided

    def test_the_first_crossing_wins_not_the_last(self):
        bets = [{"p0": 0.5, "won": False}] * 15 + [{"p0": 0.5, "won": True}] * 60
        self.assertEqual(ws.sprt(bets)[1], "no edge worth having")

    def test_the_alternative_never_exceeds_a_sure_thing(self):
        self.assertEqual(ws.alt(0.98, 0.05), ws.P_ALT_MAX)
        self.assertTrue(math.isfinite(ws.llr(0.98, True)) and math.isfinite(ws.llr(0.98, False)))

    def test_simulation_and_test_use_the_same_capped_win_chance(self):
        # every bet at 0.99 with a "true edge": the simulated win chance is the capped alternative, so a loss is possible
        sim = ws.simulate([0.99], truth_edge=0.05, n_max=300, sims=300, seed=2, checkpoints=(300,))
        self.assertLessEqual(sim[300][0] + sim[300][1], 1.0)

    def test_checkpoints_beyond_n_max_are_still_simulated(self):
        sim = ws.simulate([0.5], truth_edge=0.5, n_max=1, sims=50, seed=3, checkpoints=(60,))
        self.assertEqual(sim[60][0], 1.0)                 # every bet wins: the edge is shown well before bet 60

    def test_false_edge_rate_is_below_alpha_on_fair_bets(self):
        sim = ws.simulate([0.55, 0.7, 0.85], truth_edge=0.0, n_max=400, sims=1500, seed=11, checkpoints=(400,))
        self.assertLess(sim[400][0], ws.ALPHA + 0.025)

    def test_a_real_edge_is_usually_found(self):
        sim = ws.simulate([0.55, 0.7, 0.85], truth_edge=ws.DELTA, n_max=1250, sims=800, seed=12, checkpoints=(1250,))
        self.assertGreater(sim[1250][0], 0.7)

    def test_a_real_loser_is_usually_called_no_edge(self):
        sim = ws.simulate([0.55, 0.7, 0.85], truth_edge=-0.05, n_max=1250, sims=800, seed=13, checkpoints=(1250,))
        self.assertGreater(sim[1250][1], 0.8)


class Report(unittest.TestCase):
    T0 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)

    def ledger(self, n_old=30, n_new=12):
        bets = []
        for i in range(n_old):
            bets.append(ledger_bet(0.7, i % 4 != 0, self.T0 + timedelta(hours=i), trader="old", event=f"e{i}"))
        for i in range(n_new):
            bets.append(ledger_bet(0.7, True, ws.FORWARD_FROM + timedelta(hours=i), trader="new", event=f"n{i}"))
        bets.append({"status": "open", "pnl": None, "opened": self.T0.isoformat()})
        bets.append({"status": "split", "pnl": 0.2, "price": 0.5, "shares": 2, "stake": 1.0, "fee": 0.0, "opened": self.T0.isoformat()})
        return {"bets": bets}

    def test_only_won_and_lost_settled_bets_are_read_oldest_first(self):
        got = ws.ledger_bets(self.ledger())
        self.assertEqual(len(got), 42)
        self.assertEqual([b["opened"] for b in got], sorted(b["opened"] for b in got))

    def test_break_even_includes_the_fee(self):
        b = ws.ledger_bets({"bets": [ledger_bet(0.7, True, self.T0, fee=0.02)]})[0]
        self.assertAlmostEqual(b["p0"], (1.0 + 0.02) * 0.7)
        self.assertAlmostEqual(b["pnl"] - b["net"], 0.02)

    def test_only_bets_opened_from_the_start_date_decide(self):
        text = ws.report(self.ledger(), sims=50)
        decides, history = text.split("HISTORY")
        self.assertIn("forward: 12 bets", decides)
        self.assertIn("history: 30 bets", history)

    def test_no_forward_bets_says_so_and_does_not_decide(self):
        text = ws.report(self.ledger(n_new=0), sims=50)
        self.assertIn("forward: no settled bets yet", text)

    def test_empty_ledger_does_not_crash(self):
        self.assertIn("no settled bets yet", ws.report({"bets": []}, sims=10))

    def test_the_report_lists_wallets_and_the_decision_table(self):
        text = ws.report(self.ledger(), sims=60)
        self.assertIn("old", text)
        self.assertIn("by N settled bets", text)
        self.assertIn("1250", text)

    def test_main_reads_a_file_prints_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ledger_x.json")
            with open(path, "w") as f:
                json.dump(self.ledger(), f)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ws.main([path]), 0)
            self.assertEqual(os.listdir(d), ["ledger_x.json"])
        self.assertIn("Early-stop test", out.getvalue())

    def test_bets_are_ordered_by_when_they_settle_not_when_they_opened(self):
        a = ledger_bet(0.7, True, self.T0, trader="slow")
        a["ends"] = (self.T0 + timedelta(days=3)).isoformat()
        b = ledger_bet(0.7, False, self.T0 + timedelta(hours=1), trader="fast")
        b["ends"] = (self.T0 + timedelta(days=1)).isoformat()
        got = ws.ledger_bets({"bets": [a, b]})
        self.assertEqual([x["wallet"] for x in got], ["fast", "slow"])

    def test_a_delta_that_is_not_an_edge_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ledger_x.json")
            with open(path, "w") as f:
                json.dump(self.ledger(), f)
            for bad in ("-0.05", "0", "0.9", "abc"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(ws.main([path, "--delta", bad]), 2, bad)

    def test_the_report_says_what_decides_and_what_is_information_only(self):
        text = ws.report(self.ledger(), sims=40)
        self.assertIn("information only", text)
        self.assertIn("about half", text)                 # the break-even point of the test sits near half of delta

    def test_main_on_a_bad_file_is_an_error_not_a_crash(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ws.main(["no_such_file.json"]), 1)


if __name__ == "__main__":
    unittest.main()
