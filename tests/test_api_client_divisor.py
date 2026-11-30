import sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from modules.api_client import MarketAPI


class TestPriceDivisor(unittest.TestCase):
    """The x100 / x1000 divisor is the single most damaging constant in this bot:
    a wrong value makes the bot undercut its own copies by 10x.

    price_divisor() delegates to get_account_currency(), which caches the value
    in _account_currency, so the cache is primed directly here (no API calls).
    """

    def _api(self, currency):
        api = MarketAPI.__new__(MarketAPI)
        api._account_currency = currency
        return api

    def test_rub_account_uses_x100(self):
        self.assertEqual(self._api("RUB").price_divisor(), 100)

    def test_usd_account_uses_x1000(self):
        self.assertEqual(self._api("USD").price_divisor(), 1000)

    def test_eur_account_uses_x100(self):
        self.assertEqual(self._api("EUR").price_divisor(), 100)


if __name__ == "__main__":
    unittest.main()
