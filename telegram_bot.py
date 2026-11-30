"""
Telegram-интерфейс для бота перебивания цен на market.csgo.com

Запуск: python telegram_bot.py
Доступ разрешён ТОЛЬКО пользователю с Telegram ID из config.json (allowed_user_ids).

Команды:
    /start, /help          — справка
    /status                — баланс, состояние автоперебивания, статистика
    /items                 — предметы на продаже (позиция, цены)
    /minprice              — интерактивная установка мин. цены
    /interval <сек>        — интервал проверки
    /step <сумма>          — шаг перебивания ($, по умолчанию 0.01)
    /auto on|off           — вкл/выкл автоматическое перебивание
    /run                   — разовый проход перебивания
    /settings              — все текущие настройки
    /apikey <ключ>         — сменить API ключ market.csgo.com
    /token <ключ>          — сменить токен Telegram-бота (после перезапуска)
    /ping                  — проверить соединение с market.csgo.com
"""
import asyncio
import json
import threading
import time
import sys
from typing import Optional, List

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters
)

from modules.api_client import MarketAPI
from modules.config_manager import ConfigManager
from modules.price_manager import PriceManager

CONFIG_PATH = "config.json"
DEFAULT_ALLOWED = [1048379501]  # владельцу разрешено всегда, даже если не указан в конфиге
SUPPORTED_CURRENCIES = ["USD", "RUB", "EUR", "UAH", "KZT"]  # для /currency


# ---------------------------------------------------------------------------
# Перехват print из модулей: лог в консоль + буфер для отправки в Telegram
# ---------------------------------------------------------------------------
class OutputTee:
    """Дублирует stdout в консоль и в кольцевой буфер (для авто-режима)."""

    def __init__(self):
        self._original = sys.stdout
        self._buffer: List[str] = []
        self._capture = False

    def write(self, text: str):
        self._original.write(text)
        if self._capture:
            self._buffer.append(text)

    def flush(self):
        self._original.flush()

    def start_capture(self):
        self._buffer = []
        self._capture = True

    def stop_capture(self) -> str:
        self._capture = False
        return "".join(self._buffer)


def esc(s) -> str:
    """Экранирование для Telegram MarkdownV2."""
    if not isinstance(s, str):
        s = str(s)
    for ch in "_*[]()~`>#+-=|{}.!":
        s = s.replace(ch, "\\" + ch)
    return s


