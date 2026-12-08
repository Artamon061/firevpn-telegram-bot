"""FireVpn subscription bot. Run with Python 3.10 or newer."""

import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from getpass import getpass
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from runtime import bot_instance, verify_identity, verify_polling

PERIOD = 30 * 24 * 60 * 60
CHECKOUT_WINDOW = 15 * 60
CURRENCY = "XTR"
TOKEN_PATTERN = r"[0-9]+:[A-Za-z0-9_-]+"
ACCEPT_TERMS = "accept_subscription_terms"
SELECT_MONTH = "select_subscription_month"
PREPAID_PLANS = {
    "firevpn120": ("4 месяца", 120, 370, 4),
    "firevpn365": ("1 год", 365, 1399, 12),
}
RUBLE_PLANS = {
    "firevpn": ("1 месяц", 249, 30),
    "firevpn120": ("4 месяца", 849, 120),
    "firevpn365": ("1 год", 2499, 365),
}
START_CHECKOUT_PLANS = {"buy_month": "firevpn", "buy_four": "firevpn120", "buy_year": "firevpn365"}
PAY_SBP = "pay_subscription_sbp"
PAY_SBP_PLAN = "pay_sbp_plan:"
EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
BACK_TO_MENU = "back_to_main_menu"
BACK_TO_PLANS = "back_to_subscription_plans"
CONNECT_DEVICE_PREFIX = "connect_device:"
CONNECT_DEVICES = {"ios": "iOS", "android": "Android", "windows": "Windows"}
CONNECT_DEVICE_ICONS = {"ios": "🍎", "android": "🤖", "windows": "💻"}
MENU_BACK_MARKUP = {"inline_keyboard": [[{"text": "⬅️ Назад", "callback_data": BACK_TO_MENU}]]}
PLANS_BACK_BUTTON = {"text": "⬅️ Назад", "callback_data": BACK_TO_PLANS}
COMMANDS = {
    "start": "Меню FireVpn",
    "buy": "Купить подписку",
    "status": "Проверить подписку",
    "connect": "Подключить",
    "cancel": "Отключить автопродление",
    "paysupport": "Помощь с оплатой",
    "terms": "Условия подписки",
    "documents": "Документы",
}
BUTTONS = {label: f"/{command}" for command, label in COMMANDS.items() if command != "start"}
MENU_BUTTONS = {"⭐ Купить подписку": "/buy", "👤 Моя подписка": "/status"}
BUTTONS.update(MENU_BUTTONS)
SUBSCRIPTION_BUTTONS = {
    "connect": f"⚡ {COMMANDS['connect']}",
    "terms": f"📄 {COMMANDS['terms']}",
    "documents": f"📄 {COMMANDS['documents']}",
    "paysupport": f"💬 {COMMANDS['paysupport']}",
    "cancel": f"🔕 {COMMANDS['cancel']}",
}
BUTTONS.update({label: f"/{command}" for command, label in SUBSCRIPTION_BUTTONS.items()})
LEGAL_LINKS = ('<a href="https://telegra.ph/Politika-konfidencialnosti-FireVpn-11-28">'
               'Политика конфиденциальности</a>\n'
               '<a href="https://telegra.ph/Polzovatelskoe-soglashenie-FireVpn-11-28">'
               'Пользовательское соглашение</a>')
SETTINGS_PATH = Path(__file__).with_name("settings.json")
ADMIN_SETTINGS_PATH = Path(__file__).with_name("admin-local.json")
OWNER_USERNAME = "artamon0623"


