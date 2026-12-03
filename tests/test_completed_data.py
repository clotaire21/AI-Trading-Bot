"""Regression coverage for incomplete and sparse free-feed observations."""
from datetime import timedelta
import unittest

from bot.data import align_completed
from helpers import frames


class CompletedBarTests(unittest.TestCase):
    def setUp(self):
        self.data = frames(20, True)
        self.index = self.data["SPY"].index
        self.cutoff = self.index[-1] + timedelta(hours=1)

    def test_incomplete_bar_is_removed_before_comparing_symbols(self):
        self.data["IWM"] = self.data["IWM"].iloc[:-1]
        aligned = align_completed(self.data, self.index[-1] + timedelta(minutes=10))
        for frame in aligned.values():
            self.assertTrue(frame.index.equals(self.index[:-1]))

    def test_small_old_gap_uses_only_observed_common_prices(self):
        missing = self.index[10]
        self.data["IWM"] = self.data["IWM"].drop(missing)
        aligned = align_completed(self.data, self.cutoff)
        for symbol, frame in aligned.items():
            self.assertNotIn(missing, frame.index)
            self.assertEqual(len(frame), len(self.index)-1)
            self.assertTrue(frame.equals(self.data[symbol].loc[frame.index]))

    def test_latest_or_previous_completed_gap_blocks(self):
        for offset in (-1, -2):
            data = dict(self.data)
            data["QQQ"] = data["QQQ"].drop(self.index[offset])
            with self.assertRaisesRegex(ValueError, "Missing recent completed"):
                align_completed(data, self.cutoff)

    def test_material_holes_block(self):
        self.data["IWM"] = self.data["IWM"].drop(self.index[:10])
        with self.assertRaisesRegex(ValueError, "missing-bar threshold"):
            align_completed(self.data, self.cutoff)

    def test_invalid_prices_are_not_hidden_by_alignment(self):
        self.data["IWM"].loc[self.index[0], "Close"] = -1
        with self.assertRaises(ValueError):
            align_completed(self.data, self.cutoff)
