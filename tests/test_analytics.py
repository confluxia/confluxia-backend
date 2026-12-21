import unittest

from confluxia.analytics import epoch_of, miner_alpha, results


class AnalyticsTests(unittest.TestCase):
    def test_epoch_grid(self):
        # An epoch holds the blocks after the previous closing block, up to its own.
        for block, closing in ((1000, 1000), (999, 1000), (641, 1000), (640, 640), (1001, 1360)):
            self.assertEqual(epoch_of(block, 1000, 360), closing, block)

    def test_unrecorded_epoch_has_no_results(self):
        self.assertEqual(results(None, None), (None, None))

    def test_stored_weights_win(self):
        stored = {"scores": [{"hotkey": "a", "owed_wei": "5"}], "weights": [{"hotkey": "a", "weight": 0.25}]}
        self.assertEqual(results({"unused": 1}, stored), ({"a": {"owed_wei": 5}}, {"a": 0.25}))

    def test_miner_alpha_leaves_out_dividends(self):
        def neuron(incentive, dividends, emission):
            return {"incentive": incentive, "dividends": dividends, "emission_rao": emission}
        # The validator's emission is mostly dividends. Its miner part is what the other miner did not get.
        chain = {"validator": neuron(65315, 65535, 294_707), "miner": neuron(219, 0, 493)}
        self.assertEqual(miner_alpha(chain, 147_600), {"miner": 493, "validator": 147_107})
        self.assertEqual(miner_alpha(chain, None), {})
        old = {h: {**n, "dividends": None} for h, n in chain.items()}
        self.assertEqual(miner_alpha(old, 147_600), {"validator": 147_106, "miner": 493})