def owner_price(actor):
    actor_id = actor.get("id")
    if not actor_id or actor.get("username", "").casefold() != OWNER_USERNAME:
        return None
    try:
        owner = os.environ.get("FIREVPN_ADMIN_ID") or json.loads(
            ADMIN_SETTINGS_PATH.read_text(encoding="utf-8-sig")
        )["owner"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return 1 if str(owner) == str(actor_id) else None


def validate_settings(settings):
    for key in ("menu_intro", "buy_button", "status_button", "purchase_note", "support", "terms"):
        if not isinstance(settings[key], str):
            raise ValueError(f"{key}: expected text")
    for key in ("buy_button", "status_button"):
        if not settings[key].strip() or len(settings[key]) > 32:
            raise ValueError(f"{key}: expected 1–32 characters")
        if settings[key] in BUTTONS and BUTTONS[settings[key]] != ("/buy" if key == "buy_button" else "/status"):
            raise ValueError("Menu button conflicts with another command")
    if settings["buy_button"] == settings["status_button"]:
        raise ValueError("Purchase and subscription buttons must have different labels")
    price = settings["price"]
    if type(price) is not int or not 0 <= price <= 10000:
        raise ValueError("price: expected a number between 0 and 10000")
    if type(settings["sales_enabled"]) is not bool:
        raise ValueError("sales_enabled: expected true or false")
    if settings["support"] and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", settings["support"]):
        raise ValueError("support: expected a Telegram username")
    if settings["terms"] and not re.fullmatch(r"https://[^\s]+", settings["terms"]):
        raise ValueError("terms: expected an HTTPS URL")
    if settings["sales_enabled"] and (not price or not settings["support"]):
        raise ValueError("Sales require a price and a support contact")
    if len(settings["menu_intro"]) > 1000 or len(settings["purchase_note"]) > 1000:
        raise ValueError("Menu and purchase text must fit in a Telegram message")


class TelegramError(Exception):
    def __init__(self, method, code):
        super().__init__(f"{method}: Telegram API error {code}")
        self.code = code


class Telegram:
    def __init__(self, token):
        self.endpoint = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **values):
        request = Request(
            self.endpoint + method,
            data=json.dumps(values).encode(),
            headers={"Content-Type": "application/json"},
        )
        timeout = values.get("timeout", 0) + 5 if method == "getUpdates" else 8
        try:
            with urlopen(request, timeout=timeout) as response:
                reply = json.load(response)
        except HTTPError as error:
            raise TelegramError(method, error.code) from None
        except (URLError, OSError, ValueError):
            raise TelegramError(method, 0) from None
        if not reply.get("ok"):
            raise TelegramError(method, reply.get("error_code", 0))
        return reply["result"]