class UndercutBot:
    """Состояние и логика Telegram-бота."""

    def __init__(self):
        self.config = ConfigManager(CONFIG_PATH)
        self.config.config.setdefault("telegram_bot_token", "")
        self.config.config.setdefault("allowed_user_ids", list(DEFAULT_ALLOWED))
        self.config.config.setdefault("undercut_step", 0.01)
        self.config.config.setdefault("auto_notify", True)
        self.config.config.setdefault("currency", "USD")
        self.config.config.setdefault("price_mode", "auto")  # auto | approve
        self.config.config.setdefault("follow_leader", False)  # следовать за лидером
        self.config.config.setdefault("follow_gap_threshold_rub", 100.0)  # мин. разрыв для подтягивания (руб)
        self.config.config.setdefault("demand_raise", False)  # скупают → поднимать цену
        self.config.config.setdefault("demand_raise_pct", 10)  # потолок без конкурентов, %
        self.config.config.setdefault("demand_step_pct", 5)    # шаг подъёма, % от цены
        self.config.config.setdefault("marketplace", "market_csgo")  # market_csgo | rust_tm
        self.save_config()

        marketplace = self.config.config.get("marketplace", "market_csgo")
        self.api = MarketAPI(self.config.get_api_key(), marketplace)
        self.price_manager = PriceManager(self.api, self.config)

        self._rates: dict = {}      # {"USD->RUB": 86.27, ...}
        self._rates_ts = 0.0        # время последнего обновления

        self.auto_thread: Optional[threading.Thread] = None
        self.auto_stop = threading.Event()
        self.auto_iterations = 0
        self.auto_last_stats: dict = {}
        self.app: Optional[Application] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._price_step = float(self.config.config.get("undercut_step", 0.01))

    # ------------------------------------------------------------------ utils
    def save_config(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.config.config, f, indent=4, ensure_ascii=False)

    def get_step(self) -> float:
        return self._price_step

    def set_step(self, step: float):
        self._price_step = step
        self.config.config["undercut_step"] = step
        self.save_config()

    def allowed(self, user_id: int) -> bool:
        allowed = self.config.config.get("allowed_user_ids") or []
        return user_id in allowed or user_id in DEFAULT_ALLOWED

    # ------------------------------------------------------------- валюта
    def get_price_mode(self) -> str:
        """auto — менять цены сразу, approve — спрашивать подтверждение."""
        return self.config.config.get("price_mode", "auto")

    def set_price_mode(self, mode: str) -> None:
        self.config.config["price_mode"] = mode
        self.save_config()

    def get_follow_leader(self) -> bool:
        return bool(self.config.config.get("follow_leader", False))

    def set_follow_leader(self, val: bool) -> None:
        self.config.config["follow_leader"] = val
        self.save_config()

    def get_follow_threshold(self) -> float:
        return float(self.config.config.get("follow_gap_threshold_rub", 100.0))

    def set_follow_threshold(self, val: float) -> None:
        self.config.config["follow_gap_threshold_rub"] = val
        self.save_config()

    def get_demand_raise(self) -> bool:
        return bool(self.config.config.get("demand_raise", False))

    def set_demand_raise(self, val: bool) -> None:
        self.config.config["demand_raise"] = val
        self.save_config()

    def get_demand_pct(self) -> float:
        return float(self.config.config.get("demand_raise_pct", 10))

    def set_demand_pct(self, v: float) -> None:
        self.config.config["demand_raise_pct"] = v
        self.save_config()

    def get_demand_step_pct(self) -> float:
        return float(self.config.config.get("demand_step_pct", 5))

    def set_demand_step_pct(self, v: float) -> None:
        self.config.config["demand_step_pct"] = v
        self.save_config()

    def get_currency(self) -> str:
        return self.config.config.get("currency", "USD")

    def set_currency(self, cur: str) -> None:
        self.config.config["currency"] = cur
        self.save_config()

    def get_rate(self, cur: str) -> Optional[float]:
        """Курс USD -> cur. Кэш на 10 минут."""
        if cur == "USD":
            return 1.0
        now = time.time()
        if now - self._rates_ts > 600 or not self._rates:
            res = self.api.get_exchange_rates()
            if res.get("success", False):
                self._rates = {
                    f"{r['from']}->{r['to']}": float(r["rate"])
                    for r in res.get("data", [])
                }
                self._rates_ts = now
        return self._rates.get(f"USD->{cur}")

    def fmt(self, usd: float) -> str:
        """Форматировать цену USD в выбранной валюте."""
        cur = self.get_currency()
        rate = self.get_rate(cur)
        if cur == "USD" or rate is None:
            return f"${usd:.3f}"
        val = usd * rate
        sym = {"RUB": "₽", "EUR": "€", "UAH": "₴", "KZT": "₸"}.get(cur, cur)
        # Копейки (2 знака) — важно для дешёвых предметов и разниц
        return f"{val:,.2f} {sym}".replace(",", " ")

    def to_usd(self, value: float) -> float:
        """Перевести сумму из выбранной валюты в USD."""
        cur = self.get_currency()
        rate = self.get_rate(cur)
        if cur == "USD" or not rate or rate == 0:
            return value
        return value / rate

    async def notify(self, text: str):
        """Отправить сообщение владельцу (используется авто-режимом)."""
        chat_id = self.config.config.get("notify_chat_id")
        if not chat_id or not self.loop:
            return
        try:
            await self.app.bot.send_message(
                chat_id=chat_id, text=text[:4000], parse_mode=ParseMode.MARKDOWN_V2
            )
        except Exception as e:
            print(f"[TG] Не удалось отправить уведомление: {e}")

    def send_from_thread(self, text: str):
        """Потокобезопасная отправка из фонового потока."""
        if self.loop:
            asyncio.run_coroutine_threadsafe(self.notify(text), self.loop)

    # ------------------------------------------------------------- auto loop
    def is_auto_running(self) -> bool:
        return self.auto_thread is not None and self.auto_thread.is_alive()

    def start_auto(self) -> bool:
        if self.is_auto_running():
            return False
        self.auto_stop.clear()
        self.auto_thread = threading.Thread(target=self._auto_loop, daemon=True, name="auto-undercut")
        self.auto_thread.start()
        return True

    def stop_auto(self):
        self.auto_stop.set()

    def _auto_loop(self):
        tee = sys.stdout  # OutputTee уже установлен в main()
        interval = self.config.get_check_interval()
        while not self.auto_stop.is_set():
            self.auto_iterations += 1
            iteration = self.auto_iterations
            tee.start_capture()
            try:
                stats = self.price_manager.process_all_items(auto_confirm=True)
                self.auto_last_stats = stats
                if self.config.config.get("auto_notify", True):
                    captured = tee.stop_capture()
                    # Значимые строки: обновления цен (с именем предмета),
                    # ошибки, подъёмы по спросу/лидеру. Спам («ПРОВЕРЬТЕ НА
                    # САЙТЕ» после каждой цены) отсекаем.
                    noise = ("ПРОВЕРЬТЕ НА САЙТЕ", "Попадание", "фарт", "[DEBUG]")
                    lines = [
                        l.strip() for l in captured.splitlines()
                        if l.strip()
                        and not any(n in l for n in noise)
                        and any(m in l for m in ("✅", "❌", "🔥", "📈", "Не удалось"))
                    ]
                    summary = (
                        f"🤖 *Итерация \\#{iteration}*\n"
                        f"Предметов: {esc(stats['total'])}  \\|  На 1 месте: {esc(stats['first_position'])}\n"
                        f"Обновлено: {esc(stats['updated'])}  \\|  Пропущено: {esc(stats['skipped'])}\n"
                        f"Ниже минимума: {esc(stats['below_min'])}"
                    )
                    if lines:
                        summary += "\n\n" + "\n".join(esc(l.strip()) for l in lines[:15])
                    self.send_from_thread(summary)
                else:
                    tee.stop_capture()
            except Exception as e:
                tee.stop_capture()
                self.send_from_thread(f"🚨 Ошибка в авто\\-режиме: {esc(e)}")
            # ожидание интервала с возможностью ранней остановки
            waited = 0
            while waited < interval and not self.auto_stop.is_set():
                time.sleep(1)
                waited += 1
            interval = self.config.get_check_interval()  # подхватить изменения на лету
        self.send_from_thread("🛑 Автоматическое перебивание остановлено\\.")

    # ----------------------------------------------------------- run-once
    def run_once(self) -> dict:
        return self.price_manager.process_all_items(auto_confirm=True)


# --------------------------------------------------------------------------
# Обработчики команд Telegram
# --------------------------------------------------------------------------
bot_state = UndercutBot()

# Ожидающие подтверждения смены цен: key -> (item, new_price_usd, future)
_pending_approvals: dict = {}


