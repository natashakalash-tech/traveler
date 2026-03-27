import os
import re
import sqlite3
from datetime import datetime
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any, Optional

import pycountry
from babel import Locale
from babel.numbers import get_territory_currencies
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from current_api import ExchangeAPIError, convert_amount

load_dotenv()

DB_PATH = "travel_wallet.db"
TOKEN = os.getenv("TELEGRAM_TOKEN")
RU_LOCALE = Locale.parse("ru")


@dataclass
class Trip:
    id: int
    tg_user_id: int
    origin_country: str
    destination_country: str
    home_currency: str
    destination_currency: str
    rate_home_to_destination: float
    balance_home: float
    balance_destination: float


class InsufficientFundsError(Exception):
    """Raised when expense is greater than current trip balance."""


class WalletStorage:
    def __init__(self, db_path: str = DB_PATH) -> None:
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                tg_user_id INTEGER PRIMARY KEY,
                active_trip_id INTEGER
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER NOT NULL,
                origin_country TEXT NOT NULL,
                destination_country TEXT NOT NULL,
                home_currency TEXT NOT NULL,
                destination_currency TEXT NOT NULL,
                rate_home_to_destination REAL NOT NULL,
                balance_home REAL NOT NULL,
                balance_destination REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER NOT NULL,
                amount_destination REAL NOT NULL,
                amount_home REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        self.conn.commit()

    def ensure_user(self, tg_user_id: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO users (tg_user_id, active_trip_id) VALUES (?, NULL)",
            (tg_user_id,),
        )
        self.conn.commit()

    def create_trip(
        self,
        tg_user_id: int,
        origin_country: str,
        destination_country: str,
        home_currency: str,
        destination_currency: str,
        rate_home_to_destination: float,
        initial_home_amount: float,
    ) -> Trip:
        initial_destination = round(initial_home_amount * rate_home_to_destination, 6)
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO trips (
                tg_user_id, origin_country, destination_country, home_currency,
                destination_currency, rate_home_to_destination, balance_home, balance_destination
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tg_user_id,
                origin_country,
                destination_country,
                home_currency,
                destination_currency,
                rate_home_to_destination,
                initial_home_amount,
                initial_destination,
            ),
        )
        trip_id = cur.lastrowid
        self.set_active_trip(tg_user_id, int(trip_id))
        self.conn.commit()
        return self.get_trip_by_id(int(trip_id))

    def set_active_trip(self, tg_user_id: int, trip_id: int) -> None:
        self.conn.execute(
            "UPDATE users SET active_trip_id = ? WHERE tg_user_id = ?",
            (trip_id, tg_user_id),
        )
        self.conn.commit()

    def get_trip_by_id(self, trip_id: int) -> Trip:
        row = self.conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if row is None:
            raise ValueError("Trip not found")
        return self._row_to_trip(row)

    def get_trips(self, tg_user_id: int) -> list[Trip]:
        rows = self.conn.execute(
            "SELECT * FROM trips WHERE tg_user_id = ? ORDER BY created_at DESC",
            (tg_user_id,),
        ).fetchall()
        return [self._row_to_trip(r) for r in rows]

    def get_active_trip(self, tg_user_id: int) -> Optional[Trip]:
        row = self.conn.execute(
            """
            SELECT t.*
            FROM users u
            LEFT JOIN trips t ON t.id = u.active_trip_id
            WHERE u.tg_user_id = ?
            """,
            (tg_user_id,),
        ).fetchone()
        if row is None or row["id"] is None:
            return None
        return self._row_to_trip(row)

    def update_rate(self, trip_id: int, new_rate: float) -> None:
        self.conn.execute(
            "UPDATE trips SET rate_home_to_destination = ? WHERE id = ?",
            (new_rate, trip_id),
        )
        self.conn.commit()

    def add_expense(self, trip_id: int, amount_destination: float, amount_home: float) -> None:
        cur = self.conn.execute(
            """
            UPDATE trips
            SET balance_destination = balance_destination - ?,
                balance_home = balance_home - ?
            WHERE id = ?
              AND balance_destination >= ?
              AND balance_home >= ?
            """,
            (amount_destination, amount_home, trip_id, amount_destination, amount_home),
        )
        if cur.rowcount == 0:
            self.conn.rollback()
            raise InsufficientFundsError("Недостаточно средств для списания.")

        self.conn.execute(
            """
            INSERT INTO expenses (trip_id, amount_destination, amount_home)
            VALUES (?, ?, ?)
            """,
            (trip_id, amount_destination, amount_home),
        )
        self.conn.commit()

    def get_expenses(self, trip_id: int, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT amount_destination, amount_home, created_at
            FROM expenses
            WHERE trip_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (trip_id, limit),
        ).fetchall()

    def delete_trip(self, tg_user_id: int, trip_id: int) -> bool:
        row = self.conn.execute(
            "SELECT id FROM trips WHERE id = ? AND tg_user_id = ?",
            (trip_id, tg_user_id),
        ).fetchone()
        if row is None:
            return False

        self.conn.execute("DELETE FROM expenses WHERE trip_id = ?", (trip_id,))
        self.conn.execute(
            "UPDATE users SET active_trip_id = NULL WHERE tg_user_id = ? AND active_trip_id = ?",
            (tg_user_id, trip_id),
        )
        self.conn.execute("DELETE FROM trips WHERE id = ? AND tg_user_id = ?", (trip_id, tg_user_id))

        next_trip = self.conn.execute(
            "SELECT id FROM trips WHERE tg_user_id = ? ORDER BY created_at DESC LIMIT 1",
            (tg_user_id,),
        ).fetchone()
        if next_trip is not None:
            self.conn.execute(
                "UPDATE users SET active_trip_id = ? WHERE tg_user_id = ?",
                (next_trip["id"], tg_user_id),
            )

        self.conn.commit()
        return True

    @staticmethod
    def _row_to_trip(row: sqlite3.Row) -> Trip:
        return Trip(
            id=row["id"],
            tg_user_id=row["tg_user_id"],
            origin_country=row["origin_country"],
            destination_country=row["destination_country"],
            home_currency=row["home_currency"],
            destination_currency=row["destination_currency"],
            rate_home_to_destination=row["rate_home_to_destination"],
            balance_home=row["balance_home"],
            balance_destination=row["balance_destination"],
        )


