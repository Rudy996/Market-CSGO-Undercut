"""
Модуль для работы с API market.csgo.com
"""
import requests
import time
from typing import Dict, List, Optional


class MarketAPI:
    """Клиент для работы с Market.CSGO и Rust.TM API"""
    
    MARKETPLACES = {
        "market_csgo": "https://market.csgo.com/api/v2",
        "rust_tm": "https://rust.tm/api/v2"
    }
    
    def __init__(self, api_key: str, marketplace: str = "market_csgo"):
        """
        Инициализация клиента API

        Args:
            api_key: API ключ для доступа к market.csgo.com или rust.tm
            marketplace: идентификатор маркетплейса ('market_csgo' или 'rust_tm')
        """
        self.api_key = api_key
        self.marketplace = marketplace
        self.BASE_URL = self.MARKETPLACES.get(marketplace, self.MARKETPLACES["market_csgo"])
        self.session = requests.Session()
        self._account_currency: str = ""   # валюта аккаунта (кэш)
        self._rates: Dict = {}             # курсы из exchange-rates
        self._rates_ts: float = 0.0
        # Колбэк алертов владельцу: f(text: str) -> None (Telegram и т.п.)
        self.alert_callback = None
        # После 403/429 не дёргаем API до этого момента (unix time)
        self._blocked_until: float = 0.0
        self._last_alert_ts: float = 0.0

    # ------------------------------------------------------------- валюта
    def get_account_currency(self) -> str:
        """
        Валюта аккаунта (USD, RUB, ...). Кэшируется после первого запроса.

        Returns:
            Код валюты аккаунта
        """
        if self._account_currency:
            return self._account_currency
        res = self.get_balance()
        if res.get("success", False):
            self._account_currency = res.get("currency", "USD")
        else:
            self._account_currency = "USD"
        return self._account_currency

    def get_usd_rate(self) -> float:
        """
        Курс USD -> валюта аккаунта (например, 1$ = 86.27 RUB). Кэш 10 минут.

        Returns:
            Курс (1.0 для USD-аккаунтов)
        """
        cur = self.get_account_currency()
        if cur == "USD":
            return 1.0
        import time as _t
        if _t.time() - self._rates_ts > 600 or not self._rates:
            res = self.get_exchange_rates()
            if res.get("success", False):
                self._rates = {
                    f"{r['from']}->{r['to']}": float(r["rate"])
                    for r in res.get("data", [])
                }
                self._rates_ts = _t.time()
        rate = self._rates.get(f"USD->{cur}")
        return rate if rate else 1.0

    def from_acct(self, amount: float) -> float:
        """Сумма в валюте аккаунта -> USD."""
        rate = self.get_usd_rate()
        return amount / rate if rate else amount

    def to_acct(self, usd: float) -> float:
        """USD -> сумма в валюте аккаунта."""
        return usd * self.get_usd_rate()
    
    def _make_request(self, endpoint: str, params: Optional[Dict] = None, max_retries: int = 3) -> Dict:
        """
        Выполнить запрос к API с повторными попытками при ошибках
        
        Args:
            endpoint: Конечная точка API
            params: Дополнительные параметры запроса
            max_retries: Максимальное количество попыток
        
        Returns:
            Ответ API в виде словаря
        """
        if params is None:
            params = {}
        
        params['key'] = self.api_key
        
        url = f"{self.BASE_URL}/{endpoint}"
        retry_delay = 10  # секунд
        
        for attempt in range(max_retries):
            try:
                response = self.session.get(url, params=params, timeout=10)
                
                # Отладка: выводим URL запроса для set-price
                if endpoint == "set-price":
                    print(f"[DEBUG] Полный URL запроса: {response.url}")
                
                response.raise_for_status()
                return response.json()
                
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                # Ошибки таймаута или соединения - пробуем еще раз
                if attempt < max_retries - 1:
                    print(f"⚠️  Ошибка соединения: {e}")
                    print(f"⏳ Жду {retry_delay} секунд перед повторной попыткой ({attempt + 2}/{max_retries})...")
                    time.sleep(retry_delay)
                    continue
                else:
                    print(f"❌ Ошибка при запросе к API после {max_retries} попыток: {e}")
                    return {"success": False, "error": str(e)}
                    
            except requests.exceptions.RequestException as e:
                # Другие ошибки (например, 404, 500) - не повторяем
                print(f"Ошибка при запросе к API: {e}")
                return {"success": False, "error": str(e)}
    
    def get_my_inventory(self) -> Dict:
        """
        Получить список предметов, доступных для продажи
        
        Returns:
            Словарь с информацией о предметах
        """
        return self._make_request("my-inventory")
    
    def get_items_on_sale(self) -> Dict:
        """
        Получить список предметов на продаже (только активные, не проданные)
        
        Returns:
            Словарь с предметами на продаже
        """
        # v=2 - использовать новую версию API
        # Получаем только предметы, которые активно продаются (status != 2)
        response = self._make_request("items", params={"v": "2"})
        
        # Фильтруем только активные предметы (не проданные)
        if response.get("success", False) and "items" in response:
            all_items = response["items"]
            print(f"[DEBUG] Всего предметов получено от API: {len(all_items)}")

            # Переоценить можно только предметы со status=1 (активно на продаже).
            # status=2 — продан, status=7 — в расчётах/на выводе (set-price вернёт not found)
            active_items = [i for i in all_items if str(i.get("status", "")) == "1"]
            skipped = len(all_items) - len(active_items)
            if skipped:
                print(f"[DEBUG] Пропущено предметов не на продаже (status!=1): {skipped}")

            response["items"] = active_items

        return response

    def price_divisor(self) -> int:
        """
        Множитель цен API для валюты аккаунта:
        USD — цены с 3 знаками (x1000), остальные валюты — 2 знака (x100).

        Returns:
            Делитель/множитель (1000 или 100)
        """
        return 1000 if self.get_account_currency() == "USD" else 100
    
    def get_price_list(self, market_hash_name: str) -> Dict:
        """
        Получить список цен для конкретного предмета
        
        Args:
            market_hash_name: Название предмета на рынке
        
        Returns:
            Словарь с ценами
        """
        return self._make_request("search-item-by-hash-name", 
                                 params={"hash_name": market_hash_name})
    
    def get_best_offer_for_item(self, market_hash_name: str) -> Dict:
        """
        Получить лучшее предложение для конкретного предмета
        
        Args:
            market_hash_name: Название предмета на рынке
        
        Returns:
            Словарь с информацией о лучшем предложении
        """
        result = self._make_request("search-item-by-hash-name", 
                                    params={"hash_name": market_hash_name})
        return result
    
    def set_price(self, item_id: str, price: float, currency: str = "") -> Dict:
        """
        Установить цену для предмета

        Args:
            item_id: ID предмета
            price: Новая цена в валюте аккаунта
            currency: Валюта (по умолчанию — валюта аккаунта)

        Returns:
            Результат операции
        """
        # Множитель зависит от валюты аккаунта: USD x1000, остальные x100
        if not currency:
            currency = self.get_account_currency()
        price_formatted = int(round(price * (1000 if currency == "USD" else 100)))

        params = {
            "item_id": item_id,
            "price": price_formatted,
            "cur": currency
        }
        print(f"[DEBUG] Отправляем в set-price:")
        print(f"  - item_id: {item_id}")
        print(f"  - price (валюта аккаунта {currency}): {price:.3f}")
        print(f"  - price (форматированная): {price_formatted}")
        print(f"  - currency: {currency}")

        return self._make_request("set-price", params=params)
    
    def ping(self) -> Dict:
        """
        Пинг для активации продаж (новая версия API)
        
        Returns:
            Результат операции
        """
        return self._make_request("ping-new", params={"v": "2"})
    
    def get_balance(self) -> Dict:
        """
        Получить баланс аккаунта

        Returns:
            Информация о балансе
        """
        return self._make_request("get-money")

    def get_exchange_rates(self) -> Dict:
        """
        Получить курсы валют (в т.ч. USD -> RUB)

        Returns:
            Список курсов
        """
        return self._make_request("exchange-rates")