class SubscriptionBot:
    def __init__(self, api, db, price, support, sales_enabled, terms, settings_path=None):
        self.api = api
        self.db = db
        self.price = price
        self.support = support
        self.sales_enabled = sales_enabled
        self.terms = terms
        self.menu_intro = "Оформи подписку или проверь, до какого числа она оплачена."
        self.buy_button, self.status_button = MENU_BUTTONS
        self.purchase_note = ""
        self.settings_path = settings_path
        self.settings_raw = None
        self.settings_defaults = {
            key: getattr(self, key) for key in (
                "price", "support", "sales_enabled", "terms", "menu_intro", "buy_button",
                "status_button", "purchase_note",
            )
        }
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS orders (
                payload TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                checkout_id TEXT,
                checkout_until INTEGER NOT NULL DEFAULT 0,
                first_charge TEXT UNIQUE,
                renewal_stopped INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id);
            CREATE TABLE IF NOT EXISTS payments (
                charge TEXT PRIMARY KEY,
                payload TEXT NOT NULL REFERENCES orders(payload),
                expires_at INTEGER NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS payments_order ON payments(payload);
            CREATE TABLE IF NOT EXISTS pending_checkouts (
                user_id INTEGER PRIMARY KEY,
                plan TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
        """)
        # Freeze duration at invoice creation; old invoices keep their historical plan duration.
        columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
        if "duration_days" not in columns:
            with db:
                db.execute("ALTER TABLE orders ADD COLUMN duration_days INTEGER")
                db.execute("""UPDATE orders SET duration_days = CASE
                    WHEN payload LIKE 'firevpn120:%' THEN 120
                    WHEN payload LIKE 'firevpn365:%' THEN 365 ELSE 30 END""")

    def reload_settings(self):
        if self.settings_path is None:
            return
        try:
            current = self.settings_path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            current = "{}"
        except (OSError, UnicodeError):
            logging.warning("Failed to read bot settings. Keeping the last valid configuration.")
            return
        if current == self.settings_raw:
            return
        self.settings_raw = current
        try:
            values = json.loads(current)
            if not isinstance(values, dict) or values.keys() - self.settings_defaults.keys():
                raise ValueError("Unknown setting or invalid settings object")
            settings = self.settings_defaults | values
            validate_settings(settings)
        except ValueError as error:
            logging.warning("Bot settings rejected. Keeping the last valid configuration: %s", error)
            return
        for key, value in settings.items():
            setattr(self, key, value)

    def send(self, user_id, text, **values):
        try:
            self.api.call("sendMessage", chat_id=user_id, text=text, **values)
        except TelegramError as error:
            logging.warning("Could not send bot reply: %s", error)

    def purchase_terms(self):
        price = (f"{self.price} ⭐ за 30 дней, оплата в Telegram Stars."
                 if self.price else "Оплата в Telegram Stars. Цена будет указана при открытии продаж.")
        prepaid_prices = ", ".join(
            f"{label} ({days} дней) — {amount} ⭐"
            for label, days, amount, _ in PREPAID_PLANS.values()
        )
        contact = escape(self.support) if self.support else "/paysupport"
        text = (
            f"<b>📄 Условия подписки FireVpn</b>\n\n"
            f"<b>Месячная подписка</b> · {price}\n"
            "<b>Продление</b> · Telegram списывает Stars каждые 30 дней. "
            "Отключить продление можно через /cancel. Оплаченный период сохранится.\n"
            f"<b>Разовая оплата</b> · {prepaid_prices}.\n"
            "<b>Подключение</b> · После подтверждения оплаты бот покажет срок подписки "
            "и подскажет, как связаться с поддержкой для подключения VPN.\n"
            f"<b>Вопросы и возвраты</b> · {contact}.\n"
            "<b>Срок подписки</b> · /status."
        )
        if self.terms:
            text += f'\n\n<a href="{escape(self.terms, quote=True)}">Дополнительные условия</a>'
        if self.purchase_note:
            text += "\n\n" + escape(self.purchase_note)
        return text

    def active_orders(self, user_id, now):
        return self.db.execute("""
            SELECT orders.payload, first_charge, renewal_stopped, MAX(expires_at) AS expires_at
            FROM orders JOIN payments USING (payload)
            WHERE user_id = ? AND refunded = 0 AND expires_at > ?
            GROUP BY orders.payload ORDER BY expires_at DESC
        """, (user_id, now)).fetchall()

    @staticmethod
    def date(timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%d.%m.%Y %H:%M UTC")

    def buy(self, user_id, plan="firevpn", personal_price=None):
        if plan != "firevpn" and plan not in PREPAID_PLANS:
            raise ValueError("Unknown subscription plan")
        if not self.sales_enabled:
            self.send(user_id, "Продажи пока закрыты.", reply_markup=MENU_BACK_MARKUP)
            return
        if self.active_orders(user_id, int(time.time())):
            self.send(user_id, "У тебя уже есть активная подписка. Срок можно посмотреть через /status.",
                      reply_markup=MENU_BACK_MARKUP)
            return
        prepaid = PREPAID_PLANS.get(plan)
        label, days, amount, _ = prepaid or ("1 месяц", 30, self.price, 1)
        if personal_price is not None:
            amount = personal_price
        payload = f"{plan}:" + secrets.token_urlsafe(24)
        renewal = ("Разовая оплата без автопродления." if prepaid else
                   "Подписка продлевается каждые 30 дней. Автопродление можно отключить в меню.")
        invoice_options = {} if prepaid else {"subscription_period": PERIOD}
        with self.db:
            self.db.execute(
                "INSERT INTO orders(payload, user_id, amount, duration_days) VALUES(?, ?, ?, ?)",
                (payload, user_id, amount, days),
            )
        try:
            link = self.api.call(
                "createInvoiceLink",
                title=f"FireVpn · {label}",
                description=f"Доступ на {days} дней. {renewal}",
                payload=payload,
                currency=CURRENCY,
                prices=[{"label": f"{label} FireVpn", "amount": amount}],
                **invoice_options,
            )
        except TelegramError as error:
            logging.warning("Could not create invoice: %s", error)
            with self.db:
                self.db.execute("DELETE FROM orders WHERE payload = ? AND first_charge IS NULL", (payload,))
            self.send(user_id, "Не удалось создать счёт. Попробуй выбрать тариф ещё раз.",
                      reply_markup={"inline_keyboard": [[PLANS_BACK_BUTTON]]})
            return
        self.send(
            user_id,
            f"<b>Доступ на {days} дней</b>\n\n"
            f"Стоимость — <b>{amount} ⭐</b>. {renewal}",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [
                [{"text": "Оплатить в звёздах", "url": link}],
                *([[{"text": f"Оплатить {RUBLE_PLANS[plan][1]:,}".replace(",", " ") + " ₽ через СБП",
                     "callback_data": f"{PAY_SBP_PLAN}{plan}"}]] if plan in RUBLE_PLANS else []),
                [PLANS_BACK_BUTTON],
            ]},
        )

    def begin_sbp_checkout(self, user_id, plan):
        if plan not in RUBLE_PLANS:
            return
        if RUBLE_PLANS[plan][1] > 10000:
            self.send(user_id, "Сумма превышает лимит одной транзакции.", reply_markup=MENU_BACK_MARKUP)
            return
        if self.active_orders(user_id, int(time.time())):
            self.send(user_id, "У тебя уже есть активная подписка. Срок можно посмотреть через /status.",
                      reply_markup=MENU_BACK_MARKUP)
            return
        self.db.execute(
            "INSERT INTO pending_checkouts(user_id, plan, created_at) VALUES(?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, created_at=excluded.created_at",
            (user_id, plan, int(time.time())),
        )
        label, amount_rub, days = RUBLE_PLANS[plan]
        self.send(
            user_id,
            f"<b>Тариф:</b> {label}, {days} дней — <b>{amount_rub:,}".replace(",", " ") + " ₽</b>\n\n"
            "Укажите email для оплаты. На него мы отправим чек и подтверждение платежа. "
            "Мы используем адрес для оформления и поддержки платежа.",
            parse_mode="HTML",
            reply_markup=MENU_BACK_MARKUP,
        )

    def receive_checkout_email(self, user_id, value):
        pending = self.db.execute(
            "SELECT plan, created_at FROM pending_checkouts WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not pending:
            return False
        if int(time.time()) - pending["created_at"] > 30 * 60:
            with self.db:
                self.db.execute("DELETE FROM pending_checkouts WHERE user_id = ?", (user_id,))
            self.send(user_id, "Время оформления истекло. Выбери тариф заново через /buy.",
                      reply_markup=MENU_BACK_MARKUP)
            return True
        email = value.strip()
        if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
            self.send(user_id, "Проверь email и отправь его ещё раз. Например: name@example.com",
                      reply_markup=MENU_BACK_MARKUP)
            return True
        with self.db:
            self.db.execute("DELETE FROM pending_checkouts WHERE user_id = ?", (user_id,))
        plan = pending["plan"]
        star_plan = SELECT_MONTH if plan == "firevpn" else plan
        self.send(
            user_id,
            f"Email принят: <b>{escape(email)}</b>\n\n"
            "Оплата через кассу пока недоступна. Email не сохранён, транзакция не создавалась. "
            "Выбери Telegram Stars для оплаты сейчас или попробуй позже.",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "Оплатить в Telegram Stars", "callback_data": star_plan}],
                                              [PLANS_BACK_BUTTON]]},
        )
        return True

    def checkout(self, query):
        user_id = query["from"]["id"]
        payload = query["invoice_payload"]
        query_id = query["id"]
        now = int(time.time())
        error = None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.db.execute("SELECT * FROM orders WHERE payload = ?", (payload,)).fetchone()
            if not self.sales_enabled:
                error = "Продажи пока закрыты."
            elif (not order or order["user_id"] != user_id or order["amount"] != query["total_amount"]
                  or query["currency"] != CURRENCY):
                error = "Открой свой счёт командой /buy."
            elif order["first_charge"] or self.active_orders(user_id, now):
                error = "Этот счёт уже оплачен или у тебя есть действующая подписка."
            elif self.db.execute("""
                SELECT 1 FROM orders
                WHERE user_id = ? AND checkout_until > ? AND checkout_id != ?
            """, (user_id, now, query_id)).fetchone():
                error = "Предыдущий платёж ещё обрабатывается. Проверь статус через /status."
            else:
                self.db.execute(
                    "UPDATE orders SET checkout_id = ?, checkout_until = ? WHERE payload = ?",
                    (query_id, now + CHECKOUT_WINDOW, payload),
                )
        answer = {"pre_checkout_query_id": query_id, "ok": error is None}
        if error:
            answer["error_message"] = error
        try:
            self.api.call("answerPreCheckoutQuery", **answer)
        except TelegramError as failure:
            if failure.code != 400:
                raise
            logging.warning("Telegram rejected the checkout answer.")

    def record_payment(self, user_id, payment, paid_at):
        charge = payment["telegram_payment_charge_id"]
        payload = payment["invoice_payload"]
        expires = payment.get("subscription_expiration_date")
        prepaid = PREPAID_PLANS.get(payload.partition(":")[0])
        recurring = bool(payment.get("is_recurring"))
        with self.db:
            order = self.db.execute("SELECT * FROM orders WHERE payload = ?", (payload,)).fetchone()
            if order and prepaid and not recurring:
                expires = paid_at + (order["duration_days"] or prepaid[1]) * (PERIOD // 30)
            if (not order or order["user_id"] != user_id or payment["currency"] != CURRENCY
                    or order["amount"] != payment["total_amount"] or not expires
                    or recurring == bool(prepaid)):
                logging.error("Could not match a successful payment to a FireVpn order.")
                self.send(user_id, "Платёж требует проверки. Напиши в поддержку через /paysupport.")
                return
            inserted = self.db.execute("""
                INSERT INTO payments(charge, payload, expires_at) VALUES(?, ?, ?)
                ON CONFLICT(charge) DO NOTHING
            """, (charge, payload, expires)).rowcount
            if prepaid or payment.get("is_first_recurring"):
                self.db.execute("""
                    UPDATE orders SET first_charge = COALESCE(first_charge, ?), checkout_until = 0,
                        renewal_stopped = CASE WHEN ? THEN 1 ELSE renewal_stopped END
                    WHERE payload = ?
                """, (charge, bool(prepaid), payload))
        if inserted:
            self.send(user_id, f"Оплата получена. Подписка оплачена до {self.date(expires)}. "
                      "Для подключения к FireVpn напиши в поддержку через /paysupport.")

    def record_refund(self, user_id, payment):
        with self.db:
            updated = self.db.execute("""
                UPDATE payments SET refunded = 1 WHERE charge = ? AND refunded = 0 AND payload IN (
                    SELECT payload FROM orders WHERE user_id = ? AND payload = ? AND amount = ?
                )
            """, (payment["telegram_payment_charge_id"], user_id,
                  payment["invoice_payload"], payment["total_amount"])).rowcount if payment["currency"] == CURRENCY else 0
        if updated:
            self.send(user_id, "Возврат зарегистрирован. Проверь срок подписки через /status.")

    def cancel(self, user_id):
        orders = self.active_orders(user_id, int(time.time()))
        if not orders:
            self.send(user_id, "Активной подписки нет.", reply_markup=MENU_BACK_MARKUP)
            return
        if all(order["payload"].partition(":")[0] in PREPAID_PLANS for order in orders):
            self.send(user_id, f"У тарифа нет автопродления. Доступ до {self.date(orders[0]['expires_at'])}.",
                      reply_markup=MENU_BACK_MARKUP)
            return
        for order in orders:
            if order["renewal_stopped"]:
                continue
            if not order["first_charge"]:
                self.send(user_id, "Не удалось найти первый платёж. Напиши в поддержку через /paysupport.",
                          reply_markup=MENU_BACK_MARKUP)
                return
            try:
                self.api.call(
                    "editUserStarSubscription", user_id=user_id,
                    telegram_payment_charge_id=order["first_charge"], is_canceled=True,
                )
            except TelegramError as error:
                logging.warning("Could not cancel renewal: %s", error)
                self.send(user_id, "Telegram не подтвердил отключение. Проверь подписку в Telegram "
                          "или напиши в /paysupport.", reply_markup=MENU_BACK_MARKUP)
                return
            with self.db:
                self.db.execute("UPDATE orders SET renewal_stopped = 1 WHERE payload = ?", (order["payload"],))
        self.send(user_id, f"Автопродление отключено. Подписка оплачена до {self.date(orders[0]['expires_at'])}.",
                  reply_markup=MENU_BACK_MARKUP)

    def handle(self, update):
        self.reload_settings()
        if query := update.get("pre_checkout_query"):
            self.checkout(query)
            return
        if callback := update.get("callback_query"):
            chat = callback.get("message", {}).get("chat", {})
            private_owner = chat.get("type") == "private" and chat.get("id") == callback["from"]["id"]
            action = callback.get("data")
            answer = {}
            if private_owner and action == PAY_SBP:
                answer = {"text": "Сначала выбери тариф.", "show_alert": True}
            try:
                self.api.call("answerCallbackQuery", callback_query_id=callback["id"], **answer)
            except TelegramError as error:
                logging.warning("Could not acknowledge purchase button: %s", error)
            if private_owner and action in (SELECT_MONTH, ACCEPT_TERMS):
                self.buy(chat["id"], personal_price=owner_price(callback["from"]))
            elif private_owner and action in PREPAID_PLANS:
                self.buy(chat["id"], action, personal_price=owner_price(callback["from"]))
            elif private_owner and action.startswith(CONNECT_DEVICE_PREFIX):
                device = CONNECT_DEVICES.get(action.removeprefix(CONNECT_DEVICE_PREFIX))
                if device:
                    orders = self.active_orders(chat["id"], int(time.time()))
                    if orders:
                        self.send(chat["id"], f"Подключение на {device}. Подписка оплачена до "
                                  f"{self.date(orders[0]['expires_at'])}. Для получения доступа "
                                  f"и инструкции напиши в поддержку {self.support}.",
                                  reply_markup=MENU_BACK_MARKUP)
                    else:
                        self.send(chat["id"], f"Подключение на {device}. Для подключения нужна "
                                  "оплаченная подписка. Выбери тариф.",
                                  reply_markup={"inline_keyboard": [[
                                      {"text": "Выбрать тариф", "callback_data": BACK_TO_PLANS}]]})
            elif private_owner and action.startswith(PAY_SBP_PLAN):
                self.begin_sbp_checkout(chat["id"], action.removeprefix(PAY_SBP_PLAN))
            elif private_owner and action in ("firevpn", *PREPAID_PLANS):
                self.buy(chat["id"], action, personal_price=owner_price(callback["from"]))
            elif private_owner and action == BACK_TO_MENU:
                self.handle_command(chat["id"], "/start")
            elif private_owner and action == BACK_TO_PLANS:
                self.handle_command(chat["id"], "/buy", personal_price=owner_price(callback["from"]))
            return
        if subscription := update.get("subscription"):
            state = subscription["state"]
            if state in ("active", "canceled"):
                with self.db:
                    self.db.execute("""
                        UPDATE orders SET renewal_stopped = ? WHERE payload = ? AND user_id = ?
                    """, (int(state == "canceled"), subscription["invoice_payload"], subscription["user"]["id"]))
            return
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return
        user_id = chat["id"]
        if payment := message.get("successful_payment"):
            self.record_payment(user_id, payment, message["date"])
            return
        if payment := message.get("refunded_payment"):
            self.record_refund(user_id, payment)
            return
        text = message.get("text", "").strip()
        if self.receive_checkout_email(user_id, text):
            return
        menu = {self.buy_button: "/buy", self.status_button: "/status"}
        command_text, _, command_args = text.partition(" ")
        command = menu.get(text, BUTTONS.get(text, command_text)).partition("@")[0].lower()
        actor = message.get("from", {})
        personal_price = owner_price(actor) if actor.get("id") == user_id else None
        self.handle_command(user_id, command, personal_price, command_args.strip())

    def handle_command(self, user_id, command, personal_price=None, start_payload=""):
        if command in ("/start", "start", "старт"):
            month_stars = f"{self.price} ⭐ / " if self.price else ""
            year_rubles = f"{RUBLE_PLANS['firevpn365'][1]:,}".replace(",", " ")
            welcome = ("🔥 <b>FireVpn</b>\nVPN для iPhone и Android\n\n"
                       "Тарифы FireVpn\n"
                       f"1 месяц — {month_stars}{RUBLE_PLANS['firevpn'][1]} ₽\n"
                       f"4 месяца — {PREPAID_PLANS['firevpn120'][2]} ⭐ / "
                       f"{RUBLE_PLANS['firevpn120'][1]} ₽\n"
                       f"1 год — {PREPAID_PLANS['firevpn365'][2]} ⭐ / "
                       f"{year_rubles} ₽\n\n"
                       f"{escape(self.menu_intro)}\n\n"
                       "Пользуясь FireVpn, ты автоматически принимаешь условия.\n\n"
                       + LEGAL_LINKS)
            self.send(
                user_id,
                welcome,
                parse_mode="HTML",
                reply_markup={
                    "keyboard": [
                        [{"text": SUBSCRIPTION_BUTTONS["connect"], "style": "success"}],
                        [{"text": self.buy_button}, {"text": self.status_button}],
                        [{"text": SUBSCRIPTION_BUTTONS["paysupport"]}],
                        [{"text": SUBSCRIPTION_BUTTONS["documents"]}],
                        [{"text": SUBSCRIPTION_BUTTONS["cancel"]}],
                    ],
                    "resize_keyboard": True,
                },
            )
            plan = START_CHECKOUT_PLANS.get(start_payload)
            if plan:
                self.begin_sbp_checkout(user_id, plan)
        elif command == "/buy":
            if self.sales_enabled:
                monthly_price = self.price if personal_price is None else personal_price
                lines = [f"1 месяц — <b>{monthly_price} ⭐ / {RUBLE_PLANS['firevpn'][1]} ₽</b>"]
                keyboard = [[{"text": "1 месяц", "callback_data": SELECT_MONTH}]]
                for plan, (label, _, amount, months) in PREPAID_PLANS.items():
                    if personal_price is not None:
                        amount = personal_price
                    saving = monthly_price * months - amount
                    benefit = f" · экономия {saving} ⭐" if saving > 0 and personal_price is None else ""
                    rubles = (f" / {RUBLE_PLANS[plan][1]:,} ₽".replace(",", " ")
                              if plan in RUBLE_PLANS else "")
                    lines.append(f"{label} — <b>{amount} ⭐{rubles}</b>{benefit}")
                    keyboard.append([{"text": label, "callback_data": plan}])
                keyboard.extend(MENU_BACK_MARKUP["inline_keyboard"])
                self.send(user_id, "<b>Подписка FireVpn</b>\n\n" + "\n".join(lines),
                          parse_mode="HTML", reply_markup={"inline_keyboard": keyboard})
            else:
                self.send(user_id, "Продажи пока закрыты. Условия подписки доступны по команде /terms.",
                          reply_markup=MENU_BACK_MARKUP)
        elif command == "/agree":
            self.buy(user_id, personal_price=personal_price)
        elif command == "/terms":
            self.send(user_id, self.purchase_terms(), parse_mode="HTML", reply_markup=MENU_BACK_MARKUP)
        elif command == "/documents":
            self.send(user_id, LEGAL_LINKS, parse_mode="HTML", reply_markup=MENU_BACK_MARKUP)
        elif command == "/status":
            orders = self.active_orders(user_id, int(time.time()))
            message = f"Подписка оплачена до {self.date(orders[0]['expires_at'])}." if orders else "Активной подписки нет."
            self.send(user_id, message, reply_markup=MENU_BACK_MARKUP)
        elif command == "/connect":
            self.send(user_id, "Выбери устройство для подключения:",
                      reply_markup={"inline_keyboard": [
                          [{"text": f"{CONNECT_DEVICE_ICONS[key]} {name}",
                            "callback_data": CONNECT_DEVICE_PREFIX + key}]
                          for key, name in CONNECT_DEVICES.items()
                      ] + MENU_BACK_MARKUP["inline_keyboard"]})
        elif command == "/cancel":
            self.cancel(user_id)
        elif command == "/paysupport":
            if self.support:
                self.send(user_id, f"Вопросы по оплате, возврату и подключению решает поддержка FireVpn {self.support}. "
                          f"Твой номер клиента: {user_id}.", reply_markup=MENU_BACK_MARKUP)
            else:
                self.send(user_id, "Контакт поддержки пока не настроен. Оплата отключена.",
                          reply_markup=MENU_BACK_MARKUP)


def _main(token, on_ready, runtime):
    if token is None:
        token = os.environ.get("FIREVPN_BOT_TOKEN", "").strip()
    if not re.fullmatch(TOKEN_PATTERN, token) and sys.stdin.isatty():
        prompt = "Вставь полный токен BotFather и нажми Enter: "
        read_token = input if "--show-token" in sys.argv[1:] else getpass
        token = read_token(prompt).strip()
    support = os.environ.get("FIREVPN_SUPPORT", "").strip()
    sales_enabled = os.environ.get("FIREVPN_SALES_ENABLED") == "1"
    terms = os.environ.get("FIREVPN_TERMS_URL", "").strip()
    price_text = os.environ.get("FIREVPN_PRICE_STARS", "")
    if not re.fullmatch(TOKEN_PATTERN, token):
        raise SystemExit("Токен должен содержать цифры, двоеточие и секретную часть. "
                         "Скопируй его целиком из BotFather и запусти бота ещё раз.")
    if support and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", support):
        raise SystemExit("Укажи Telegram-контакт поддержки в FIREVPN_SUPPORT.")
    price = int(price_text) if re.fullmatch(r"[0-9]{1,5}", price_text) else 0
    if sales_enabled and (not support or not 1 <= price <= 10000):
        raise SystemExit("Для продаж укажи FIREVPN_SUPPORT и цену в FIREVPN_PRICE_STARS от 1 до 10000.")
    if terms and not re.fullmatch(r"https://[^\s]+", terms):
        raise SystemExit("В FIREVPN_TERMS_URL укажи HTTPS-ссылку на дополнительные условия.")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_path = os.environ.get("FIREVPN_DB", str(Path(__file__).with_name("firevpn.sqlite3")))
    api = Telegram(token)
    try:
        identity = api.call("getMe")
        verify_identity(identity, "FireVpnApp_bot")
        runtime.enter_context(bot_instance(identity["id"]))
        verify_polling(api)
        api.call("setMyCommands", commands=[
            {"command": name, "description": description} for name, description in COMMANDS.items()
        ])
    except TelegramError as error:
        raise SystemExit(str(error)) from None

    with closing(sqlite3.connect(db_path, timeout=3)) as db:
        bot = SubscriptionBot(api, db, price, support, sales_enabled, terms, settings_path=SETTINGS_PATH)
        offset = 0
        ready = False
        while True:
            try:
                updates = api.call("getUpdates", offset=offset, timeout=25 if ready else 0,
                                   allowed_updates=["message", "pre_checkout_query", "subscription", "callback_query"])
                if not ready:
                    ready = True
                    bot.reload_settings()
                    logging.info("FireVpn bot running. New purchases enabled: %s", bot.sales_enabled)
                    if on_ready:
                        on_ready(identity["username"])
                for update in updates:
                    bot.handle(update)
                    offset = update["update_id"] + 1
            except TelegramError as error:
                if error.code in (401, 409):
                    raise SystemExit(f"{error}. Проверь токен, вебхук и что бот запущен в одном экземпляре.") from None
                logging.warning("%s. Retrying.", error)
                time.sleep(2)
            except sqlite3.OperationalError:
                logging.error("Database unavailable. Retrying without acknowledging this update.")
                time.sleep(2)


def main(token=None, on_ready=None):
    with ExitStack() as runtime:
        _main(token, on_ready, runtime)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