storage = WalletStorage()
user_sessions: dict[int, dict[str, Any]] = {}
pending_expenses: dict[int, dict[str, Any]] = {}
_COUNTRY_ALIASES: dict[str, str] = {}
_COUNTRY_DISPLAY: dict[str, str] = {}
_COUNTRY_ENGLISH: dict[str, str] = {}


def _normalize_lookup_text(text: str) -> str:
    lowered = text.strip().lower()
    cleaned = re.sub(r"[^a-zа-я0-9]+", "", lowered, flags=re.IGNORECASE)
    return cleaned


def _build_country_index() -> None:
    if _COUNTRY_ALIASES:
        return
    for country in pycountry.countries:
        alpha2 = getattr(country, "alpha_2", "")
        if not alpha2:
            continue
        currencies = get_territory_currencies(alpha2, tender=True)
        if not currencies:
            continue

        en_name = country.name
        ru_name = RU_LOCALE.territories.get(alpha2) or en_name
        _COUNTRY_DISPLAY[alpha2] = ru_name
        _COUNTRY_ENGLISH[alpha2] = en_name

        names: set[str] = {en_name, ru_name, alpha2}
        for attr in ("official_name", "common_name"):
            if hasattr(country, attr):
                names.add(getattr(country, attr))

        for name in names:
            key = _normalize_lookup_text(name)
            if key:
                _COUNTRY_ALIASES[key] = alpha2


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Создать новое путешествие", callback_data="menu:new")],
            [InlineKeyboardButton("Мои путешествия", callback_data="menu:trips")],
            [InlineKeyboardButton("Баланс", callback_data="menu:balance")],
            [InlineKeyboardButton("История расходов", callback_data="menu:history")],
            [InlineKeyboardButton("Изменить курс", callback_data="menu:setrate")],
        ]
    )