def telegram_confirm(item, new_price_usd) -> bool:
    """
    Колбэк режима одобрения: посылает в Telegram карточку с кнопками
    Одобрить/Отклонить и ждёт решение до 5 минут. Вызывается из рабочего
    потока PriceManager — блокирующее ожидание безопасно.
    """
    if not bot_state.loop or not bot_state.app:
        print("[approve] loop недоступен — отклоняю")
        return False
    import concurrent.futures
    fut = concurrent.futures.Future()

    def send():
        text = (
            f"🔔 *Подтвердите смену цены*\n\n"
            f"{esc(item.market_hash_name)}\n"
            f"Текущая: {esc(bot_state.fmt(item.current_price))}\n"
            f"Новая: {esc(bot_state.fmt(new_price_usd))}\n"
            f"Разница: \\-{esc(bot_state.fmt(item.current_price - new_price_usd))}"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Одобрить", callback_data=f"ap:yes:{id(fut)}"),
             InlineKeyboardButton("❌ Отклонить", callback_data=f"ap:no:{id(fut)}")],
        ])
        return bot_state.app.bot.send_message(
            chat_id=bot_state.config.config.get("notify_chat_id"),
            text=text, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=kb,
        )

    async def send_async():
        try:
            await send()
        except Exception as e:
            print(f"[approve] не удалось отправить карточку: {e}")
            fut.set_result(False)

    _pending_approvals[str(id(fut))] = (item, new_price_usd, fut)
    asyncio.run_coroutine_threadsafe(send_async(), bot_state.loop)
    try:
        return fut.result(timeout=300)  # ждём решение до 5 минут
    except concurrent.futures.TimeoutError:
        print("[approve] время ожидания истекло — отклоняю")
        return False
    finally:
        _pending_approvals.pop(str(id(fut)), None)


def restricted(func):
    """Декоратор: только allowed_user_ids (жёстко включая 1048379501)."""

    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or not bot_state.allowed(user.id):
            if update.effective_message:
                await update.effective_message.reply_text("⛔️ Доступ запрещён.")
            return
        return await func(update, context)

    return wrapper


async def on_approve_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки Одобрить/Отклонить на карточке смены цены."""
    query = update.callback_query
    if not query.from_user or not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "ap":
        await query.answer()
        return
    decision, key = parts[1], parts[2]
    entry = _pending_approvals.get(key)
    if not entry:
        await query.answer("Карточка устарела", show_alert=True)
        return
    item, new_price, fut = entry
    try:
        if not fut.done():
            fut.set_result(decision == "yes")
    except Exception:
        pass
    await query.answer()
    icon = "✅" if decision == "yes" else "❌"
    verb = "Одобрено" if decision == "yes" else "Отклонено"
    try:
        await query.message.edit_text(
            f"{icon} {verb}: {item.market_hash_name}\n"
            f"→ {bot_state.fmt(new_price)}",
        )
    except Exception:
        pass


@restricted
async def cmd_demand(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /demand           — показать статус + кнопки
    /demand on|off    — вкл/выкл режим «скупают → поднимать»
    /demand pct N     — потолок подъёма без конкурентов (%)
    /demand step N    — шаг подъёма (% от цены)
    """
    args = context.args or []
    if not args:
        state = "вкл" if bot_state.get_demand_raise() else "выкл"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔥 Включить" + (" ✅" if bot_state.get_demand_raise() else ""), callback_data="dm:on"),
             InlineKeyboardButton("🧊 Выключить" + ("" if bot_state.get_demand_raise() else " ✅"), callback_data="dm:off")],
            [InlineKeyboardButton(f"📊 Потолок: {bot_state.get_demand_pct():.0f}%", callback_data="dm:pct"),
             InlineKeyboardButton(f"📏 Шаг: {bot_state.get_demand_step_pct():.0f}%", callback_data="dm:step")],
        ])
        await update.effective_message.reply_text(
            f"🔥 Режим спроса: {state}\n\n"
            "Если с прошлой итерации скупили ваши лоты — бот поднимает цену.\n"
            "• Есть конкурент: цена → (цена конкурента − шаг)\n"
            "• Нет конкурента: +N% от текущей (макс. потолок).\n\n"
            f"Потолок без конкурента: {bot_state.get_demand_pct():.0f}%\n"
            f"Шаг подъёма (мин. {bot_state.get_demand_step_pct():.0f}% или шаг перебивания): {bot_state.get_demand_step_pct():.0f}%",
            reply_markup=kb,
        )
        return

    sub = args[0].lower()
    if sub in ("on", "вкл", "да"):
        bot_state.set_demand_raise(True)
        await update.effective_message.reply_text("🔥 Режим спроса ВКЛ. Скупка лотов → авто-подъём цены.")
    elif sub in ("off", "выкл", "нет"):
        bot_state.set_demand_raise(False)
        await update.effective_message.reply_text("🧊 Режим спроса ВЫКЛ.")
    elif sub in ("pct", "потолок", "max"):
        if len(args) < 2:
            await update.effective_message.reply_text(f"Укажите процент: /demand pct {bot_state.get_demand_pct():.0f}")
            return
        try:
            v = float(args[1])
            if not (1 <= v <= 200):
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ Процент от 1 до 200.")
            return
        bot_state.set_demand_pct(v)
        await update.effective_message.reply_text(f"✅ Потолок подъёма без конкурентов: {v:.0f}%")
    elif sub in ("step", "шаг"):
        if len(args) < 2:
            await update.effective_message.reply_text(f"Укажите процент: /demand step {bot_state.get_demand_step_pct():.0f}")
            return
        try:
            v = float(args[1])
            if not (0.1 <= v <= 50):
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ Процент от 0.1 до 50.")
            return
        bot_state.set_demand_step_pct(v)
        await update.effective_message.reply_text(f"✅ Шаг подъёма: {v:.0f}% от цены")
    else:
        await update.effective_message.reply_text("Использование: /demand on|off|pct N|step N")


async def on_demand_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    action = (query.data or "").removeprefix("dm:")
    if action in ("on", "off"):
        val = action == "on"
        bot_state.set_demand_raise(val)
        await query.answer()
        try:
            await query.message.edit_text(f"{'🔥 Включено' if val else '🧊 Выключено'}: режим спроса")
        except Exception:
            pass
    elif action in ("pct", "step"):
        await query.answer()
        await update.effective_message.reply_text(
            f"Используйте команду:\n/demand {action} <процент>"
        )
    else:
        await query.answer()


