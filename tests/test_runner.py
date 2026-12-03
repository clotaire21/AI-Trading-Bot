from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import numpy as np
import pandas as pd
from bot.alpaca import ExecutionPaper, SafetyError
from bot.runner import cycle, account_hash, execution_gate
from bot.state import atomic_json, code_hash, load
from bot.provenance import payload_hash
from helpers import frames, raw_bars, account


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.wall = datetime(2023, 1, 12, 18, 7, tzinfo=timezone.utc)
        self.clock = patch("bot.runner.datetime", wraps=datetime)
        self.mock_time = self.clock.start()
        self.mock_time.now.return_value = self.wall
        self.addCleanup(self.clock.stop)
        self.env = patch.dict(os.environ, {"PAPER_KILL_SWITCH": "false"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = Mock(spec=ExecutionPaper)
        self.a = account()
        self.client.account.side_effect = lambda: self.a.copy()
        self.client.clock.side_effect = lambda: {"timestamp": self.wall.isoformat(), "is_open": True}
        self.client.positions.return_value = []
        self.client.orders.return_value = []
        data = frames(10, True)
        for f in data.values():
            f.loc[:, "Close"] = np.arange(len(f)) * .001 + 100
            f.loc[:, "High"] = f.Close + 1
        self.client.bars.return_value = raw_bars(data)
        self.client.submit.return_value = {"status": "accepted"}
        self.policy = {"orders_enabled": True, "strategy": "trend_6_24"}
        self.write_proof()

    def write_proof(self, **updates):
        research = dict(schema=2, code_sha256=code_hash(), data_origin={"kind": "alpaca_iex_download"},
                        research_gate_passed=True, selected_on_validation="trend_6_24", data_sha256="data")
        proof = dict(at=self.wall.isoformat(), code_sha256=code_hash(), safety_tests_passed=True,
                     connection_passed=True, account_hash=account_hash(self.a), research_data_sha256="data",
                     research_sha256=payload_hash(research))
        proof.update(updates)
        atomic_json(self.directory / "validation.json", proof)
        atomic_json(self.directory / "research.json", research)

    def test_only_one_order_and_no_duplicate_when_pending(self):
        cycle(self.client, self.directory, self.policy, True)
        self.assertEqual(self.client.submit.call_count, 1)
        state = load(self.directory / "state.json")
        self.assertIsNotNone(state["pending"])
        self.assertLessEqual(float(state["pending"]["qty"]) * float(state["pending"]["limit_price"]), 396)
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertEqual(self.client.submit.call_count, 1)

    def test_ambiguous_network_failure_never_retries(self):
        self.client.submit.side_effect = SafetyError("timeout")
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertEqual(self.client.submit.call_count, 1)
        self.assertIsNotNone(load(self.directory / "state.json")["pending"])

    def test_partial_fill_reconciled_before_next_order(self):
        cycle(self.client, self.directory, self.policy, True)
        intent = load(self.directory / "state.json")["pending"]
        self.a.update(cash="1900", equity="2000")
        self.client.positions.return_value = [dict(symbol="SPY", side="long", qty="1",
            market_value="100", avg_entry_price="100", current_price="100")]
        partial = dict(client_order_id=intent["client_id"], symbol="SPY", side="buy",
                       status="partially_filled", filled_qty="1", filled_avg_price="100")
        self.client.orders.side_effect = lambda status="open": [partial]
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertEqual(self.client.submit.call_count, 1)
        partial["status"] = "canceled"
        self.client.orders.side_effect = lambda status="open": [partial] if status == "all" else []
        cycle(self.client, self.directory, self.policy, True)
        self.assertEqual(self.client.submit.call_count, 1)  # same signal bar
        state = load(self.directory / "state.json")
        self.assertEqual(state["tracked_quantities"], {"SPY": "1"})
        self.assertAlmostEqual(state["modeled_cost"], .1)

    def test_stale_data_and_clock_and_pending_orders_fail_closed(self):
        old = frames(5, True)
        self.client.bars.return_value = raw_bars(old)
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertFalse(self.client.submit.called)
        self.client.clock.side_effect = lambda: {"timestamp": (self.wall - timedelta(hours=1)).isoformat(), "is_open": True}
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertFalse(self.client.submit.called)

    def test_est_opening_slot_waits_for_first_complete_bar(self):
        # 15:07 UTC is 10:07 New York in EST. The 10:00 hourly bar is still
        # incomplete, so the DST-covering schedule must no-op successfully.
        self.wall = datetime(2023, 1, 12, 15, 7, tzinfo=timezone.utc)
        self.mock_time.now.return_value = self.wall
        self.client.bars.return_value = raw_bars(frames(5, True))
        cycle(self.client, self.directory, self.policy, False)
        self.client.submit.assert_not_called()
        self.assertIsNone(load(self.directory / "state.json")["last_bar"])
        self.assertIn("waiting_for_first_complete_bar",
                      (self.directory / "journal.jsonl").read_text())

    def test_100k_default_account_not_used(self):
        self.a.update(cash="100000", equity="100000")
        with self.assertRaises(SafetyError): cycle(self.client, self.directory, self.policy, True)
        self.assertFalse(self.client.submit.called)

    def test_kill_switch_code_change_expiry_and_failed_research(self):
        for changes in (dict(code_sha256="old"), dict(at="2022-01-01T00:00:00+00:00"),
                        dict(connection_passed=False), dict(safety_tests_passed=False), dict(account_hash="other")):
            self.write_proof(**changes)
            with self.assertRaises(SafetyError): execution_gate(self.directory, self.policy, self.a)
        self.write_proof()
        atomic_json(self.directory / "research.json", dict(research_gate_passed=False))
        with self.assertRaises(SafetyError): execution_gate(self.directory, self.policy, self.a)
        self.write_proof()
        with patch.dict(os.environ, {"PAPER_KILL_SWITCH": "true"}), self.assertRaises(SafetyError):
            execution_gate(self.directory, self.policy, self.a)

    def test_shadow_does_not_send_orders_even_when_policy_enabled(self):
        cycle(self.client, self.directory, self.policy, False)
        cycle(self.client, self.directory, self.policy, False)
        self.assertFalse(self.client.submit.called)
        self.assertEqual(load(self.directory / "state.json")["orders_today"], 0)

    def test_drain_mode_never_enters_and_stays_complete_when_flat(self):
        drain = {**self.policy, "entries_enabled": False}
        self.client.bars.side_effect = AssertionError("flat drain must not fetch bars")
        cycle(self.client, self.directory, drain, True)
        cycle(self.client, self.directory, drain, True)
        self.client.submit.assert_not_called()
        self.client.bars.assert_not_called()
        state = load(self.directory / "state.json")
        self.assertTrue(state["drain_complete"])
        self.assertFalse(state["entries_enabled"])
        journal = (self.directory / "journal.jsonl").read_text()
        self.assertEqual(journal.count('"event": "drain_complete"'), 1)

    def test_drain_mode_keeps_risk_exits_and_blocks_reactivation(self):
        self.risk_state(95)
        drain = {**self.policy, "entries_enabled": False}
        cycle(self.client, self.directory, drain, True, risk_only=True)
        submitted = self.client.submit.call_args.args[0]
        self.assertEqual((submitted.symbol, submitted.side), ("SPY", "sell"))

        state = load(self.directory / "state.json")
        state.update(pending=None, tracked_quantities={}, tracked_cash=2000,
                     drain_complete=True, entries_enabled=False)
        atomic_json(self.directory / "state.json", state)
        self.a.update(cash="2000", equity="2000")
        self.client.positions.return_value = []
        self.client.orders.return_value = []
        with self.assertRaisesRegex(SafetyError, "reviewed strategy activation"):
            cycle(self.client, self.directory, self.policy, True)

    def test_drain_mode_with_position_blocks_other_signal_entries(self):
        self.risk_state(99)
        drain = {**self.policy, "entries_enabled": False}
        cycle(self.client, self.directory, drain, True)
        self.client.submit.assert_not_called()
        report = load(self.directory / "performance.json")
        self.assertFalse(report["entries_enabled"])
        by_symbol = {item["symbol"]: item for item in report["decisions"]}
        self.assertEqual(by_symbol["SPY"]["reason"], "hold")
        self.assertEqual(by_symbol["QQQ"]["reason"], "entry_disabled")
        self.assertEqual(by_symbol["IWM"]["reason"], "entry_disabled")

    def test_unexplained_cash_deposit_suspends(self):
        cycle(self.client, self.directory, self.policy, False)
        self.a.update(cash="2050", equity="2050")
        with self.assertRaisesRegex(SafetyError, "Unexplained cash"):
            cycle(self.client, self.directory, self.policy, True)
        self.client.submit.assert_not_called()

    def prepare_fractional_sell_fill(self):
        self.risk_state(95)
        drain = {**self.policy, "entries_enabled": False}
        cycle(self.client, self.directory, drain, True, risk_only=True)
        state = load(self.directory / "state.json")
        pending = state["pending"]
        # Reproduce the accepted pre-fill drift observed on the canary account.
        state["tracked_cash"] = 1600.0196
        atomic_json(self.directory / "state.json", state)
        filled = dict(client_order_id=pending["client_id"], symbol="SPY", side="sell",
                      status="filled", filled_qty="4", filled_avg_price="95.001")
        self.client.positions.return_value = []
        self.client.orders.side_effect = lambda status="open": [filled] if status == "all" else []
        return drain, pending

    def test_explained_fractional_fill_resets_subcent_cash_drift(self):
        drain, _ = self.prepare_fractional_sell_fill()
        # Alpaca reported two additional one-cent deductions on the canary
        # fractional sale, on top of the independently rounded proceeds.
        self.a.update(cash="1979.98", equity="1979.98")
        self.client.bars.side_effect = AssertionError("flat drain must not fetch bars")
        cycle(self.client, self.directory, drain, True)
        state = load(self.directory / "state.json")
        self.assertEqual(state["tracked_cash"], 1979.98)
        self.assertIsNone(state["pending"])
        self.assertTrue(state["drain_complete"])
        journal = (self.directory / "journal.jsonl").read_text()
        self.assertIn('"cash_rounding_adjustment": -0.043', journal)

    def test_fill_reconciliation_still_rejects_unexplained_cash(self):
        drain, pending = self.prepare_fractional_sell_fill()
        # Positive drift keeps the stricter three-cent bound even for a sell.
        self.a.update(cash="1980.06", equity="1980.06")
        with self.assertRaisesRegex(SafetyError, "does not explain observed cash"):
            cycle(self.client, self.directory, drain, True)
        self.assertEqual(load(self.directory / "state.json")["pending"], pending)

    def test_invalid_or_out_of_limit_fill_does_not_clear_pending_intent(self):
        cycle(self.client, self.directory, self.policy, True)
        pending = load(self.directory / "state.json")["pending"]
        for average in (0, -1, 101):
            self.a.update(cash=str(2000 - average), equity=str(2100 - average))
            self.client.positions.return_value = [dict(symbol="SPY", side="long", qty="1",
                market_value="100", avg_entry_price="100", current_price="100")]
            order = dict(client_order_id=pending["client_id"], symbol="SPY", side="buy",
                         status="filled", filled_qty="1", filled_avg_price=str(average))
            self.client.orders.side_effect = lambda status="open": [order] if status == "all" else []
            with self.assertRaisesRegex(SafetyError, "Fill violates"):
                cycle(self.client, self.directory, self.policy, True)
            self.assertEqual(load(self.directory / "state.json")["pending"], pending)
        self.assertEqual(self.client.submit.call_count, 1)

    def test_drawdown_latch_persists_when_data_fetch_fails(self):
        cycle(self.client, self.directory, self.policy, False)
        state = load(self.directory / "state.json")
        state.update(tracked_cash=1700, tracked_quantities={"SPY": "3"}, peak=2100,
                     entries={"SPY": state["last_bar"]})
        atomic_json(self.directory / "state.json", state)
        self.a.update(cash="1700", equity="1900")
        self.client.positions.return_value = [dict(symbol="SPY", side="long", qty="3",
            market_value="200", avg_entry_price="100", current_price=str(200 / 3))]
        self.client.bars.side_effect = SafetyError("data unavailable")
        with self.assertRaisesRegex(SafetyError, "data unavailable"):
            cycle(self.client, self.directory, self.policy, True)
        self.assertTrue(load(self.directory / "state.json")["halted"])
        self.client.submit.assert_not_called()

    def risk_state(self, current_price):
        market_value = 4 * current_price
        self.a.update(cash="1600", equity=str(1600 + market_value))
        self.client.positions.return_value = [dict(
            symbol="SPY", side="long", qty="4", market_value=str(market_value),
            avg_entry_price="100", current_price=str(current_price))]
        atomic_json(self.directory / "state.json", {
            "account_hash": account_hash(self.a), "peak": 2000, "day": "2023-01-12",
            "day_start": 2000, "daily_halt": False, "halted": False,
            "orders_today": 1, "entries": {"SPY": "2023-01-12 16:00:00+00:00"},
            "last_bar": "2023-01-12 16:00:00+00:00", "pending": None,
            "benchmark_start": 100, "initial_equity": 2000, "modeled_cost": 0,
            "tracked_quantities": {"SPY": "4"}, "tracked_cash": 1600,
            "last_equity": 2000, "max_drawdown": 0,
        })

    def test_risk_watch_exits_without_waiting_for_a_new_bar(self):
        self.risk_state(95)
        self.client.bars.side_effect = AssertionError("risk watch must not fetch bars")
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        submitted = self.client.submit.call_args.args[0]
        self.assertEqual((submitted.symbol, submitted.side, str(submitted.qty)),
                         ("SPY", "sell", "4.000000000"))
        self.client.bars.assert_not_called()
        state = load(self.directory / "state.json")
        self.assertEqual(state["pending"]["side"], "sell")
        self.assertIn('"event": "risk_watch"',
                      (self.directory / "journal.jsonl").read_text())

    def test_risk_watch_holds_healthy_position_without_market_data(self):
        self.risk_state(99)
        self.client.bars.side_effect = AssertionError("risk watch must not fetch bars")
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        self.client.submit.assert_not_called()
        self.client.bars.assert_not_called()
        self.assertIsNone(load(self.directory / "state.json")["pending"])


    def test_watchdog_calendar_backstop_without_market_history(self):
        self.risk_state(99)
        state = load(self.directory / "state.json")
        state["entries"]["SPY"] = "2023-01-03 16:00:00+00:00"
        atomic_json(self.directory / "state.json", state)
        self.client.bars.side_effect = AssertionError("watchdog cannot depend on historical bars")
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        self.assertEqual(self.client.submit.call_args.args[0].side, "sell")
        self.assertIn("SPY", load(self.directory / "state.json")["exit_due"])

    def test_expired_sell_remains_due_and_retries_only_in_new_slot(self):
        self.risk_state(95)
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        initial = self.client.submit.call_args.args[0]
        pending = load(self.directory / "state.json")["pending"]
        terminal = dict(client_order_id=pending["client_id"], symbol="SPY",
                        side="sell", status="expired", filled_qty="0", filled_avg_price=None)
        self.a.update(cash="1600", equity="2000")
        self.client.positions.return_value = [dict(symbol="SPY", side="long", qty="4",
            market_value="400", avg_entry_price="100", current_price="100")]
        self.client.orders.side_effect = lambda status="open": [terminal] if status == "all" else []
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        self.assertEqual(self.client.submit.call_count, 1)
        self.assertIsNone(load(self.directory / "state.json")["pending"])
        self.assertIn("SPY", load(self.directory / "state.json")["exit_due"])
        self.wall += timedelta(minutes=1)
        self.mock_time.now.return_value = self.wall
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        retry = self.client.submit.call_args.args[0]
        self.assertEqual(self.client.submit.call_count, 2)
        self.assertNotEqual(initial.client_id, retry.client_id)
        self.assertEqual((retry.symbol, retry.side), ("SPY", "sell"))

    def test_rejected_sell_fails_closed_instead_of_resubmitting(self):
        self.risk_state(95)
        cycle(self.client, self.directory, self.policy, True, risk_only=True)
        pending = load(self.directory / "state.json")["pending"]
        terminal = dict(client_order_id=pending["client_id"], symbol="SPY",
                        side="sell", status="rejected", filled_qty="0", filled_avg_price=None)
        self.client.orders.side_effect = lambda status="open": [terminal] if status == "all" else []
        with self.assertRaisesRegex(SafetyError, "Rejected exit requires review"):
            cycle(self.client, self.directory, self.policy, True, risk_only=True)
        self.assertEqual(self.client.submit.call_count, 1)
        self.assertEqual(load(self.directory / "state.json")["pending"], pending)


if __name__ == "__main__": unittest.main()