def _parse_number(raw_value: str) -> Optional[float]:
    cleaned = raw_value.strip().replace(",", ".")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if value <= 0:
        return None
    return value


def _resolve_country_currency(country_name: str) -> tuple[Optional[tuple[str, str]], list[str]]:
    _build_country_index()
    query = _normalize_lookup_text(country_name)
    if not query:
        return None, []

    exact_alpha2 = _COUNTRY_ALIASES.get(query)
    if exact_alpha2:
        currency = get_territory_currencies(exact_alpha2, tender=True)[0].upper()
        return (_COUNTRY_DISPLAY[exact_alpha2], currency), []

    starts_with: list[str] = []
    contains: list[str] = []
    for alias, alpha2 in _COUNTRY_ALIASES.items():
        if alias.startswith(query):
            starts_with.append(alpha2)
        elif query in alias:
            contains.append(alpha2)

    ordered_alpha2 = []
    seen: set[str] = set()
    for alpha2 in starts_with + contains:
        if alpha2 not in seen:
            ordered_alpha2.append(alpha2)
            seen.add(alpha2)

    if len(ordered_alpha2) == 1:
        alpha2 = ordered_alpha2[0]
        currency = get_territory_currencies(alpha2, tender=True)[0].upper()
        return (_COUNTRY_DISPLAY[alpha2], currency), []

    if not ordered_alpha2:
        aliases = list(_COUNTRY_ALIASES.keys())
        for alias in get_close_matches(query, aliases, n=5, cutoff=0.72):
            alpha2 = _COUNTRY_ALIASES[alias]
            if alpha2 not in seen:
                ordered_alpha2.append(alpha2)
                seen.add(alpha2)

    suggestions = [
        f"{_COUNTRY_DISPLAY[a2]} ({_COUNTRY_ENGLISH[a2]})"
        for a2 in ordered_alpha2[:5]
    ]
    return None, suggestions