@restricted
async def cmd_follow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    arg = args[0].lower() if args else ""
    if arg in ("on", "вкл", "да"):
        bot_state.set_follow_leader(True)
        await update.effective_message.reply_text(
            f"📈 «Следовать за лидером» ВКЛ (порог: {bot_state.get_follow_threshold():.2f} ₽).\n"
            "Если ваш лот №1 и разрыв до ближайшего конкурента >= порога — бот поднимет вашу цену "
            "до (цена конкурента − шаг)."
        )
    elif arg in ("off", "выкл", "нет"):
        bot_state.set_follow_leader(False)
        await update.effective_message.reply_text("📉 «Следовать за лидером» ВЫКЛ.")
    elif arg in ("gap", "порог", "threshold"):
        if len(args) < 2:
            await update.effective_message.reply_text(
                f"Укажите порог в рублях: /follow gap {bot_state.get_follow_threshold():.2f}"
            )
            return
        try:
            val = float(args[1].replace(",", "."))
            if val < 0.01:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ Порог должен быть числом >= 0.01 (например, /follow gap 100)")
            return
        bot_state.set_follow_threshold(val)
        await update.effective_message.reply_text(f"✅ Порог разрыва для подтягивания цены: {val:.2f} ₽")
    elif arg in ("max", "выброс", "ratio"):
        cur_ratio = float(bot_state.config.config.get("follow_max_ratio", 1.5))
        if len(args) < 2:
            await update.effective_message.reply_text(
                f"Текущий максимум подтягивания: ×{cur_ratio:.2f} от нашей цены.\n"
                f"Использование: /follow max 1.5 (не подтягиваться выше чем в N раз от нашей цены)"
            )
            return
        try:
            val = float(args[1].replace(",", "."))
            if val < 1.01:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ Множитель должен быть > 1.01 (например, /follow max 1.5)")
            return
        bot_state.config.config["follow_max_ratio"] = val
        bot_state.config._save_config(bot_state.config.config)
        await update.effective_message.reply_text(f"✅ Максимум подтягивания: ×{val:.2f} от нашей цены (защита от спекулянтов)")
    else:
        state = "вкл" if bot_state.get_follow_leader() else "выкл"
        thresh = bot_state.get_follow_threshold()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📈 Включить" + (" ✅" if bot_state.get_follow_leader() else ""), callback_data="fl:on"),
             InlineKeyboardButton("📉 Выключить" + ("" if bot_state.get_follow_leader() else " ✅"), callback_data="fl:off")],
            [InlineKeyboardButton(f"📏 Порог: {thresh:.2f} ₽", callback_data="fl:thresh")]
        ])
        await update.effective_message.reply_text(
            f"«Следовать за лидером»: {state}\n"
            f"Текущий порог разрыва: {thresh:.2f} ₽\n\n"
            "Когда ваш лот №1 и разрыв до конкурента выше порога, бот подтягивает лот "
            "до (цена конкурента − 0.01 ₽).\n"
            "Команда для порога: /follow gap <рубли> (например /follow gap 100)",
            reply_markup=kb,
        )


async def on_follow_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    action = (query.data or "").removeprefix("fl:")
    if action in ("on", "off"):
        val = action == "on"
        bot_state.set_follow_leader(val)
        await query.answer()
        try:
            await query.message.edit_text(
                f"{'📈 Включено' if val else '📉 Выключено'}: «Следовать за лидером» (порог {bot_state.get_follow_threshold():.2f} ₽)"
            )
        except Exception:
            pass
    elif action == "thresh":
        await query.answer()
        await update.effective_message.reply_text(
            f"Для изменения порога отправьте команду:\n/follow gap 100 (или любая сумма в рублях)"
        )
    else:
        await query.answer()


@restricted
async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args or [""])[0].lower()
    if arg in ("auto", "авто"):
        bot_state.set_price_mode("auto")
        bot_state.price_manager.confirm_callback = None
        await update.effective_message.reply_text(
            "⚙️ Режим: АВТО — цены меняются без подтверждения."
        )
    elif arg in ("approve", "одобрение", "manual", "ручной"):
        bot_state.set_price_mode("approve")
        bot_state.price_manager.confirm_callback = telegram_confirm
        await update.effective_message.reply_text(
            "🔔 Режим: ОДОБРЕНИЕ — каждая смена цены будет приходить кнопкой "
            "«Одобрить/Отклонить». Без решения за 5 минут — отклоняется."
        )
    elif arg in ("status",):
        mode = bot_state.get_price_mode()
        await update.effective_message.reply_text(f"Режим: {mode}")
    else:
        mode = bot_state.get_price_mode()
        mode_desc = (
            "АВТО (цены меняются сразу)"
            if mode == "auto"
            else "ОДОБРЕНИЕ (каждая цена подтверждается кнопкой)"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "⚙️ Авто" + (" ✅" if mode == "auto" else ""), callback_data="mode:auto"
            )],
            [InlineKeyboardButton(
                "🔔 Одобрение" + (" ✅" if mode == "approve" else ""), callback_data="mode:approve"
            )],
        ])
        await update.effective_message.reply_text(
            f"Текущий режим: {mode_desc}\nВыберите режим:",
            reply_markup=kb,
        )


async def on_mode_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user:
        await query.answer()
        return
    if not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    mode = (query.data or "").removeprefix("mode:")
    if mode not in ("auto", "approve"):
        await query.answer()
        return
    bot_state.set_price_mode(mode)
    bot_state.price_manager.confirm_callback = (
        telegram_confirm if mode == "approve" else None
    )
    await query.answer()
    desc = (
        "АВТО — цены меняются без подтверждения"
        if mode == "auto"
        else "ОДОБРЕНИЕ — каждая смена цены приходит кнопкой"
    )
    try:
        await query.message.edit_text(f"⚙️ Режим изменён: {desc}")
    except Exception:
        pass


