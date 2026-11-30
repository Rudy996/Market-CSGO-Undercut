import sys, unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class TestOwnCopyFilter(unittest.TestCase):
    """get-best-offer does NOT return offer ids. Own lots must therefore be excluded
    by matching raw prices, otherwise our own first lot is treated as a competitor
    and second_price collapses to our own price."""

    def test_own_lot_is_not_counted_as_competitor(self):
        own_prices = [1.0, 2.0]
        offers = [{"price": 1.0}, {"price": 2.0}, {"price": 3.0}]
        counter = Counter(int(round(p * 100)) for p in own_prices)
        competitors = []
        for o in offers:
            k = int(round(o["price"] * 100))
            if counter.get(k):
                counter[k] -= 1
            else:
                competitors.append(o["price"])
        self.assertEqual(sorted(competitors), [3.0])


if __name__ == "__main__":
    unittest.main()
