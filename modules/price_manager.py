"""
Модуль для управления ценами и перебивания
"""
import json
import time
from typing import Dict, List, Optional, Tuple
from modules.api_client import MarketAPI
from modules.config_manager import ConfigManager


class ItemInfo:
    """Информация о предмете на продаже"""
    
    def __init__(self, item_id: str, market_hash_name: str, current_price: float, 
                 best_price: float, position: int, second_price: Optional[float] = None,
                 sold_units: int = 0):
        self.item_id = item_id
        self.market_hash_name = market_hash_name
        self.current_price = current_price
        self.best_price = best_price
        self.position = position
        # Лучшая цена КОНКУРЕНТА (без наших лотов), None — конкурентов нет.
        # Используется режимом «следовать за лидером»: когда мы №1 и конкурент
        # поднял цену, поднимаемся до second_price - шаг.
        self.second_price = second_price
        # Сколько наших лотов этого названия скупили с прошлой итерации
        # (для режима спроса «скупают — поднимаем цену»).
        self.sold_units = sold_units
    
    def __repr__(self):
        return (f"ItemInfo(id={self.item_id}, name={self.market_hash_name}, "
                f"current_price=${self.current_price:.3f}, best_price=${self.best_price:.3f}, "
                f"position={self.position})")


class PriceManager:
    """Управление ценами и автоматическое перебивание"""
    
    def __init__(self, api: MarketAPI, config: ConfigManager):
        """
        Инициализация менеджера цен

        Args:
            api: Клиент API
            config: Менеджер конфигурации
        """
        self.api = api
        self.config = config
        # Опциональный колбэк подтверждения смены цены: f(item, new_price) -> bool.
        # Если задан, вызывается вместо ручного ввода (используется Telegram-ботом
        # для режима одобрения). Вернув False, смена цены отклоняется.
        self.confirm_callback = None
        # Состояние режима спроса: сколько наших лотов по каждому названию было
        # на прошлой итерации. Если стало меньше — лоты скупили → поднимаем цену.
        # Персистентно в demand_state.json (переживает перезапуск).
        self._state_path = "demand_state.json"
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                self._lot_counts: Dict[str, int] = json.load(f)
        except Exception:
            self._lot_counts = {}
    
    def get_my_items_info(self) -> List[ItemInfo]:
        """
        Получить информацию о всех моих предметах на продаже
        
        Returns:
            Список с информацией о предметах
        """
        items_info = []
        
        # Получаем список предметов на продаже
        my_items_response = self.api.get_items_on_sale()
        
        if not my_items_response.get("success", False):
            print(f"Ошибка при получении списка предметов на продаже: {my_items_response.get('error', 'неизвестная ошибка')}")
            return items_info
        
        my_items = my_items_response.get("items", [])
        
        if not my_items:
            print("У вас нет предметов на продаже")
            return items_info
        
        print(f"Найдено {len(my_items)} предмет(ов) на продаже\n")
        
        # Обрабатываем каждый предмет
        own_prices_by_name: Dict[str, List[float]] = {}
        own_ids_by_name: Dict[str, set] = {}
        for item in my_items:
            own_prices_by_name.setdefault(item.get("market_hash_name", ""), []).append(
                float(item.get("price", 0))
            )
            own_ids_by_name.setdefault(item.get("market_hash_name", ""), set()).add(
                item.get("item_id", "")
            )

        # Режим спроса: сколько лотов было по каждому названию на прошлой итерации
        demand_on = bool(self.config.config.get("demand_raise", False))
        sold_by_name: Dict[str, int] = {}
        if demand_on:
            for name, prices in own_prices_by_name.items():
                prev = self._lot_counts.get(name)
                if prev is not None and prev > len(prices):
                    sold_by_name[name] = prev - len(prices)

        for item in my_items:
            item_id = item.get("item_id", "")
            market_hash_name = item.get("market_hash_name", "")

            # Цена в валюте аккаунта -> переводим в USD для внутренней логики
            price_acct = float(item.get("price", 0))
            current_price = self.api.from_acct(price_acct)

            # Получаем информацию о лучшей цене для этого предмета
            print(f"Запрашиваю цены для: {market_hash_name}...")
            price_info = self.api.get_best_offer_for_item(market_hash_name)

            position = None
            raw_best_price = None
            second_price = None
            if price_info.get("success", False) and price_info.get("data"):
                # Находим лучшую цену продажи (самую низкую) из списка предложений
                offers = price_info.get("data", [])

                if offers:
                    # Первое предложение - это лучшая цена продажи
                    # API возвращает цены в валюте аккаунта:
                    # USD — умноженные на 1000, другие валюты — на 100
                    raw_best_price = offers[0].get("price", 0)
                    best_price = self.api.from_acct(float(raw_best_price) / self.api.price_divisor())
                    print(f"  ✓ Лучшая цена продажи: ${best_price:.3f}")

                    # Реальная позиция: сколько офферов дешевле нашего
                    position = sum(1 for o in offers if o.get("price", 0) < price_acct * self.api.price_divisor()) + 1

                    # Лучший оффер КОНКУРЕНТА (исключая наши лоты).
                    # В ответе get-best-offer нет item_id — фильтруем по цене:
                    # строим Counter(raw_price) из наших лотов и пропускаем
                    # совпадающие офферы (по одному на каждый наш лот).
                    # Также пропускаем выбросы: оффер в > max_ratio раз дороже
                    # предыдущего не-нашего считаем спекулянтом (защита от
                    # каскада, когда на рынке один конкурент с абсурдной ценой).
                    from collections import Counter
                    div = self.api.price_divisor()
                    own_raw_counts = Counter(
                        int(round(p * div))
                        for p in own_prices_by_name.get(market_hash_name, [])
                    )
                    max_ratio = float(self.config.config.get("follow_max_ratio", 1.5))
                    prev_competitor_raw = None
                    for o in offers:
                        o_raw = int(o.get("price", 0))
                        if own_raw_counts.get(o_raw, 0) > 0:
                            own_raw_counts[o_raw] -= 1
                            continue
                        # Защита от выброса: если скачок между соседними
                        # не-нашими офферами больше чем в max_ratio раз,
                        # предыдущий (более низкий) и есть разумный "рынок".
                        if prev_competitor_raw is not None and o_raw > prev_competitor_raw * max_ratio:
                            second_price = self.api.from_acct(float(prev_competitor_raw) / div)
                            print(f"  ⚠️ Пропускаю выброс {o_raw/div:.2f} (×{o_raw/prev_competitor_raw:.1f} от {prev_competitor_raw/div:.2f})")
                            break
                        prev_competitor_raw = o_raw
                        # Ещё одна защита: оффер в > max_ratio раз дороже
                        # НАШЕЙ текущей цены — спекулянт, не подтягиваемся.
                        our_raw = int(round(price_acct * div))
                        if our_raw > 0 and o_raw > our_raw * max_ratio:
                            print(f"  ⚠️ Единственный конкурент {o_raw/div:.2f} > нашей ×{max_ratio} ({our_raw * max_ratio / div:.2f}) — не подтягиваюсь")
                            second_price = None
                            break
                        second_price = self.api.from_acct(float(o_raw) / div)
                        break
                else:
                    best_price = current_price
                    print(f"  ⚠️  Не найдены предложения на продажу")
            else:
                print(f"  ⚠️  Не удалось получить цены для {market_hash_name}")
                best_price = current_price

            # Определяем позицию (если не посчитали по офферам)
            if position is None:
                position = self._calculate_position(current_price, best_price)

            # Наша же минимальная цена по этому названию (в валюте аккаунта)
            own_min = min(own_prices_by_name.get(market_hash_name, [price_acct]))

            # Выводим информацию о нашем предмете
            print(f"  Наша цена: ${current_price:.3f}")
            if position == 1:
                print(f"  Позиция: #{position} 🥇 (Лучшая цена!)")
            else:
                print(f"  Позиция: #{position} (не первый)")

            # Защита от каскада: если лучший оффер — наша же другая копия этого
            # предмета (own_min не дороже лучшей цены рынка), перебивать нельзя —
            # уронили бы цену сами себе. Считаем позицию 1 (мы уже дешевле всех).
            if position != 1 and raw_best_price is not None and own_min * self.api.price_divisor() <= raw_best_price:
                print(f"  ℹ️ Лучший оффер — наша же копия этого предмета, пропускаю")
                position = 1
                best_price = current_price
            print()
            
            item_info = ItemInfo(
                item_id=item_id,
                market_hash_name=market_hash_name,
                current_price=current_price,
                best_price=best_price,
                position=position,
                second_price=second_price,
                sold_units=sold_by_name.get(market_hash_name, 0)
            )
            
            items_info.append(item_info)
            
            # Небольшая задержка между запросами
            time.sleep(0.5)

        # Сохраняем текущее количество лотов для следующей итерации
        # (сравнение «сколько скупили» произойдёт на следующем проходе)
        if demand_on:
            new_counts = {name: len(prices) for name, prices in own_prices_by_name.items()}
            self._lot_counts = new_counts
            try:
                with open(self._state_path, "w", encoding="utf-8") as f:
                    json.dump(self._lot_counts, f, indent=2, ensure_ascii=False)
            except Exception as e:
                print(f"⚠️ Не удалось сохранить demand_state.json: {e}")
        
        return items_info
    
    def _calculate_position(self, current_price: float, best_price: float) -> int:
        """
        Вычислить позицию предмета (1 = самый первый, 2+ = не первый)
        
        Args:
            current_price: Текущая цена предмета
            best_price: Лучшая цена на рынке
        
        Returns:
            Позиция предмета
        """
        # Если наша цена меньше или равна лучшей, мы первые
        # Используем небольшую погрешность для сравнения float чисел
        if current_price <= best_price:
            return 1
        else:
            # Примерная позиция (чем больше разница, тем дальше от первого места)
            # Каждый $0.01 разницы = примерно 1 позиция
            position_diff = int((current_price - best_price) / 0.01) + 1
            return max(2, position_diff)
    
    def should_update_price(self, item: ItemInfo) -> Tuple[bool, Optional[float]]:
        """
        Определить, нужно ли обновить цену для предмета
        
        Args:
            item: Информация о предмете
        
        Returns:
            Кортеж (нужно ли обновить, новая цена)
        """
        # Шаг перебивания хранится в USD (стандарт внутренней логики).
        step = float(self.config.config.get("undercut_step", 0.01))

        # Если мы уже первые, проверяем возможность подтянуть цену вверх
        if item.position == 1:
            # Режим «подтянуть цену к ближайшему конкуренту»:
            # если наш лот №1, но между нашей ценой и ценой ближайшего конкурента
            # образовался разрыв больше follow_gap_threshold_rub (по умолчанию 100 руб),
            # мы поднимаем свою цену до: [цена ближайшего конкурента] - step
            if self.config.config.get("follow_leader", False) and item.second_price is not None:
                follow_target = round(item.second_price - step, 4)
                if follow_target > item.current_price + 1e-9:
                    current_acct = self.api.to_acct(item.current_price)
                    target_acct = self.api.to_acct(follow_target)
                    competitor_acct = self.api.to_acct(item.second_price)
                    gap_rub = competitor_acct - current_acct
                    threshold_rub = float(self.config.config.get("follow_gap_threshold_rub", 100.0))

                    if gap_rub >= threshold_rub:
                        print(f"  📈 Подтягиваю цену к конкуренту (зазор {gap_rub:.2f} >= {threshold_rub:.2f} {self.api.get_account_currency()}): "
                              f"{item.market_hash_name} "
                              f"${item.current_price:.3f} → ${follow_target:.3f} "
                              f"(≈ {current_acct:.2f} → {target_acct:.2f} {self.api.get_account_currency()}) "
                              f"(конкурент: {competitor_acct:.2f} {self.api.get_account_currency()})")
                        return True, follow_target
                    else:
                        print(f"  ℹ️ {item.market_hash_name}: на 1 месте, зазор до конкурента {gap_rub:.2f} {self.api.get_account_currency()} < порога {threshold_rub:.2f}")

            # Режим спроса «скупают — поднимаем цену»: если наши лоты скупили
            # с прошлой итерации и конкурентов нет (или мы уже дешевле всех),
            # поднимаем цену — товар в дефиците у нас.
            if self.config.config.get("demand_raise", False) and item.sold_units > 0:
                # Новая цена: не выше (лучшая цена конкурента − шаг), чтобы
                # остаться дешевле конкурента. Нет конкурентов — плюс N%.
                if item.second_price is not None:
                    cap = round(item.second_price - step, 4)
                else:
                    pct = float(self.config.config.get("demand_raise_pct", 10))
                    cap = round(item.current_price * (1 + pct / 100), 4)
                # Шаг подъёма: минимум (шаг перебивания) и N% от текущей цены
                pct_step = float(self.config.config.get("demand_step_pct", 5))
                step_pct = max(step, round(item.current_price * pct_step / 100, 4))
                raise_target = min(round(item.current_price + step_pct, 4), cap)
                if raise_target > item.current_price + 1e-9:
                    print(f"  🔥 Спрос: скупили {item.sold_units} лотов "
                          f"{item.market_hash_name}, поднимаю цену "
                          f"${item.current_price:.3f} → ${raise_target:.3f} "
                          f"(≈ {self.api.to_acct(item.current_price):.2f} → {self.api.to_acct(raise_target):.2f} {self.api.get_account_currency()}) "
                          f"(потолок: ${cap:.3f})")
                    return True, raise_target
            return False, None

        # Шаг перебивания хранится в USD (стандарт внутренней логики).
        # Пример: step $0.0001 ≈ 1 копейка при курсе ~86 ₽/$
        step = float(self.config.config.get("undercut_step", 0.01))
        new_price = round(item.best_price - step, 4)
        
        # Проверяем минимальную цену
        min_price = self.config.get_min_price(item.market_hash_name)
        
        if min_price is not None:
            if new_price < min_price:
                print(f"❌ {item.market_hash_name}: новая цена ${new_price:.3f} (≈ {self.api.to_acct(new_price):.2f} {self.api.get_account_currency()}) "
                      f"ниже минимальной ${min_price:.3f} (≈ {self.api.to_acct(min_price):.2f} {self.api.get_account_currency()})")
                return False, None
        
        # Если новая цена такая же или выше текущей, не обновляем
        if new_price >= item.current_price:
            return False, None
        
        return True, new_price
    
    def update_item_price(self, item: ItemInfo, new_price: float, auto_confirm: bool = False) -> bool:
        """
        Обновить цену предмета
        
        Args:
            item: Информация о предмете
            new_price: Новая цена
            auto_confirm: Автоматическое подтверждение без запроса
        
        Returns:
            True если успешно, False если нет
        """
        print(f"\n🔄 Планируется обновить цену для {item.market_hash_name}:")
        print(f"   Текущая цена: ${item.current_price:.3f}")
        print(f"   Новая цена: ${new_price:.3f}")
        print(f"   Разница: ${item.current_price - new_price:.3f}")
        
        if self.confirm_callback is not None:
            # Режим одобрения: решение принимает владелец (напр., кнопкой в Telegram)
            if not self.confirm_callback(item, new_price):
                print(f"❌ Обновление отклонено для {item.market_hash_name}")
                return False
        elif not auto_confirm:
            confirm = input("\n⚠️  ВНИМАНИЕ! Продолжить? (yes/no): ").strip().lower()
            if confirm not in ['yes', 'y', 'да']:
                print("❌ Обновление отменено")
                return False

        # Логика работает в USD, API принимает валюту аккаунта — конвертируем
        # Цена отправляется в целых единицах API (x100/x1000), поэтому шаг в USD
        # конвертируем в валюту аккаунта и округляем до точности API (0.01 для RUB)
        price_acct = round(self.api.to_acct(new_price), 2 if self.api.price_divisor() == 100 else 3)

        # Пытаемся обновить цену с повторными попытками при ошибке "too_often"
        max_retries = 3
        retry_delay = 10  # секунд

        for attempt in range(max_retries):
            if attempt > 0:
                print(f"⏳ Попытка {attempt + 1}/{max_retries}...")

            response = self.api.set_price(item.item_id, price_acct)

            if response.get("success", False):
                print(f"✅ {item.market_hash_name}: цена обновлена на ${new_price:.3f} (≈ {price_acct:.2f} {self.api.get_account_currency()})")
                print(f"⚠️  ПРОВЕРЬТЕ НА САЙТЕ, что цена установлена правильно!")
                return True
            
            error = response.get("error", "Неизвестная ошибка")
            
            # Если ошибка "too_often" и это не последняя попытка - ждем и пробуем снова
            if error == "too_often" and attempt < max_retries - 1:
                print(f"⚠️  Слишком частые запросы. Жду {retry_delay} секунд перед повторной попыткой...")
                time.sleep(retry_delay)
                continue
            
            # Для других ошибок или если это последняя попытка
            print(f"❌ Ошибка при обновлении цены: {error}")
            if attempt == max_retries - 1:
                print(f"❌ Превышено количество попыток ({max_retries})")
            print(f"[DEBUG] Полный ответ API: {response}")
            return False
        
        return False
    
    def process_all_items(self, auto_confirm: bool = False) -> Dict:
        """
        Обработать все предметы и обновить цены где необходимо
        
        Args:
            auto_confirm: Автоматическое подтверждение без запроса
        
        Returns:
            Статистика обработки
        """
        items = self.get_my_items_info()
        
        stats = {
            "total": len(items),
            "updated": 0,
            "skipped": 0,
            "first_position": 0,
            "below_min": 0
        }
        
        for item in items:
            should_update, new_price = self.should_update_price(item)

            if should_update:
                if self.update_item_price(item, new_price, auto_confirm):
                    stats["updated"] += 1
                else:
                    stats["skipped"] += 1
            else:
                if item.position == 1:
                    stats["first_position"] += 1
                    print(f"  ✓ {item.market_hash_name} - УЖЕ НА ПЕРВОМ МЕСТЕ")
                else:
                    stats["skipped"] += 1
                    min_price = self.config.get_min_price(item.market_hash_name)
                    step = float(self.config.config.get("undercut_step", 0.01))
                    if min_price and (item.best_price - step) < min_price:
                        stats["below_min"] += 1
        
        return stats