def _format_amount(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ")


def _format_dt(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return value
    return dt.strftime("%d.%m.%Y %H:%M")


def _format_trip_label(trip: Trip) -> str:
    return f"{trip.destination_country} ({trip.home_currency}->{trip.destination_currency})"


async def show_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "Миникошелек путешественника.\n"
        "Выбери действие в меню ниже или используй команды:\n"
        "/newtrip /switch /balance /history /setrate"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=menu_keyboard())
    elif update.callback_query:
        await update.callback_query.message.reply_text(text, reply_markup=menu_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    storage.ensure_user(user_id)
    user_sessions.pop(user_id, None)
    await show_menu_text(update, context)


async def new_trip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    storage.ensure_user(user_id)
    user_sessions[user_id] = {"mode": "wait_origin_country"}
    await update.effective_message.reply_text(
        "Введи страну отправления.\nМожно на русском или английском (например: Россия / Russia)."
    )


async def show_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    trip = storage.get_active_trip(user_id)
    if trip is None:
        await update.effective_message.reply_text(
            "Активного путешествия нет. Создай новое через /newtrip или кнопку меню."
        )
        return
    await update.effective_message.reply_text(
        "💼 Баланс путешествия\n"
        f"Маршрут: {trip.origin_country} → {trip.destination_country}\n"
        f"Пара: {trip.home_currency} → {trip.destination_currency}\n"
        f"Курс: 1 {trip.home_currency} = {trip.rate_home_to_destination:.6f} {trip.destination_currency}\n\n"
        f"Остаток:\n"
        f"• {_format_amount(trip.balance_destination)} {trip.destination_currency}\n"
        f"• {_format_amount(trip.balance_home)} {trip.home_currency}"
    )


async def show_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    trip = storage.get_active_trip(user_id)
    if trip is None:
        await update.effective_message.reply_text("Сначала выбери или создай путешествие.")
        return
    items = storage.get_expenses(trip.id, limit=15)
    if not items:
        await update.effective_message.reply_text(
            f"🧾 История расходов ({_format_trip_label(trip)}) пока пуста."
        )
        return
    total_dest = sum(float(row["amount_destination"]) for row in items)
    total_home = sum(float(row["amount_home"]) for row in items)
    lines = [
        f"🧾 История расходов: {_format_trip_label(trip)}",
        f"Всего записей: {len(items)}",
        f"Сумма: {_format_amount(total_dest)} {trip.destination_currency} = "
        f"{_format_amount(total_home)} {trip.home_currency}",
        "",
    ]
    for idx, row in enumerate(items, start=1):
        lines.append(
            f"{idx}) {_format_amount(row['amount_destination'])} {trip.destination_currency} = "
            f"{_format_amount(row['amount_home'])} {trip.home_currency} "
            f"• {_format_dt(row['created_at'])}"
        )
    await update.effective_message.reply_text("\n".join(lines))


async def switch_trip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    trips = storage.get_trips(user_id)
    if not trips:
        await update.effective_message.reply_text("Пока нет путешествий. Создай первое через /newtrip.")
        return
    active = storage.get_active_trip(user_id)
    keyboard = []
    for t in trips:
        active_mark = "✅ " if active and active.id == t.id else ""
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"{active_mark}{_format_trip_label(t)}",
                    callback_data=f"switch:{t.id}",
                ),
                InlineKeyboardButton("🗑 Удалить", callback_data=f"deltrip:{t.id}"),
            ]
        )
    await update.effective_message.reply_text(
        "Выбери активное путешествие или удали ненужное:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def set_rate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    trip = storage.get_active_trip(user_id)
    if trip is None:
        await update.effective_message.reply_text("Нет активного путешествия.")
        return
    user_sessions[user_id] = {"mode": "wait_new_rate"}
    await update.effective_message.reply_text(
        f"Текущий курс: 1 {trip.home_currency} = {trip.rate_home_to_destination:.6f} {trip.destination_currency}\n"
        "Введи новый курс в формате числа."
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data or ""

    if data == "menu:new":
        user_sessions[user_id] = {"mode": "wait_origin_country"}
        await query.message.reply_text(
            "Введи страну отправления.\nМожно на русском или английском."
        )
        return
    if data == "menu:trips":
        await switch_trip(update, context)
        return
    if data == "menu:balance":
        await show_balance(update, context)
        return
    if data == "menu:history":
        await show_history(update, context)
        return
    if data == "menu:setrate":
        await set_rate(update, context)
        return

    if data == "trip:rate_ok":
        session = user_sessions.get(user_id, {})
        if not session or "temp_trip" not in session:
            await query.message.reply_text("Сессия создания путешествия устарела. Начни заново.")
            return
        session["mode"] = "wait_initial_amount"
        await query.message.reply_text(
            f"Отлично. Введи стартовую сумму в {session['temp_trip']['home_currency']}."
        )
        return

    if data == "trip:rate_manual":
        session = user_sessions.get(user_id, {})
        if not session or "temp_trip" not in session:
            await query.message.reply_text("Сессия создания путешествия устарела. Начни заново.")
            return
        session["mode"] = "wait_manual_rate"
        await query.message.reply_text(
            "Введи ручной курс: сколько валюты назначения дают за 1 единицу домашней валюты."
        )
        return

    if data.startswith("switch:"):
        trip_id = int(data.split(":")[1])
        trip = storage.get_trip_by_id(trip_id)
        if trip.tg_user_id != user_id:
            await query.message.reply_text("Это путешествие принадлежит другому пользователю.")
            return
        storage.set_active_trip(user_id, trip_id)
        await query.message.reply_text(f"Активное путешествие: {_format_trip_label(trip)}")
        return

    if data.startswith("deltrip:"):
        trip_id = int(data.split(":")[1])
        trip = storage.get_trip_by_id(trip_id)
        if trip.tg_user_id != user_id:
            await query.message.reply_text("Это путешествие принадлежит другому пользователю.")
            return
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Да, удалить", callback_data=f"deltrip_confirm:{trip_id}"),
                    InlineKeyboardButton("❌ Отмена", callback_data="deltrip_cancel"),
                ]
            ]
        )
        await query.message.reply_text(
            f"Удалить путешествие {_format_trip_label(trip)}?\n"
            "Будут удалены и все связанные расходы.",
            reply_markup=keyboard,
        )
        return

    if data.startswith("deltrip_confirm:"):
        trip_id = int(data.split(":")[1])
        deleted = storage.delete_trip(user_id, trip_id)
        if not deleted:
            await query.message.reply_text("Путешествие не найдено или уже удалено.")
            return
        await query.message.reply_text("Путешествие удалено.")
        return

    if data == "deltrip_cancel":
        await query.message.reply_text("Удаление отменено.")
        return

    if data == "expense:yes":
        pending = pending_expenses.get(user_id)
        if not pending:
            await query.message.reply_text("Нет ожидающей операции расхода.")
            return
        try:
            storage.add_expense(
                pending["trip_id"], pending["amount_destination"], pending["amount_home"]
            )
        except InsufficientFundsError:
            pending_expenses.pop(user_id, None)
            trip = storage.get_trip_by_id(pending["trip_id"])
            await query.message.reply_text(
                "Недостаточно средств: расход больше текущего остатка.\n"
                f"Доступно: {trip.balance_destination:.2f} {trip.destination_currency} = "
                f"{trip.balance_home:.2f} {trip.home_currency}"
            )
            return
        pending_expenses.pop(user_id, None)
        trip = storage.get_trip_by_id(pending["trip_id"])
        await query.message.reply_text(
            "Расход учтен.\n"
            f"Остаток: {trip.balance_destination:.2f} {trip.destination_currency} = "
            f"{trip.balance_home:.2f} {trip.home_currency}"
        )
        return

    if data == "expense:no":
        pending_expenses.pop(user_id, None)
        await query.message.reply_text("Ок, расход не записан.")
        return


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user_id = update.effective_user.id
    text = (message.text or "").strip()
    session = user_sessions.get(user_id, {})
    mode = session.get("mode")

    if mode == "wait_origin_country":
        resolved, suggestions = _resolve_country_currency(text)
        if resolved is None:
            hint = ""
            if suggestions:
                hint = "\nВозможно ты имела в виду:\n- " + "\n- ".join(suggestions)
            await message.reply_text(
                "Не удалось однозначно определить страну." + hint + "\nПопробуй указать полное название."
            )
            return
        country_name, currency = resolved
        user_sessions[user_id] = {
            "mode": "wait_destination_country",
            "temp_trip": {"origin_country": country_name, "home_currency": currency},
        }
        await message.reply_text(
            f"Страна отправления: {country_name} ({currency}).\nТеперь введи страну назначения."
        )
        return

    if mode == "wait_destination_country":
        temp_trip = session.get("temp_trip", {})
        resolved, suggestions = _resolve_country_currency(text)
        if resolved is None:
            hint = ""
            if suggestions:
                hint = "\nВозможно ты имела в виду:\n- " + "\n- ".join(suggestions)
            await message.reply_text(
                "Не удалось однозначно определить страну назначения."
                + hint
                + "\nПопробуй указать полное название."
            )
            return
        dest_country, dest_currency = resolved
        home_currency = temp_trip["home_currency"]
        try:
            api_rate = convert_amount(1, home_currency, dest_currency)
        except (ExchangeAPIError, ValueError) as exc:
            await message.reply_text(
                f"Не удалось получить курс из API: {exc}\nПопробуй еще раз чуть позже."
            )
            return
        temp_trip["destination_country"] = dest_country
        temp_trip["destination_currency"] = dest_currency
        temp_trip["rate_home_to_destination"] = api_rate
        user_sessions[user_id] = {"mode": "wait_rate_confirm", "temp_trip": temp_trip}
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Да", callback_data="trip:rate_ok"),
                    InlineKeyboardButton("❌ Нет", callback_data="trip:rate_manual"),
                ]
            ]
        )
        await message.reply_text(
            f"Найдено: {temp_trip['origin_country']} ({home_currency}) -> "
            f"{dest_country} ({dest_currency})\n"
            f"Текущий курс: 1 {home_currency} = {api_rate:.6f} {dest_currency}\n"
            "Подходит курс?",
            reply_markup=keyboard,
        )
        return

    if mode == "wait_manual_rate":
        value = _parse_number(text)
        if value is None:
            await message.reply_text("Введи корректное число больше нуля.")
            return
        session["temp_trip"]["rate_home_to_destination"] = value
        session["mode"] = "wait_initial_amount"
        await message.reply_text(
            f"Курс сохранен: 1 {session['temp_trip']['home_currency']} = "
            f"{value:.6f} {session['temp_trip']['destination_currency']}\n"
            f"Теперь введи стартовую сумму в {session['temp_trip']['home_currency']}."
        )
        return

    if mode == "wait_initial_amount":
        value = _parse_number(text)
        if value is None:
            await message.reply_text("Введи корректную стартовую сумму больше нуля.")
            return
        temp_trip = session["temp_trip"]
        trip = storage.create_trip(
            tg_user_id=user_id,
            origin_country=temp_trip["origin_country"],
            destination_country=temp_trip["destination_country"],
            home_currency=temp_trip["home_currency"],
            destination_currency=temp_trip["destination_currency"],
            rate_home_to_destination=temp_trip["rate_home_to_destination"],
            initial_home_amount=value,
        )
        user_sessions.pop(user_id, None)
        await message.reply_text(
            "Путешествие создано и активировано.\n"
            f"{_format_trip_label(trip)}\n"
            f"Стартовый баланс: {trip.balance_destination:.2f} {trip.destination_currency} = "
            f"{trip.balance_home:.2f} {trip.home_currency}",
            reply_markup=menu_keyboard(),
        )
        return

    if mode == "wait_new_rate":
        value = _parse_number(text)
        if value is None:
            await message.reply_text("Введи корректное число для нового курса.")
            return
        trip = storage.get_active_trip(user_id)
        if trip is None:
            user_sessions.pop(user_id, None)
            await message.reply_text("Активное путешествие не найдено.")
            return
        storage.update_rate(trip.id, value)
        user_sessions.pop(user_id, None)
        await message.reply_text(
            f"Курс обновлен: 1 {trip.home_currency} = {value:.6f} {trip.destination_currency}"
        )
        return

    value = _parse_number(text)
    if value is None:
        await message.reply_text(
            "Не понял ввод. Используй меню или отправь число (расход в валюте страны пребывания).",
            reply_markup=menu_keyboard(),
        )
        return

    trip = storage.get_active_trip(user_id)
    if trip is None:
        await message.reply_text(
            "Нет активного путешествия. Сначала создай его через кнопку меню или /newtrip."
        )
        return

    amount_home = round(value / trip.rate_home_to_destination, 6)
    if value > trip.balance_destination or amount_home > trip.balance_home:
        await message.reply_text(
            "Недостаточно средств для этой траты.\n"
            f"Доступно: {trip.balance_destination:.2f} {trip.destination_currency} = "
            f"{trip.balance_home:.2f} {trip.home_currency}"
        )
        return

    pending_expenses[user_id] = {
        "trip_id": trip.id,
        "amount_destination": value,
        "amount_home": amount_home,
    }
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Да", callback_data="expense:yes"),
                InlineKeyboardButton("❌ Нет", callback_data="expense:no"),
            ]
        ]
    )
    await message.reply_text(
        f"{value:.2f} {trip.destination_currency} = {amount_home:.2f} {trip.home_currency}\n"
        "Учесть как расход?",
        reply_markup=keyboard,
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Unhandled error:", context.error)


def main() -> None:
    if not TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is missing in .env")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newtrip", new_trip))
    app.add_handler(CommandHandler("switch", switch_trip))
    app.add_handler(CommandHandler("balance", show_balance))
    app.add_handler(CommandHandler("history", show_history))
    app.add_handler(CommandHandler("setrate", set_rate))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.run_polling()


if __name__ == "__main__":
    main()