HELP_TEXT = (
    "🤖 *Бот перебивания цен market\\.csgo\\.com и rust\\.tm*\n\n"
    "/status — баланс и состояние\n"
    "/items — предметы на продаже\n"
    "/minprice — установить мин\\. цену \\(меню\\)\n"
    "/auto on \\| /auto off — авто\\-перебивание\n"
    "/run — один проход перебивания\n"
    "/interval 60 — интервал проверки \\(сек\\)\n"
    "/step 0\\.01 — шаг перебивания \\(USD; можно /step 5rub\\)\n"
    "/settings — все настройки\n"
    "/mode — режим смены цен \\(авто / с одобрением\\)\n"
    "/follow — следовать за лидером \\(вкл/выкл\\)\n"
    "/demand — скупают лоты → поднять цену \\(вкл/выкл, потолок, шаг\\)\n"
    "/marketplace — переключить маркет \\(market\\.csgo\\.com \\| rust\\.tm\\)\n"
    "/currency RUB — валюта отображения \\(USD, RUB, EUR, UAH, KZT\\)\n"
    "/apikey КЛЮЧ — API\\-ключ маркета\n"
    "/ping — проверка соединения\n"
    "/stop — остановить бота целиком"
)


@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_state.config.config.setdefault("notify_chat_id", update.effective_chat.id)
    if bot_state.config.config.get("notify_chat_id") != update.effective_chat.id:
        bot_state.config.config["notify_chat_id"] = update.effective_chat.id
    bot_state.save_config()
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.effective_message.reply_text("🔄 Проверяю API…")
    balance = await asyncio.to_thread(bot_state.api.get_balance)
    auto = "▶️ *запущено*" if bot_state.is_auto_running() else "⏸ *остановлено*"
    st = bot_state.auto_last_stats
    stats_line = ""
    if st:
        stats_line = (
            f"\nПоследняя итерация \\#{esc(bot_state.auto_iterations)}: "
            f"предметов {esc(st['total'])}, обновлено {esc(st['updated'])}, "
            f"пропущено {esc(st['skipped'])}, ниже мин\\. {esc(st['below_min'])}"
        )
    if balance.get("success", False):
        # Баланс приходит в валюте аккаунта (money=92842.78, currency=RUB)
        bal_acct = balance.get('money', 0)
        currency = balance.get('currency', 'USD')
        settle = balance.get('money_settlement', 0)

        if currency == "RUB":
            # Уже рубли — только форматируем с разделителем разрядов
            bal_str = f"{bal_acct:,.2f} ₽".replace(",", " ")
            settle_str = f"{settle:,.2f} ₽".replace(",", " ") if settle else ""
        else:
            # Другие валюты: конвертируем в выбранную валюту отображения
            bal_str = bot_state.fmt(bal_acct)
            settle_str = bot_state.fmt(settle) if settle else ""

        settle_line = f"\n💳 На выплату: {esc(settle_str)}" if settle_str else ""
        text = (
            f"💰 Баланс: *{esc(bal_str)}*{settle_line}\n"
            f"🤖 Авто\\-режим: {auto}\n"
            f"⏱ Интервал: {esc(bot_state.config.get_check_interval())} сек\n"
            f"📏 Шаг: {esc(bot_state.fmt(bot_state.get_step()))}{stats_line}"
        )
    else:
        text = f"❌ Ошибка API: {esc(balance.get('error', 'неизвестно'))}\n🤖 Авто-режим: {auto}"
    await msg.edit_text(text, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_items(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.effective_message.reply_text("🔄 Загружаю предметы…")
    items = await asyncio.to_thread(bot_state.price_manager.get_my_items_info)
    if not items:
        await msg.edit_text("⚠️️ Нет предметов на продаже.")
        return
    lines = []
    for i, item in enumerate(items):
        icon = "🥇" if item.position == 1 else "📊"
        min_p = bot_state.config.get_min_price(item.market_hash_name)
        min_str = bot_state.fmt(min_p) if min_p is not None else "—"
        lines.append(
            f"{icon} `{i + 1}` {esc(item.market_hash_name)}\n"
            f"   цена {esc(bot_state.fmt(item.current_price))} \\| рынок {esc(bot_state.fmt(item.best_price))} "
            f"\\| поз\\. {esc(item.position)} \\| мин\\. {esc(min_str)}"
        )
    text = f"📦 *Предметов: {len(items)}*\n\n" + "\n\n".join(lines)
    # Отправляем частями, не разрезая escape-последовательности MarkdownV2
    chunks, current = [], ""
    for part in text.split("\n\n"):
        candidate = (current + "\n\n" + part) if current else part
        if len(candidate) > 3800:
            chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)
    chunks = [c[:3900] for c in chunks if c]
    if not chunks:
        await msg.edit_text("⚠️ Не удалось сформировать список.")
        return
    await msg.edit_text(chunks[0], parse_mode=ParseMode.MARKDOWN_V2)
    for chunk in chunks[1:]:
        await update.effective_message.reply_text(chunk, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_minprice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items = await asyncio.to_thread(bot_state.price_manager.get_my_items_info)
    if not items:
        await update.effective_message.reply_text("⚠️ Нет предметов на продаже.")
        return
    # Сохраняем список для callback
    context.user_data["minprice_items"] = [
        {"item_id": it.item_id, "name": it.market_hash_name} for it in items
    ]
    buttons = [
        [InlineKeyboardButton(
            f"{it['name'][:40]} ({bot_state.fmt(bot_state.config.get_min_price(it['name'])) if bot_state.config.get_min_price(it['name']) else '—'})",
            callback_data=f"mp:{idx}",
        )]
        for idx, it in enumerate(context.user_data["minprice_items"])
    ]
    await update.effective_message.reply_text(
        "Выберите предмет для установки минимальной цены:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def on_minprice_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    data = query.data or ""
    if not data.startswith("mp:"):
        await query.answer()
        return
    idx = int(data.split(":", 1)[1])
    items = context.user_data.get("minprice_items", [])
    if idx < 0 or idx >= len(items):
        await query.answer("Список устарел, вызовите /minprice заново", show_alert=True)
        return
    name = items[idx]["name"]
    context.user_data["awaiting_price_for"] = name
    await query.answer()
    await query.message.reply_text(
        f"Отправьте минимальную цену для *{esc(name)}* "
        f"\\(в {bot_state.get_currency()}, например {esc(bot_state.fmt(110.5))}\\):",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def on_price_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ждём цену после выбора предмета в /minprice."""
    user = update.effective_user
    if not user or not bot_state.allowed(user.id):
        return
    name = context.user_data.pop("awaiting_price_for", None)
    if not name or not update.message or not update.message.text:
        return
    text = update.message.text.replace(",", ".").replace("$", "").replace("₽", "").replace(" ", "")
    try:
        price = float(text)
    except ValueError:
        context.user_data["awaiting_price_for"] = name
        await update.message.reply_text("❌ Неверный формат. Введите число, например 9500")
        return
    if price <= 0:
        context.user_data["awaiting_price_for"] = name
        await update.message.reply_text("❌ Цена должна быть больше 0. Попробуйте ещё раз:")
        return
    usd = bot_state.to_usd(price)
    bot_state.config.set_min_price(name, usd)
    await update.message.reply_text(
        f"✅ Мин. цена для {name}:\n{bot_state.fmt(usd)} (≈ ${usd:.3f})"
    )


@restricted
async def cmd_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        cur = bot_state.get_currency()
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                c + (" ✅" if c == cur else ""), callback_data=f"cur:{c}"
            )] for c in SUPPORTED_CURRENCIES
        ])
        await update.effective_message.reply_text(
            "Валюта отображения (курсы обновляются с market.csgo.com):",
            reply_markup=keyboard,
        )
        return
    arg = context.args[0].upper()
    if arg not in SUPPORTED_CURRENCIES:
        await update.effective_message.reply_text(
            f"❌ Поддерживаются: {', '.join(SUPPORTED_CURRENCIES)}"
        )
        return
    rate = bot_state.get_rate(arg)
    if arg != "USD" and rate is None:
        await update.effective_message.reply_text("❌ Не удалось получить курс. Попробуйте позже.")
        return
    bot_state.set_currency(arg)
    await update.effective_message.reply_text(
        f"✅ Валюта: {arg}" + (f" (курс: 1$ = {rate:.2f} {arg})" if rate else "")
    )


async def on_currency_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.from_user or not bot_state.allowed(query.from_user.id):
        await query.answer("⛔️ Доступ запрещён", show_alert=True)
        return
    data = (query.data or "").removeprefix("cur:")
    if data not in SUPPORTED_CURRENCIES:
        await query.answer()
        return
    rate = await asyncio.to_thread(bot_state.get_rate, data)
    if data != "USD" and rate is None:
        await query.answer("Не удалось получить курс", show_alert=True)
        return
    bot_state.set_currency(data)
    await query.answer()
    await query.message.reply_text(
        f"✅ Валюта: {data}" + (f" (курс: 1$ = {rate:.2f} {data})" if rate else "")
    )


@restricted
async def cmd_auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args or [""])[0].lower()
    if arg in ("on", "start", "1", "да"):
        if bot_state.start_auto():
            await update.effective_message.reply_text(
                f"▶️ Автоперебивание запущено (интервал {bot_state.config.get_check_interval()} сек, шаг ${bot_state.get_step()}).\n"
                f"Настройки: /settings | Переключатели: /mode | /follow | /demand\n"
            )
            bot_state.config.config["auto_enabled"] = True
            bot_state.save_config()
        else:
            await update.effective_message.reply_text("ℹ️ Автоперебивание уже запущено.")
    elif arg in ("off", "stop", "0", "нет"):
        if bot_state.is_auto_running():
            bot_state.stop_auto()
            bot_state.config.config["auto_enabled"] = False
            bot_state.save_config()
            await update.effective_message.reply_text("🛑 Останавливаю автоперебивание…")
        else:
            await update.effective_message.reply_text("ℹ️ Автоперебивание не запущено.")
    else:
        state = "▶️ запущено" if bot_state.is_auto_running() else "⏸ остановлено"
        await update.effective_message.reply_text(f"Использование: /auto on|off\nТекущее состояние: {state}")


@restricted
async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.effective_message.reply_text("🔄 Выполняю проход…")
    stats = await asyncio.to_thread(bot_state.run_once)
    await msg.edit_text(
        f"✅ Проход завершён\\.\n"
        f"Предметов: {esc(stats['total'])} \\| Обновлено: {esc(stats['updated'])} \\| "
        f"Пропущено: {esc(stats['skipped'])} \\| Ниже мин\\.: {esc(stats['below_min'])}",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


@restricted
async def cmd_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text(
            f"Текущий интервал: {bot_state.config.get_check_interval()} сек.\n"
            "Установить: /interval 60"
        )
        return
    try:
        val = int(context.args[0])
        if val < 5:
            await update.effective_message.reply_text("❌ Минимум 5 секунд (риск too_often).")
            return
        bot_state.config.config["check_interval"] = val
        bot_state.save_config()
        await update.effective_message.reply_text(f"✅ Интервал: {val} сек.")
    except ValueError:
        await update.effective_message.reply_text("❌ Введите целое число секунд.")


@restricted
async def cmd_step(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cur = bot_state.get_currency()
    if not context.args:
        await update.effective_message.reply_text(
            f"Текущий шаг: {bot_state.fmt(bot_state.get_step())} (≈ ${bot_state.get_step():.4f}).\n"
            f"Установить в USD: /step 0.0001\n"
            f"Или в {cur}: /step 0.01rub"
        )
        return
    raw = context.args[0].lower().replace(",", ".").replace("₽", "rub").replace("$", "usd")
    in_usd = raw.endswith("usd")
    if raw.endswith(("rub", "eur", "uah", "kzt")):
        cur_arg = raw[-3:].upper()
        raw = raw[:-3]
    else:
        cur_arg = cur  # без суффикса — считаем USD
        in_usd = True
    try:
        val = float(raw)
    except ValueError:
        await update.effective_message.reply_text(
            "❌ Неверный формат. Примеры: /step 0.01 (USD), /step 5rub"
        )
        return
    if val <= 0 or val > 100000:
        await update.effective_message.reply_text("❌ Шаг должен быть положительным.")
        return
    if in_usd or cur_arg == "USD":
        usd = val
    else:
        usd = bot_state.to_usd(val) if cur_arg == cur else None
        if usd is None:
            # курс для валюты, отличной от выбранной — получаем напрямую
            rate = bot_state.get_rate(cur_arg)
            if not rate:
                await update.effective_message.reply_text("❌ Не удалось получить курс.")
                return
            usd = val / rate
    if not (0.0001 <= usd <= 10):
        await update.effective_message.reply_text(
            f"❌ Шаг должен быть от $0.0001 до $10 (вы ввели ≈ ${usd:.6f}).\n"
            f"Примеры: /step 0.0001 (USD), /step 0.01rub"
        )
        return
    bot_state.set_step(usd)
    await update.effective_message.reply_text(
        f"✅ Шаг перебивания: {bot_state.fmt(usd)} (≈ ${usd:.4f})"
    )


@restricted
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    c = bot_state.config.config
    api_key = c.get("api_key", "")
    shown = (api_key[:6] + "…" + api_key[-4:]) if len(api_key) > 12 else "не задан"
    token = c.get("telegram_bot_token", "")
    token_shown = (token[:6] + "…") if token else "не задан"
    
    # Маркетплейс
    marketplace = c.get("marketplace", "market_csgo")
    mp_name = "market.csgo.com" if marketplace == "market_csgo" else "rust.tm"
    
    min_prices = c.get("min_prices", {})
    mp = "\n".join(f"  {esc(k)}: {esc(bot_state.fmt(v))}" for k, v in min_prices.items()) or "  —"
    text = (
        "⚙️ *Настройки*\n\n"
        f"🏪 Маркет: {esc(mp_name)}\n"
        f"🔑 API key: `{esc(shown)}`\n"
        f"🤖 TG token: `{esc(token_shown)}`\n"
        f"⏱ Интервал: {esc(c.get('check_interval', 30))} сек\n"
        f"📏 Шаг перебивания: {esc(bot_state.fmt(bot_state.get_step()))}\n"
        f"💱 Валюта: {esc(bot_state.get_currency())}\n"
        f"🎛 Режим цен: {esc('одобрение' if bot_state.get_price_mode() == 'approve' else 'авто')}\n"
        f"📈 Следовать за лидером: {esc('вкл' if bot_state.get_follow_leader() else 'выкл')} "
        f"\\(порог зазора: {esc(f'{bot_state.get_follow_threshold():.2f}')} ₽\\)\n"
        f"🔥 Режим спроса: {esc('вкл' if bot_state.get_demand_raise() else 'выкл')} "
        f"\\(потолок {bot_state.get_demand_pct():.0f}%, шаг {bot_state.get_demand_step_pct():.0f}%\\)\n"
        f"🔔 Уведомления авто\\-режима: {esc('вкл' if c.get('auto_notify', True) else 'выкл')}\n"
        f"👤 Разрешённые ID: {esc(', '.join(str(i) for i in c.get('allowed_user_ids', [])))}\\n\\n"
        f"🛡 *Минимальные цены:*\\n{mp}"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_apikey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Использование: /apikey <ключ>")
        return
    key = context.args[0].strip()
    bot_state.config.config["api_key"] = key
    bot_state.save_config()
    bot_state.api.api_key = key
    await update.effective_message.reply_text("✅ API ключ обновлён (проверка: /ping)")


@restricted
async def cmd_notify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args or [""])[0].lower()
    if arg in ("on", "вкл"):
        bot_state.config.config["auto_notify"] = True
    elif arg in ("off", "выкл"):
        bot_state.config.config["auto_notify"] = False
    else:
        state = "вкл" if bot_state.config.config.get("auto_notify", True) else "выкл"
        await update.effective_message.reply_text(f"Использование: /notify on|off\nСейчас: {state}")
        return
    bot_state.save_config()
    await update.effective_message.reply_text("✅ Сохранено.")


@restricted
async def cmd_marketplace(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Переключить маркет между market.csgo.com и rust.tm"""
    # Без аргумента — показать текущий маркет + кнопки выбора
    if not context.args:
        cur = bot_state.config.config.get("marketplace", "market_csgo")
        cur_name = "market.csgo.com" if cur == "market_csgo" else "rust.tm"
        keyboard = [
            [
                InlineKeyboardButton("🔫 market.csgo.com", callback_data="mkp:market_csgo"),
                InlineKeyboardButton("🪓 rust.tm", callback_data="mkp:rust_tm")
            ]
        ]
        await update.effective_message.reply_text(
            f"🏪 Текущий маркет: *{esc(cur_name)}*\n\n"
            "Выбери маркет для перебивания:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN_V2
        )
        return
    
    # С аргументом market_csgo|rust_tm — переключить
    new_mp = context.args[0].lower()
    if new_mp not in ("market_csgo", "rust_tm"):
        await update.effective_message.reply_text(
            "❌ Допустимые значения: `market_csgo` или `rust_tm`",
            parse_mode=ParseMode.MARKDOWN_V2
        )
        return
    
    # Остановить авто-режим перед сменой
    was_auto = bot_state.is_auto_running()
    if was_auto:
        bot_state.stop_auto()
    
    # Сменить маркет и пересоздать API-клиент
    bot_state.config.config["marketplace"] = new_mp
    bot_state.save_config()
    bot_state.api = MarketAPI(bot_state.config.get_api_key(), new_mp)
    bot_state.price_manager = PriceManager(bot_state.api, bot_state.config)
    # Восстановить режим одобрения, если был активен
    if bot_state.get_price_mode() == "approve":
        bot_state.price_manager.confirm_callback = telegram_confirm
    
    mp_name = "market.csgo.com" if new_mp == "market_csgo" else "rust.tm"
    status = f"🔄 Маркет переключён на *{esc(mp_name)}*"
    if was_auto:
        status += "\n⚠️ Авто\\-режим был остановлен\\. Запусти заново командой /auto on"
    await update.effective_message.reply_text(status, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def on_marketplace_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Колбэк кнопок выбора маркета"""
    query = update.callback_query
    await query.answer()
    
    new_mp = query.data.split(":")[1]  # mkp:market_csgo -> market_csgo
    
    # Остановить авто-режим перед сменой
    was_auto = bot_state.is_auto_running()
    if was_auto:
        bot_state.stop_auto()
    
    # Сменить маркет
    bot_state.config.config["marketplace"] = new_mp
    bot_state.save_config()
    bot_state.api = MarketAPI(bot_state.config.get_api_key(), new_mp)
    bot_state.price_manager = PriceManager(bot_state.api, bot_state.config)
    if bot_state.get_price_mode() == "approve":
        bot_state.price_manager.confirm_callback = telegram_confirm
    
    mp_name = "market.csgo.com" if new_mp == "market_csgo" else "rust.tm"
    status = f"🔄 Маркет переключён на *{esc(mp_name)}*"
    if was_auto:
        status += "\n⚠️ Авто\\-режим был остановлен\\. Запусти заново командой /auto on"
    await query.edit_message_text(status, parse_mode=ParseMode.MARKDOWN_V2)


@restricted
async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.effective_message.reply_text("🔄 Пингую market.csgo.com…")
    res = await asyncio.to_thread(bot_state.api.get_balance)
    if res.get("success", False):
        await msg.edit_text(f"✅ API отвечает. Баланс: ${res.get('money', 0)}")
    else:
        await msg.edit_text(f"❌ API недоступен: {res.get('error', 'неизвестно')}")


@restricted
async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_state.stop_auto()
    await update.effective_message.reply_text("🛑 Авто-режим остановлен, бот завершает работу…")
    await bot_state.app.stop()


@restricted
async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Неизвестная команда. /help")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Глобальный обработчик ошибок: лог + сообщение пользователю."""
    import traceback
    tb = "".join(traceback.format_exception(None, context.error, context.error.__traceback__))
    print(f"[ERROR] {tb}", flush=True)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                f"⚠️ Ошибка: {esc(str(context.error))}\\. Подробности в логе \\(/opt/Market\\-CSGO\\-Undercut/bot\\.log\\)\\.",
                parse_mode=ParseMode.MARKDOWN_V2
            )
    except Exception:
        pass


def main():
    # Настройка logging: ошибки PTB видны в bot.log
    import logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Перехват stdout для трансляции сообщений модулей в Telegram
    sys.stdout = OutputTee()

    token = bot_state.config.config.get("telegram_bot_token", "")
    if not token:
        print("❌ Не задан telegram_bot_token в config.json")
        print("Получите токен у @BotFather и добавьте в config.json,")
        print('например: "telegram_bot_token": "123456:ABC-DEF..."')
        sys.exit(1)

    async def post_init(application: Application):
        bot_state.loop = asyncio.get_running_loop()
        # применяем сохранённый режим одобрения цен
        if bot_state.get_price_mode() == "approve":
            bot_state.price_manager.confirm_callback = telegram_confirm
        # Автовосстановление авто-режима после перезапуска сервиса
        if bot_state.config.config.get("auto_enabled", False):
            if bot_state.start_auto():
                print("▶️ Авто-режим восстановлен после перезапуска")
        print("✅ Telegram-бот запущен")

    app = Application.builder().token(token).post_init(post_init).build()
    bot_state.app = app

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("items", cmd_items))
    app.add_handler(CommandHandler("minprice", cmd_minprice))
    app.add_handler(CallbackQueryHandler(on_minprice_choice, pattern=r"^mp:"))
    app.add_handler(CommandHandler("auto", cmd_auto))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("interval", cmd_interval))
    app.add_handler(CommandHandler("step", cmd_step))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("currency", cmd_currency))
    app.add_handler(CallbackQueryHandler(on_currency_choice, pattern=r"^cur:"))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CallbackQueryHandler(on_mode_choice, pattern=r"^mode:"))
    app.add_handler(CallbackQueryHandler(on_approve_choice, pattern=r"^ap:"))
    app.add_handler(CommandHandler("follow", cmd_follow))
    app.add_handler(CallbackQueryHandler(on_follow_choice, pattern=r"^fl:"))
    app.add_handler(CommandHandler("demand", cmd_demand))
    app.add_handler(CallbackQueryHandler(on_demand_choice, pattern=r"^dm:"))
    app.add_handler(CommandHandler("apikey", cmd_apikey))
    app.add_handler(CommandHandler("notify", cmd_notify))
    app.add_handler(CommandHandler("marketplace", cmd_marketplace))
    app.add_handler(CallbackQueryHandler(on_marketplace_choice, pattern=r"^mkp:"))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("stop", cmd_stop))
    # Текстовые сообщения: ловим цену для /minprice, остальное — unknown
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_price_message))
    app.add_handler(MessageHandler(filters.COMMAND, unknown))
    app.add_error_handler(on_error)

    # Python 3.12+/3.14: get_event_loop без активного loop падает — создаём явно
    asyncio.set_event_loop(asyncio.new_event_loop())

    print("Запускаю Telegram-бота перебивания цен market.csgo.com…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
