"""HABITCG shop: Telegram bot + Mini App in one process.

Settings come from environment variables (see README.md) and shop.json.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp
import segno
from aiohttp import web

from meetup import Meetups

log = logging.getLogger("shop")
HERE = Path(__file__).parent
MAX_UPLOAD = 8 * 1024 * 1024
AUTH_MAX_AGE = 24 * 3600
DETAIL_FIELDS = {"name": 80, "address": 200, "unit": 30, "postal": 12, "contact": 30}

SCHEMA = """
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, descr TEXT NOT NULL DEFAULT '',
  cents INTEGER NOT NULL, stock INTEGER NOT NULL DEFAULT 0, sold INTEGER NOT NULL DEFAULT 0,
  preorder INTEGER NOT NULL DEFAULT 0, eta TEXT NOT NULL DEFAULT '',
  tiers TEXT NOT NULL DEFAULT '[]', photo TEXT NOT NULL DEFAULT '',
  hidden INTEGER NOT NULL DEFAULT 0, category TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, username TEXT NOT NULL,
  status TEXT NOT NULL, items TEXT NOT NULL, fee INTEGER NOT NULL, total INTEGER NOT NULL,
  deposit INTEGER NOT NULL,
  delivery TEXT NOT NULL, details TEXT NOT NULL, created INTEGER NOT NULL,
  expires INTEGER NOT NULL, proof TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id);
CREATE TABLE IF NOT EXISTS profiles(user_id INTEGER PRIMARY KEY, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS langs(user_id INTEGER PRIMARY KEY, lang TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bulk(user_id INTEGER PRIMARY KEY, code TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS track(order_id INTEGER, product_id INTEGER, message_id INTEGER, PRIMARY KEY(order_id, product_id));
"""

# An order goes unpaid > review > deposit > review2 > paid > done.
# "review" is the first payment being checked and "review2" is the balance.
# Without a deposit it goes straight from review to paid.
STATUS_TEXT = {"unpaid": "Waiting for payment", "review": "Payment being checked",
               "deposit": "Deposit paid, balance due", "review2": "Balance payment being checked",
               "paid": "PAID IN FULL", "done": "PAID IN FULL, sent or handed over",
               "rejected": "Cancelled, payment not confirmed", "expired": "Cancelled, not paid in time",
               "cancelled": "Cancelled", "refused": "Cancelled by the shop"}
OPEN_STATUSES = {"unpaid": "Waiting for first payment", "review": "First payment to check",
                 "deposit": "Balance customers owe you", "review2": "Balance payment to check",
                 "paid": "Paid in full, you owe the items"}
UPDATE_TITLES = {"unpaid": "🆕 NEW ORDER, waiting for payment", "review": "🔎 CUSTOMER SAYS PAID, check your bank",
                 "deposit": "💰 DEPOSIT PAID, balance still owed to you",
                 "review2": "🔎 CUSTOMER SAYS BALANCE PAID, check your bank",
                 "paid": "✅ PAID IN FULL, you owe the items", "done": "📦 COMPLETED, items sent or handed over",
                 "rejected": "❌ PAYMENT REJECTED, order cancelled", "expired": "⌛ NOT PAID IN TIME, order cancelled",
                 "cancelled": "🚫 CUSTOMER CANCELLED, not paid",
                 "refused": "🚫 YOU CANCELLED, settle the deposit with the customer"}
TRACK_ICONS = {"review": "🔎", "deposit": "💰", "review2": "🔎", "paid": "✅", "done": "📦"}
TRACK_PAUSE = 3  # seconds between orders: Telegram allows about 20 messages a minute in a group

# lang.json: English text -> [Korean, Thai, Vietnamese, Indonesian]. {0} is any text, {0#} a number and {0$} a price.
# Text that isn't in the file, such as product names, stays as it is.
LANGS = {"en": "English", "ko": "한국어", "th": "ไทย", "vi": "Tiếng Việt", "id": "Bahasa Indonesia"}
TEXTS = json.loads((HERE / "lang.json").read_text(encoding="utf-8"))
WORDS = {lang: {text: found[i] for text, found in TEXTS.items()} for i, lang in enumerate(list(LANGS)[1:])}
HOLES = {"": "(.+?)", "#": r"(\d+)", "$": r"(\$[\d,.]+?)"}
PATTERNS = {text: re.compile("".join(HOLES[x[2:-1]] if re.fullmatch(r"\{\d[#$]?\}", x) else re.escape(x)
                                     for x in re.split(r"(\{\d[#$]?\})", text))) for text in TEXTS if "{0" in text}

# action -> {status it starts from: new status}
TRANSITIONS = {
    "approve": {"review": "deposit", "review2": "paid"},
    "reject": {"review": "rejected", "review2": "deposit"},
    "balance": {"deposit": "paid"},
    "refuse": {"deposit": "refused"},
    "done": {"paid": "done"},
}
BUTTONS = {"review": [("✅ Approve", "approve"), ("❌ Reject", "reject")],
           "review2": [("✅ Approve balance", "approve"), ("❌ Reject", "reject")],
           "deposit": [("💵 Balance received", "balance")], "paid": [("📦 Mark sent / handed over", "done")]}


class Problem(Exception):
    """An error that is safe to show to the person."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def money(cents):
    return f"${cents / 100:,.2f}"


def translate(line, lang):
    words = WORDS[lang]
    if line in words:
        return words[line]
    for text, pattern in PATTERNS.items():
        if found := pattern.fullmatch(line):
            return re.sub(r"\{(\d)\}", lambda hole: words.get(found[int(hole[1]) + 1], found[int(hole[1]) + 1]), words[text])
    return line


def order_ref(order_id):
    return f"HB{order_id:05d}"


def clean_code(text):
    return " ".join(str(text or "").split()).casefold()


def unit_price(product, qty):
    """Base price, or the best bulk tier that this quantity reaches."""
    price = product["cents"]
    for tier in json.loads(product["tiers"]):
        if qty >= tier["qty"]:
            price = min(price, tier["cents"])
    return price


def paid_so_far(order):
    if order["status"] in ("paid", "done"):
        return order["total"]
    return order["deposit"] if order["status"] in ("deposit", "review2", "refused") else 0


def status_text(order):
    """Like STATUS_TEXT, but an order added by hand can be saved before anything is paid."""
    return "Not paid yet" if order["status"] == "deposit" and not order["deposit"] else STATUS_TEXT[order["status"]]


def read_orders(text):
    """Read the owner's own list: "Name $780", then lines like "2x set @buyer deposit". Gives (orders, problems)."""
    orders, problems, name, cents, usual = [], [], "", 0, None
    for line in filter(None, map(str.strip, text.splitlines())):
        word = re.search(r"\b(unpaid|paid|deposit)\b(?:\s*\$\s*([\d,]+(?:\.\d\d?)?))?\s*$", line, re.I)
        pay = (word[1].lower(), round(float(word[2].replace(",", "")) * 100) if word[2] else None) if word else None
        buyer = re.match(r"(\d{1,4})\s*x\b\s*(.*)", line[:word.start()] if word else line, re.I)
        price = re.search(r"\$\s*(\d[\d,]*(?:\.\d\d?)?)", line)
        if buyer:
            user = re.search(r"@\s*(\w{3,32})", buyer[2], re.ASCII)
            who = re.sub(r"^(sets?|upcs?|box(es)?|packs?|pcs?)\s+", "", buyer[2], flags=re.I).strip(" -,:")
            if name and cents and int(buyer[1]) and (user or who and "@" not in who):
                orders.append({"product": name, "cents": cents, "qty": int(buyer[1]), "username": user[1] if user else "",
                               "name": "" if user else who[:80], "pay": pay or usual})
                continue
        elif price:
            name = line[:price.start()].strip(" -,:")[:120] or name
            cents, usual = round(float(price[1].replace(",", "")) * 100), pay
            if name and 0 < cents < 10**8:
                continue
        problems.append(line[:100])
    return orders, problems


def amount_due(order):
    """What this order's current step is about: the first payment, the balance, or the whole sale."""
    if order["status"] in ("deposit", "review2"):
        return order["total"] - order["deposit"]
    return order["total"] if order["status"] == "paid" else order["deposit"]


def whole(value, label, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Problem(f"{label} isn't valid.")
    return value


def paynow_payload(proxy, name, cents, ref):
    """PayNow QR text (EMV format) with the amount and reference filled in."""

    def field(tag, value):
        return f"{tag}{len(value):02d}{value}"

    is_mobile = proxy.startswith("+")
    account = (field("00", "SG.PAYNOW") + field("01", "0" if is_mobile else "2")
               + field("02", proxy) + field("03", "0"))
    text = (field("00", "01") + field("01", "12") + field("26", account) + field("52", "0000")
            + field("53", "702") + field("54", f"{cents / 100:.2f}") + field("58", "SG")
            + field("59", name[:25]) + field("60", "Singapore")
            + field("62", field("01", ref)) + "6304")
    crc = 0xFFFF
    for byte in text.encode():
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return f"{text}{crc:04X}"


PAYNOW_ID = re.compile(r"\+\d{8,15}|[0-9A-Za-z]{9,10}")  # a mobile with country code, or a UEN


def image_type(data):
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise Problem("Please upload a JPG, PNG or WEBP picture.")


def check_init_data(init_data, token, now=None):
    """Verify Telegram's signature and return the signed-in user."""
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        raise Problem("Please open the shop from the Telegram bot.", 401)
    given = pairs.pop("hash", "")
    text = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    want = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want.encode(), given.encode()):
        raise Problem("Please open the shop from the Telegram bot.", 401)
    try:
        age = (now or time.time()) - int(pairs["auth_date"])
        user = json.loads(pairs["user"])
        user["id"] = int(user["id"])
    except (KeyError, ValueError, TypeError):
        raise Problem("Please open the shop from the Telegram bot.", 401)
    if age > AUTH_MAX_AGE:
        raise Problem("This page has been open too long. Close it and open the shop again.", 401)
    return user


class Shop:
    def __init__(self, env=os.environ):
        self.token = env["BOT_TOKEN"]
        self.url = env["PUBLIC_URL"].rstrip("/")
        self.admins = {int(x) for x in env.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
        self.updates_chats = [int(x) for x in env.get("UPDATES_CHAT_ID", "").replace(" ", "").split(",") if x]
        self.api = env.get("TELEGRAM_API", "https://api.telegram.org").rstrip("/")
        self.config = json.loads((HERE / "shop.json").read_text(encoding="utf-8"))
        percent = self.config["deposit_percent"]
        if not isinstance(percent, int) or not 0 <= percent <= 100:
            raise SystemExit("deposit_percent in shop.json must be a whole number from 0 to 100.")
        self.config.update(paynow_id=env.get("PAYNOW_ID", "").replace(" ", ""), paynow_name=env.get("PAYNOW_NAME", "").strip(),
                           support=env.get("SUPPORT_USERNAME", "").strip().lstrip("@"))
        self.data = Path(env.get("DATA_DIR", HERE / "data"))
        for folder in ("photos", "proofs"):
            (self.data / folder).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.data / "shop.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "category" not in {row["name"] for row in self.db.execute("PRAGMA table_info(products)")}:
            self.db.execute("ALTER TABLE products ADD COLUMN category TEXT NOT NULL DEFAULT ''")  # older shops
        for table, column in (("products", "topic INTEGER NOT NULL DEFAULT 0"), ("products", "payqr TEXT NOT NULL DEFAULT ''"),
                              ("orders", "tracked TEXT NOT NULL DEFAULT ''")):
            if column.split()[0] not in {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")  # older shops
        self.config.update(json.loads(self.setting("shop") or "{}"))  # what the owner changed on the settings page
        self.http = None
        self.background = set()
        self.code_tries = {}  # user -> times of wrong bulk price codes in the last hour
        self.pending = {}  # lists of orders waiting for the owner to tap Save
        self.refusal = ""
        self.meetups = Meetups(self.token, self.api, self.admins, self.data, self.in_language, self.open_orders,
                               self.setting, self.save_setting)
        if not self.db.execute("SELECT 1 FROM products").fetchone():
            self.add_samples()

    def add_samples(self):
        samples = json.loads((HERE / "samples.json").read_text(encoding="utf-8"))
        with self.db:
            for p in samples:
                self.db.execute(
                    "INSERT INTO products(name,descr,cents,stock,preorder,eta,tiers,category) VALUES(?,?,?,?,?,?,?,?)",
                    (p["name"], p["descr"], p["cents"], p["stock"], int(bool(p.get("eta"))),
                     p.get("eta", ""), json.dumps(p.get("tiers", [])), p.get("category", "")))

    # ---------- Telegram ----------

    def lang(self, user_id, phone=""):
        """The language someone chose. Until they choose, it is their phone's if the shop has it, or else English."""
        row = self.db.execute("SELECT lang FROM langs WHERE user_id=?", (user_id,)).fetchone()
        if not row and (phone := (phone or "").split("-")[0]) in WORDS:
            self.set_lang(user_id, phone)
            return phone
        return row["lang"] if row else "en"

    def set_lang(self, user_id, lang):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO langs VALUES(?,?)", (user_id, lang))

    def in_language(self, chat, text, markup):
        """A message and its buttons in the language this person chose."""
        if (lang := self.lang(chat)) != "en":
            text = "\n".join(translate(line, lang) for line in text.split("\n"))
            for row in (markup or {}).get("inline_keyboard", []):
                for button in row:
                    button["text"] = translate(button["text"], lang)
        return text, markup

    def open_orders(self, user_id):
        """Order numbers this customer could be picking up, newest first."""
        return [order_ref(row["id"]) for row in self.db.execute(
            "SELECT id FROM orders WHERE user_id=? AND status IN('deposit','review2','paid') ORDER BY id DESC LIMIT 5", (user_id,))]

    async def call(self, method, _photo=None, **params):
        if method in ("sendMessage", "editMessageText") and "parse_mode" not in params:
            params["text"], _ = self.in_language(params["chat_id"], params["text"], params.get("reply_markup"))
        try:
            if _photo:
                form = aiohttp.FormData()
                for key, value in params.items():
                    form.add_field(key, value if isinstance(value, str) else json.dumps(value))
                form.add_field(_photo[0], _photo[1], filename=_photo[2])
                body = {"data": form}
            else:
                body = {"json": params}
            async with self.http.post(f"{self.api}/bot{self.token}/{method}",
                                      timeout=aiohttp.ClientTimeout(total=70), **body) as resp:
                answer = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            # Only the error type: the full text can contain the token.
            log.warning("Telegram %s failed: %s", method, type(err).__name__)
            return None
        if not answer.get("ok"):
            log.warning("Telegram %s refused: %s", method, answer.get("description"))
            self.refusal = str(answer.get("description"))
            return None
        return answer["result"]

    def later(self, coroutine):
        """Run a notification without making the customer wait for it."""
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    def page_button(self, text, view=""):
        """A button that opens the shop, on a given page if asked."""
        return {"text": text, "web_app": {"url": f"{self.url}/?view={view}" if view else self.url}}

    def shop_button(self, text="🛍 Open the shop", view=""):
        return {"inline_keyboard": [[self.page_button(text, view)]]}

    def menu(self, admin=False):
        return {"inline_keyboard": [
            [self.page_button("🛍 Open the shop")],
            [self.page_button("🛒 Cart", "cart"), self.page_button("💳 Pay now", "pay")],
            [self.page_button("🏠 Address", "profile"), {"text": "📜 History", "callback_data": "m:history"}],
            [{"text": "🧾 My invoice", "callback_data": "m:invoice"}, self.page_button("📋 Shop terms", "terms")],
            [{"text": "📅 Book a meetup", "callback_data": "u:book"}, {"text": "🗂 My meetups", "callback_data": "u:mine"}],
            [{"text": "🌐 Language / 언어 / ภาษา", "callback_data": "m:lang"}],
            *([[{"text": "🛠 Meetup admin", "callback_data": "a:menu"}]] if admin else [])]}

    def welcome(self, user_id):
        text = self.config["welcome"] + ("\n\n/cart: See your cart\n/invoice: Get your latest invoice\n/address: Your delivery address"
                                         "\n/history: Your past purchases\n/book: Book a meetup"
                                         "\n/mybookings: Your meetups\n/language: Change language")
        if self.config["support"]:
            text += f"\n\nQuestions? Message @{self.config['support']}"
        return text, self.menu(user_id in self.admins)

    @staticmethod
    def lang_menu():
        return {"inline_keyboard": [[{"text": name, "callback_data": f"l:{lang}"}] for lang, name in LANGS.items()]}

    async def tell(self, user_id, text):
        await self.call("sendMessage", chat_id=user_id, text=text,
                        reply_markup=self.shop_button("View my orders", "orders"))

    def order_text(self, order):
        details = json.loads(order["details"])
        who = f"@{order['username']}" if order["username"] else f"user {order['user_id']}"
        lines = [f"Order {order_ref(order['id'])} from {who}", ""]
        lines += [f"{i['qty']} x {i['name']} @ {money(i['cents'])}" for i in json.loads(order["items"])]
        lines += ["", f"Total: {money(order['total'])}", order["delivery"] + (f" ({money(order['fee'])})" if order["fee"] else "")]
        if order["deposit"] < order["total"]:
            lines += [f"Deposit: {money(order['deposit'])}", f"Balance: {money(order['total'] - order['deposit'])}"]
        lines += [details[f] for f in DETAIL_FIELDS if details.get(f)]
        return "\n".join(lines)

    def buttons(self, order):
        """Each button carries the status it was made for, so an old button can't approve a newer payment."""
        row = [{"text": text, "callback_data": f"o:{action}:{order['id']}:{order['status']}"}
               for text, action in BUTTONS.get(order["status"], [])]
        return {"inline_keyboard": [row] if row else []}

    def invoice_text(self, order):
        """The customer's invoice as a Telegram message."""
        details = json.loads(order["details"])
        day = time.strftime("%d %b %Y", time.gmtime(order["created"] + 8 * 3600))  # Singapore time
        items = json.loads(order["items"])
        lines = [f"🧾 INVOICE {order_ref(order['id'])}", f"{self.config['name']}, {day}",
                 f"Billed to: {details['name']}", ""]
        lines += [f"{i['qty']} x {i['name']} @ {money(i['cents'])} = {money(i['qty'] * i['cents'])}"
                  for i in items[:30]]
        if len(items) > 30:
            lines.append(f"...and {len(items) - 30} more, listed in the shop")
        lines += [order["delivery"] + (f": {money(order['fee'])}" if order["fee"] else ""), "", f"TOTAL: {money(order['total'])}"]
        if order["deposit"] < order["total"] and order["status"] not in ("rejected", "expired", "cancelled"):
            lines += [f"Deposit: {money(order['deposit'])}", f"Balance: {money(order['total'] - order['deposit'])}",
                      f"Paid so far: {money(paid_so_far(order))}"]
        lines += [f"Status: {STATUS_TEXT[order['status']]}"]
        return "\n".join(lines)

    async def send_invoice(self, order_id):
        order = self.order(order_id)
        button = ("💳 Pay now", "pay") if order["status"] in ("unpaid", "deposit") else ("View my orders", "orders")
        await self.call("sendMessage", chat_id=order["user_id"], text=self.invoice_text(order),
                        reply_markup=self.shop_button(*button))

    def totals(self):
        found = {status: [0, 0] for status in OPEN_STATUSES}
        marks = ",".join("?" * len(found))
        for order in self.db.execute(f"SELECT * FROM orders WHERE status IN({marks})", tuple(found)):
            found[order["status"]][0] += 1
            found[order["status"]][1] += amount_due(order)
        return "\n".join(f"{OPEN_STATUSES[key]}: {n}" + (f" ({money(cents)})" if n else "")
                         for key, (n, cents) in found.items())

    def post_update(self, order_id):
        """Tell the owner's updates chat that an order changed. Leaves out addresses and phone numbers."""
        if not self.updates_chats:
            return
        order = self.order(order_id)
        items = ", ".join(f"{i['qty']} x {i['name']}" for i in json.loads(order["items"]))
        text = (f"{UPDATE_TITLES[order['status']]}\nOrder: {order_ref(order_id)}\n"
                f"Customer: {self.customer(order)}\nItems: {items[:2500]}\nTotal: {money(order['total'])}\n"
                f"Paid so far: {money(paid_so_far(order))}\n"
                f"Delivery: {order['delivery']}\n\n{self.totals()}")
        for chat in self.updates_chats:
            self.later(self.call("sendMessage", chat_id=chat, text=text))

    @staticmethod
    def customer(order):
        name = json.loads(order["details"])["name"]
        return f"{name} (@{order['username']})" if order["username"] and order["user_id"] else name

    def summary(self):
        text = [self.totals()]
        for status, label in OPEN_STATUSES.items():
            if status == "deposit":
                continue  # usually a long list: the total above is enough, and /list has the names
            rows = self.db.execute("SELECT * FROM orders WHERE status=? ORDER BY id LIMIT 20", (status,)).fetchall()
            if rows:
                text.append(f"{label}:\n" + "\n".join(
                    f"{order_ref(o['id'])} {self.customer(o)} {money(amount_due(o))}" for o in rows))
        return "\n\n".join(text)

    async def send_proof_to_admins(self, order_id):
        order = self.order(order_id)
        proof = self.data / "proofs" / order["proof"]
        text = f"CHECK YOUR BANK FOR {money(amount_due(order))}\n\n{self.order_text(order)}"
        buttons = self.buttons(order)
        for admin in self.admins:
            common = {"chat_id": admin, "caption": text[:1000], "reply_markup": buttons}
            picture = proof.read_bytes()
            if not await self.call("sendPhoto", _photo=("photo", picture, proof.name), **common):
                await self.call("sendDocument", _photo=("document", picture, proof.name), **common)

    async def on_update(self, update):
        if await self.meetups.take(update):
            return
        if query := update.get("callback_query"):
            await self.on_button(query)
            return
        message = update.get("message") or {}
        sender = message.get("from") or {}
        if not message.get("chat") or sender.get("is_bot"):
            return  # never answer another bot, so two bots can't loop
        chat, private = message["chat"]["id"], message["chat"].get("type") == "private"
        words = (message.get("text") or "").split()
        command = words[0].split("@")[0].lower() if words else ""
        markup = None
        if private:
            self.lang(chat, sender.get("language_code"))
        if command == "/id":
            text = f"Your Telegram ID is {chat}" if private else f"This chat's ID is {chat}"
        elif command == "/summary" and sender.get("id") in self.admins and (private or chat in self.updates_chats):
            text = self.summary()
        elif command == "/list" and sender.get("id") in self.admins and (private or str(chat) == self.setting("track_chat")):
            if not await self.send_list(chat):
                await self.call("sendMessage", chat_id=chat, text="No open orders right now.")
            return
        elif command == "/add" and private and sender.get("id") in self.admins:
            text, markup = self.preview_orders(message["text"].split(None, 1)[1] if len(words) > 1 else "")
        elif command == "/track" and sender.get("id") in self.admins:
            text = await self.on_track(message["chat"], private, words[1:] == ["off"])
        elif not private:
            return
        elif command == "/invoice":
            await self.on_invoice(chat, words[1] if len(words) > 1 else "")
            return
        elif command == "/history":
            await self.on_history(chat)
            return
        elif command == "/cart":
            text, markup = "Tap below to see your cart.", self.shop_button("🛒 Open my cart", "cart")
        elif command == "/code":
            try:
                self.unlock_bulk(sender, " ".join(words[1:]))
                text, markup = "Bulk prices unlocked. You'll see them on each product.", self.shop_button()
            except Problem as err:
                text = err.message if len(words) > 1 else "Send /code followed by your code."
        elif command in ("/language", "/lang"):
            text, markup = "🌐 Language / 언어 / ภาษา / Ngôn ngữ / Bahasa", self.lang_menu()
        elif command == "/address":
            text, markup = self.address_text(chat), self.shop_button("🏠 Change my address", "profile")
        else:
            text, markup = self.welcome(chat)
        await self.call("sendMessage", chat_id=chat, text=text, **({"reply_markup": markup} if markup else {}))

    def address_text(self, user_id):
        row = self.db.execute("SELECT details FROM profiles WHERE user_id=?", (user_id,)).fetchone()
        details = json.loads(row["details"]) if row else {}
        if not details.get("address"):
            return "You haven't saved a delivery address yet."
        return "Your saved address:\n" + "\n".join(details[f] for f in DETAIL_FIELDS if details.get(f))

    async def on_history(self, user_id):
        rows = self.db.execute("SELECT * FROM orders WHERE user_id=? AND status IN('deposit','review2','paid','done') "
                               "ORDER BY id DESC LIMIT 20", (user_id,)).fetchall()
        text = "Your past purchases:\n" + "\n".join(
            f"{order_ref(o['id'])}: {money(o['total'])}, {STATUS_TEXT[o['status']]}" for o in rows
        ) + "\n\nFor an invoice, send /invoice and the order number." if rows else "No past purchases yet."
        await self.call("sendMessage", chat_id=user_id, text=text, reply_markup=self.shop_button("View my orders", "orders"))

    async def on_invoice(self, user_id, ref):
        number = ref.upper().removeprefix("HB")
        if ref and not (number.isascii() and number.isdigit() and len(number) < 12):
            row = None
        elif ref:
            row = self.db.execute("SELECT id FROM orders WHERE user_id=? AND id=?", (user_id, int(number))).fetchone()
        else:
            row = self.db.execute("SELECT id FROM orders WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchone()
        if row:
            await self.send_invoice(row["id"])
        else:
            await self.call("sendMessage", chat_id=user_id, text="I couldn't find that invoice." if ref
                            else "You have no invoices yet.", reply_markup=self.shop_button())

    async def on_button(self, query):
        if query.get("data") in ("m:history", "m:invoice"):  # the customer menu, always about the person who tapped
            await self.call("answerCallbackQuery", callback_query_id=query["id"])
            user_id = query["from"]["id"]
            await (self.on_history(user_id) if query["data"] == "m:history" else self.on_invoice(user_id, ""))
            return
        if query.get("data") == "u:menu":  # "Main menu" on a meetup message turns that message into the shop's menu
            await self.call("answerCallbackQuery", callback_query_id=query["id"])
            text, markup = self.welcome(query["from"]["id"])
            if query.get("message"):
                await self.call("editMessageText", chat_id=query["message"]["chat"]["id"], message_id=query["message"]["message_id"],
                                text=text, reply_markup=markup)
            return
        if query.get("data") == "m:lang" or query.get("data", "").startswith("l:"):
            user_id, lang = query["from"]["id"], query["data"][2:]
            await self.call("answerCallbackQuery", callback_query_id=query["id"])
            if lang in LANGS:
                self.set_lang(user_id, lang)
                text, markup = self.welcome(user_id)
            else:
                text, markup = "🌐 Language / 언어 / ภาษา / Ngôn ngữ / Bahasa", self.lang_menu()
            await self.call("sendMessage", chat_id=user_id, text=text, reply_markup=markup)
            return
        answer = "You can't do that."
        if query["from"]["id"] in self.admins and query.get("data", "").startswith("add:"):
            _, key, pay = query["data"].split(":")
            orders = self.pending.pop(key, None)
            answer = ("Not saved." if pay == "no" else self.add_orders(orders, pay)) if orders else "Already used. Send the list again if needed."
            if query.get("message"):
                await self.call("editMessageReplyMarkup", chat_id=query["message"]["chat"]["id"],
                                message_id=query["message"]["message_id"], reply_markup={"inline_keyboard": []})
                await self.call("sendMessage", chat_id=query["message"]["chat"]["id"], text=answer)
                answer = ""
        elif query["from"]["id"] in self.admins:
            try:
                _, action, order_id, seen = query.get("data", "").split(":")
                order = self.move_order(int(order_id), action, seen)
                answer = f"{order_ref(order['id'])}: {STATUS_TEXT[order['status']]}"
            except ValueError:
                answer = "Unknown button."
            except Problem as err:
                answer = err.message
            message = query.get("message")
            if message and query.get("data", "").startswith("o:"):
                order = self.find_order((query["data"].split(":") + ["", ""])[2])
                if order:
                    await self.call("editMessageCaption", chat_id=message["chat"]["id"],
                                    message_id=message["message_id"],
                                    caption=f"{self.order_text(order)[:900]}\n\nStatus: {STATUS_TEXT[order['status']]}",
                                    reply_markup=self.buttons(order))
        await self.call("answerCallbackQuery", callback_query_id=query["id"], text=answer)

    async def poll(self):
        commands = {"start": "Open the shop", "cart": "See your cart", "invoice": "Your latest invoice",
                    "address": "Your delivery address", "history": "Your past purchases", "book": "Book a meetup",
                    "mybookings": "Your meetups", "language": "Change language"}
        for lang in LANGS:
            await self.call("setMyCommands", commands=[
                {"command": k, "description": v if lang == "en" else translate(v, lang)} for k, v in commands.items()],
                **({} if lang == "en" else {"language_code": lang}))
        await self.call("setChatMenuButton", menu_button={
            "type": "web_app", "text": "Shop", "web_app": {"url": self.url}})
        offset = 0
        while True:
            updates = await self.call("getUpdates", offset=offset, timeout=50,
                                      allowed_updates=["message", "callback_query"])
            if updates is None:
                await asyncio.sleep(3)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    await self.on_update(update)
                except Exception:
                    log.exception("Could not handle an update")

    # ---------- The tracking group: one topic per product, one message per order ----------

    async def on_track(self, chat, private, off):
        if off:
            self.save_setting("track_chat", "")
            return "Tracking is off. Send /track in a group to start again."
        if private:
            return ("To track orders by product:\n1. Make a new private group just for you.\n2. In the group's settings, turn on Topics.\n"
                    "3. Add this bot and make it an admin with Manage Topics on.\n4. Send /track in that group.")
        if not chat.get("is_forum"):
            return "First turn on Topics in this group's settings, then send /track again."
        me = await self.call("getChatMember", chat_id=chat["id"], user_id=int(self.token.split(":")[0]))
        if not me or not me.get("can_manage_topics"):
            return "First make me an admin of this group with Manage Topics on, then send /track again."
        if self.setting("track_chat") != str(chat["id"]):
            with self.db:  # a new group: post the open orders, and leave out the finished ones
                self.db.execute("DELETE FROM track")
                self.db.execute("UPDATE products SET topic=0")
                self.db.execute("UPDATE orders SET tracked=CASE WHEN status IN('review','deposit','review2','paid') THEN '' ELSE status END "
                                "WHERE status<>'unpaid'")
            self.save_setting("track_chat", str(chat["id"]))
        return ("Tracking is on. Each product gets its own topic when its first paid order comes in, and each order is one message "
                "that updates itself. Customer names show here, so keep this group private.")

    async def track_loop(self):
        while True:
            try:
                if chat := self.setting("track_chat"):
                    for order in self.db.execute(
                            "SELECT * FROM orders WHERE tracked<>status AND (tracked<>'' OR status IN('review','deposit','review2','paid','done')) "
                            "ORDER BY id LIMIT 20").fetchall():
                        if not await self.track(int(chat), order):
                            await asyncio.sleep(30)  # Telegram is busy or unreachable: nothing is lost, try again
                            break
                        await asyncio.sleep(TRACK_PAUSE)
            except Exception:
                log.exception("Could not update the tracking group")
            await asyncio.sleep(2)

    # ---------- Orders taken outside the bot, added by the owner with /add ----------

    def find_product(self, name):
        return next((p for p in self.db.execute("SELECT * FROM products WHERE hidden<2 ORDER BY hidden,id")
                     if p["name"].strip().casefold() == name.casefold()), None)

    def preview_orders(self, text):
        """What /add understood, with buttons to save it. Nothing is saved yet."""
        if not text:
            return ("To add orders you took outside the bot, send them like this:\n\n/add\nVday Box $47\n2x @buyer paid\n1x John deposit\n"
                    "1x @friend unpaid\n\n\"deposit\" means the usual deposit. For another amount, write deposit $50. You can leave these words out "
                    "and choose for everyone with a button."), None
        orders, problems = read_orders(text)
        if problems or not orders:
            return ("Nothing was saved. I couldn't read these lines:\n\n" + "\n".join(problems[:20]) if problems else
                    "I found no orders in that."), None
        lines, last = [], None
        for o in orders:
            if last != (o["product"], o["cents"]):
                last = o["product"], o["cents"]
                count = sum(x["qty"] for x in orders if (x["product"], x["cents"]) == last)
                lines += ["", f"📦 {o['product']}, {money(o['cents'])} each ({count})"]
            lines.append(f"{o['qty']}x {'@' + o['username'] if o['username'] else o['name']}"
                         + (f", {o['pay'][0]}" + (f" {money(o['pay'][1])}" if o["pay"][1] else "") if o["pay"] else ""))
        text = f"Please check this. {len(orders)} orders, {money(sum(o['qty'] * o['cents'] for o in orders))} in total:\n" + "\n".join(lines)
        text = text[:3300] + ("\n..." if len(text) > 3300 else "")
        names = dict.fromkeys(o["product"] for o in orders)
        if new := [n for n in names if not self.find_product(n)]:
            text += "\n\nNot in your shop yet, so I'll add as hidden products: " + ", ".join(new)[:400]
        saved = {(i["name"].casefold(), i["cents"], i["qty"], o["username"] or json.loads(o["details"])["name"])
                 for o in self.db.execute("SELECT * FROM orders WHERE user_id=0 AND status IN('deposit','paid')") for i in json.loads(o["items"])}
        if again := sum((o["product"].casefold(), o["cents"], o["qty"], o["username"] or o["name"]) in saved for o in orders):
            text += f"\n\n⚠️ {again} of these look already added. Saving adds them again."
        text += "\n\nYour stock numbers won't change, and customers won't be messaged."
        key = secrets.token_hex(4)
        self.pending[key] = orders
        if all(o["pay"] for o in orders):
            choices = [("💾 Save", "unpaid")]
        else:
            text += "\n\nWhat have they paid so far? Tap one to save."
            choices = [("💰 Deposit paid", "deposit"), ("✅ Paid in full", "paid"), ("⏳ Not paid yet", "unpaid")]
        return text, {"inline_keyboard": [[{"text": label, "callback_data": f"add:{key}:{pay}"}] for label, pay in [*choices, ("✖️ Don't save", "no")]]}

    def add_orders(self, orders, usual):
        percent, now = self.config["deposit_percent"], int(time.time())
        with self.db:
            for o in orders:
                product = self.find_product(o["product"])
                product_id = product["id"] if product else self.db.execute(
                    "INSERT INTO products(name,cents,hidden) VALUES(?,?,1)", (o["product"], o["cents"])).lastrowid
                total = o["qty"] * o["cents"]
                pay, amount = o["pay"] or (usual, None)
                paid = {"paid": total, "unpaid": 0}.get(pay, (total * percent + 50) // 100 if amount is None else min(amount, total))
                item = {"id": product_id, "name": product["name"] if product else o["product"], "qty": o["qty"], "cents": o["cents"]}
                self.db.execute("INSERT INTO orders(user_id,username,status,items,fee,total,deposit,delivery,details,created,expires)"
                                " VALUES(0,?,?,?,0,?,?,'Added by hand',?,?,0)",
                                (o["username"], "paid" if paid == total else "deposit", json.dumps([item]), total, paid,
                                 json.dumps({"name": o["name"] or "@" + o["username"]}), now))
                self.db.execute("UPDATE products SET sold=sold+? WHERE id=?", (o["qty"], product_id))
        return f"Saved {len(orders)} orders. Send /list to see them."

    def order_list(self):
        """Who bought what: every confirmed or just paid order that hasn't been sent, by product and price."""
        products = {}
        for order in self.db.execute("SELECT * FROM orders WHERE status IN('review','deposit','review2','paid') ORDER BY id"):
            who = "@" + order["username"] if order["username"] else json.loads(order["details"])["name"]
            icon = "⏳" if status_text(order) == "Not paid yet" else TRACK_ICONS[order["status"]]
            for item in json.loads(order["items"]):
                name = self.db.execute("SELECT name FROM products WHERE id=?", (item["id"],)).fetchone()["name"]
                buyers = products.setdefault((item["id"], name), {}).setdefault(item["cents"], {})
                key = (order["user_id"], who, icon)
                buyers[key] = buyers.get(key, 0) + item["qty"]
        blocks = []
        for (_, name), prices in sorted(products.items()):
            total = sum(sum(buyers.values()) for buyers in prices.values())
            lines = [f"📦 <b>{html.escape(name)}</b>", f"Total: {total}"]
            for cents, buyers in sorted(prices.items()):
                lines += ["", f"<b>{money(cents)} each</b> ({sum(buyers.values())})"]
                lines += [f"{qty}x {html.escape(who)} {icon}" for (_, who, icon), qty in buyers.items()]
            blocks.append("\n".join(lines))
        return blocks

    async def send_list(self, chat):
        """Send the list, split where Telegram's 4,096 character limit needs it. False if there was nothing to send."""
        blocks = self.order_list()
        if not blocks:
            return False
        now = time.gmtime(time.time() + 8 * 3600)  # Singapore time
        text = "\n\n➖➖➖➖➖➖\n\n".join([f"📋 <b>ORDER LIST</b>\n{time.strftime('%d %b %Y, %I:%M %p', now)}", *blocks,
                                      "✅ paid in full  💰 deposit paid  🔎 checking payment  ⏳ not paid yet"])
        parts = [""]
        for line in text.split("\n"):
            if len(parts[-1]) + len(line) > 3500:
                parts.append("")
            parts[-1] += line + "\n"
        for part in parts:
            if not await self.call("sendMessage", chat_id=chat, text=part, parse_mode="HTML"):
                raise RuntimeError("the order list could not be sent")
            await asyncio.sleep(1)
        return True

    async def list_loop(self):
        """Send the list once a day at 12am Singapore time, or as soon as the bot is back if it was down then."""
        while True:
            try:
                today = str(int(time.time() + 8 * 3600) // 86400)
                if self.setting("list_day") != today:
                    if self.setting("list_day"):  # empty only on the very first run
                        for chat in [int(self.setting("track_chat"))] if self.setting("track_chat") else self.admins:
                            await self.send_list(chat)
                    self.save_setting("list_day", today)
            except Exception as err:
                log.warning("Nightly list: %s", err)
                await asyncio.sleep(60)
            await asyncio.sleep(10)

    async def track(self, chat, order):
        for item in json.loads(order["items"]):
            text = (f"{TRACK_ICONS.get(order['status'], '❌') if order['deposit'] else '⏳'} {status_text(order)}\n{item['qty']} x {item['name']}\n"
                    f"{self.customer(order)}\n{order_ref(order['id'])}, {order['delivery']}")
            key = (order["id"], item["id"])
            posted = self.db.execute("SELECT message_id FROM track WHERE order_id=? AND product_id=?", key).fetchone()
            if posted:
                done = await self.call("editMessageText", chat_id=chat, message_id=posted["message_id"], text=text)
                if not done and "not modified" not in self.refusal and "not found" not in self.refusal:
                    return False
                continue
            topic = self.db.execute("SELECT topic FROM products WHERE id=?", (item["id"],)).fetchone()["topic"]
            sent = topic and await self.call("sendMessage", chat_id=chat, message_thread_id=topic, text=text)
            if not sent:
                if topic and "thread not found" not in self.refusal:
                    return False
                made = await self.call("createForumTopic", chat_id=chat, name=item["name"][:128])
                if not made:
                    return False
                topic = made["message_thread_id"]
                with self.db:
                    self.db.execute("UPDATE products SET topic=? WHERE id=?", (topic, item["id"]))
                sent = await self.call("sendMessage", chat_id=chat, message_thread_id=topic, text=text)
                if not sent:
                    return False
            with self.db:
                self.db.execute("INSERT INTO track VALUES(?,?,?)", (*key, sent["message_id"]))
        with self.db:
            self.db.execute("UPDATE orders SET tracked=? WHERE id=?", (order["status"], order["id"]))
        return True

    # ---------- Orders ----------

    def order(self, order_id):
        row = self.db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            raise Problem("Order not found.", 404)
        return row

    def find_order(self, text):
        return self.order(int(text)) if text.isdigit() and self.db.execute(
            "SELECT 1 FROM orders WHERE id=?", (int(text),)).fetchone() else None

    def release(self, order, status):
        """Close an unpaid order and put its items back on sale."""
        self.db.execute("UPDATE orders SET status=? WHERE id=?", (status, order["id"]))
        for item in json.loads(order["items"]) if order["user_id"] else []:  # orders added by hand never took stock
            self.db.execute("UPDATE products SET stock=stock+? WHERE id=?", (item["qty"], item["id"]))

    def expire(self):
        late = self.db.execute("SELECT * FROM orders WHERE status='unpaid' AND expires<=?",
                               (int(time.time()),)).fetchall()
        for order in late:
            with self.db:
                self.release(order, "expired")
            self.post_update(order["id"])
            self.later(self.tell(order["user_id"],
                                 f"Order {order_ref(order['id'])} wasn't paid in time, so it was cancelled. "
                                 "If you already paid, please message us with the order number."))

    async def expire_loop(self):
        while True:
            try:
                self.expire()
            except Exception:
                log.exception("Could not expire orders")
            await asyncio.sleep(10)

    def move_order(self, order_id, action, seen):
        """Owner's decision. `seen` is the status the owner was looking at when they pressed the button."""
        order = self.order(order_id)
        old = order["status"]
        new = TRANSITIONS.get(action, {}).get(old)
        if not new or seen != old:
            raise Problem(f"{order_ref(order_id)} has changed: {STATUS_TEXT[old]}. Nothing was done.", 409)
        if old == "review" and new == "deposit" and order["deposit"] == order["total"]:
            new = "paid"
        items = json.loads(order["items"])
        with self.db:
            if new in ("rejected", "refused"):
                self.release(order, new)
            else:
                self.db.execute("UPDATE orders SET status=? WHERE id=?", (new, order_id))
            sold = 1 if old == "review" and new != "rejected" else -1 if new == "refused" else 0
            for item in items if sold else []:
                self.db.execute("UPDATE products SET sold=sold+? WHERE id=?", (sold * item["qty"], item["id"]))
        ref, balance = order_ref(order_id), money(order["total"] - order["deposit"])
        if old == "review2" and new == "deposit":
            text = (f"We couldn't confirm the balance payment of {balance} for order {ref}. "
                    "Your order and deposit are safe. Please check and upload the screenshot again, or message us.")
        else:
            text = {"deposit": f"Deposit received for order {ref}. Your items are reserved! The balance of {balance} "
                               "is due before we send or hand over your order. You can pay it from the Orders tab.",
                    "paid": f"Order {ref} is paid in full. Thank you! We'll update you when it's on the way or ready.",
                    "rejected": f"We couldn't confirm the payment for order {ref}, so it was cancelled. Please message us if this is wrong.",
                    "refused": f"Order {ref} was cancelled by the shop. Please message us about your deposit.",
                    "done": f"Order {ref} has been sent or handed over. Enjoy!"}[new]
        self.post_update(order_id)
        if not order["user_id"]:  # added by hand: there is no chat to write to
            return self.order(order_id)
        if new in ("deposit", "paid") and action != "reject":
            self.later(self.send_invoice(order_id))
        self.later(self.tell(order["user_id"], text))
        return self.order(order_id)

    def place_order(self, user, body):
        self.expire()
        main_way = self.setting("payqr") or self.config["paynow_id"] and self.config["paynow_name"]
        if not main_way and not self.db.execute("SELECT 1 FROM products WHERE hidden=0 AND payqr<>''").fetchone():
            raise Problem("The shop isn't taking orders yet: payment details haven't been set up.", 503)
        if self.db.execute("SELECT 1 FROM orders WHERE user_id=? AND status='unpaid'", (user["id"],)).fetchone():
            raise Problem("You have an unpaid order. Pay or cancel it first.", 409)
        method = next((d for d in self.config["delivery"] if d["id"] == body.get("delivery")), None)
        if not method:
            raise Problem("Choose how you want to get your order.")
        details = self.clean_details(body.get("details"))
        needed = ["name", "contact"] + (["address", "postal"] if method["needs_address"] else [])
        if missing := [f for f in needed if not details[f]]:
            raise Problem(f"Please fill in: {', '.join(missing)}.")
        cart = body.get("items")
        if not isinstance(cart, list) or not 1 <= len(cart) <= 50:
            raise Problem("Your cart is empty.")
        wanted = {}
        for line in cart:
            if not isinstance(line, dict):
                raise Problem("Your cart isn't valid.")
            product_id = whole(line.get("id"), "An item", 1, 10**9)
            wanted[product_id] = wanted.get(product_id, 0) + whole(line.get("qty"), "A quantity", 1, 10000)
        items, total, bulk = [], 0, self.sees_bulk(user["id"])
        for product_id, qty in wanted.items():
            p = self.db.execute("SELECT * FROM products WHERE id=? AND hidden=0", (product_id,)).fetchone()
            if not p:
                raise Problem("An item in your cart is no longer for sale. Please remove it.", 409)
            if p["stock"] < qty:
                raise Problem(f"Only {p['stock']} left of {p['name']}.", 409)
            price = unit_price(p, qty) if bulk else p["cents"]
            items.append({"id": p["id"], "name": p["name"], "qty": qty, "cents": price})
            total += price * qty
            if method.get("only_tab") and p["category"] != method["only_tab"]:
                raise Problem(f"{method['label']} is for {method['only_tab']} only. Please choose another way to get your order.")
        if not main_way and not self.own_qr(items):
            raise Problem("These items can't be paid together. Please order them one at a time.")
        per = method.get("per_items") or 0  # the fee repeats for every this many items
        fee = method["fee_cents"] * (-(-sum(wanted.values()) // per) if per else 1)
        total += fee
        if body.get("expected_total") != total:
            raise Problem("A price has changed. Please check the new total and try again.", 409)
        percent = self.config["deposit_percent"]
        deposit = (total * percent + 50) // 100 if 0 < percent < 100 else total
        now = int(time.time())
        with self.db:
            for item in items:
                self.db.execute("UPDATE products SET stock=stock-? WHERE id=?", (item["qty"], item["id"]))
            order_id = self.db.execute(
                "INSERT INTO orders(user_id,username,status,items,fee,total,deposit,delivery,details,created,expires)"
                " VALUES(?,?,'unpaid',?,?,?,?,?,?,?,?)",
                (user["id"], user.get("username", ""), json.dumps(items), fee, total, deposit,
                 method["label"], json.dumps(details), now, now + self.config["hold_minutes"] * 60)).lastrowid
            self.save_details(user["id"], details)
        self.later(self.send_invoice(order_id))
        self.post_update(order_id)
        return order_id

    def clean_details(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        return {f: str(raw.get(f) or "").strip()[:size] for f, size in DETAIL_FIELDS.items()}

    def save_details(self, user_id, details):
        self.db.execute("INSERT INTO profiles VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET details=excluded.details",
                        (user_id, json.dumps(details)))

    # ---------- What the shop page sees ----------

    def sees_bulk(self, user_id):
        """Bulk prices are for the owner and for people who entered the current code. A new code locks everyone out again."""
        code = self.setting("bulk_code")
        return user_id in self.admins or bool(code and self.db.execute(
            "SELECT 1 FROM bulk WHERE user_id=? AND code=?", (user_id, code)).fetchone())

    def unlock_bulk(self, user, text):
        tries = self.code_tries[user["id"]] = [t for t in self.code_tries.get(user["id"], []) if t > time.time() - 3600]
        if len(tries) >= 5:
            raise Problem("Too many wrong codes. Please try again in an hour.", 429)
        code = self.setting("bulk_code")
        if not code or clean_code(text) != clean_code(code):
            tries.append(time.time())
            raise Problem("That code isn't right. Please check it and try again.")
        name = "@" + user["username"] if user.get("username") else user.get("first_name") or str(user["id"])
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO bulk VALUES(?,?,?)", (user["id"], code, name[:80]))

    def own_qr(self, items):
        """The uploaded QR for these items: their own if they all share one, or else the shop's main QR."""
        found = {self.db.execute("SELECT payqr FROM products WHERE id=?", (i["id"],)).fetchone()["payqr"] for i in items}
        return found.pop() if len(found) == 1 and "" not in found else self.setting("payqr")

    def order_view(self, order, admin=False):
        view = {k: order[k] for k in ("id", "status", "fee", "total", "deposit", "delivery", "created", "expires")}
        view.update(ref=order_ref(order["id"]), items=json.loads(order["items"]),
                    details=json.loads(order["details"]), due=amount_due(order), paid=paid_so_far(order))
        if admin:
            view.update(username=order["username"], user_id=order["user_id"],
                        has_proof=bool(order["proof"]))
        elif order["status"] in ("unpaid", "deposit"):
            pay_ref = view["ref"] + ("B" if order["status"] == "deposit" else "")  # B marks the balance
            to, name, own = self.config["paynow_id"], self.config["paynow_name"], self.own_qr(view["items"])
            if own:  # the owner's own QR picture: the customer types the amount
                qr = f"/photos/{own}"
            elif to and name:
                qr = segno.make(paynow_payload(to, name, amount_due(order), pay_ref), error="m").svg_data_uri(scale=6, border=3, light="#fff")
            else:
                qr = ""
            view.update(pay_ref=pay_ref, qr=qr, own_qr=bool(own), paynow_id=to, paynow_name=name)
        return view

    def state(self, user):
        self.expire()
        admin = user["id"] in self.admins
        rows = self.db.execute("SELECT * FROM products WHERE hidden=0 OR (? AND hidden=1) ORDER BY id DESC", (admin,))
        bulk = self.sees_bulk(user["id"])  # without the code, bulk prices never leave the server
        products = [{**dict(r), "tiers": json.loads(r["tiers"]) if bulk else []} for r in rows]
        profile = self.db.execute("SELECT details FROM profiles WHERE user_id=?", (user["id"],)).fetchone()
        orders = self.db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 50", (user["id"],))
        lang = self.lang(user["id"], user.get("language_code"))
        view = {"lang": lang, "langs": LANGS, "words": WORDS.get(lang), "bulk": bulk, "shop": {k: self.config[k] for k in ("name", "tagline", "delivery", "hold_minutes", "deposit_percent", "terms")},
                "notice": self.setting("notice"), "logo": self.setting("logo"), "categories": self.categories(),
                "support": self.config["support"], "now": int(time.time()), "admin": admin, "products": products,
                "details": json.loads(profile[0]) if profile else {},
                "orders": [self.order_view(o) for o in orders]}
        if admin:
            view["settings"] = {**{k: self.config[k] for k in ("welcome", "categories", "paynow_id", "paynow_name")},
                                "payqr": self.setting("payqr"), "bulk_code": self.setting("bulk_code"),
                                "bulk_names": [r["name"] for r in self.db.execute(
                                    "SELECT name FROM bulk WHERE code=? ORDER BY name COLLATE NOCASE", (self.setting("bulk_code"),))]}
            view["tracker"] = self.tracker()
            view["admin_orders"] = [self.order_view(o, True) for o in self.db.execute(
                "SELECT * FROM orders WHERE status IN('review','review2','deposit','paid') "
                "ORDER BY status IN('review','review2') DESC, status='paid' DESC, id")]
        return view

    def tracker(self):
        """Every product with its own list of orders, oldest first. New products join by themselves."""
        found = {p["id"]: {"id": p["id"], "name": p["name"], "stock": p["stock"], "hidden": p["hidden"], "orders": []}
                 for p in self.db.execute("SELECT id,name,stock,hidden FROM products ORDER BY id DESC")}
        for o in self.db.execute("SELECT * FROM (SELECT * FROM orders WHERE status IN('unpaid','review','deposit','review2','paid','done') "
                                 "ORDER BY id DESC LIMIT 1000) ORDER BY id"):
            for item in json.loads(o["items"]):
                if item["id"] in found:
                    found[item["id"]]["orders"].append({
                        "id": o["id"], "ref": order_ref(o["id"]), "status": o["status"], "deposit": o["deposit"], "qty": item["qty"], "created": o["created"],
                        "who": "@" + o["username"] if o["username"] else json.loads(o["details"]).get("name", "")})
        return [p for p in found.values() if p["orders"] or not p["hidden"]]

    def categories(self):
        """The shop's tabs: those in shop.json first, then any others the owner has typed."""
        found = list(self.config.get("categories", []))
        for row in self.db.execute("SELECT DISTINCT category FROM products WHERE hidden<2 AND category<>'' ORDER BY category"):
            if row["category"].lower() not in {c.lower() for c in found}:
                found.append(row["category"])
        return found

    def setting(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else ""

    def save_setting(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def save_shop(self, body):
        """The settings page. Saved in the database, on top of shop.json."""
        def line(key, size):
            return " ".join(str(body.get(key) or "").split())[:size]

        def lines(key, count, size):
            found = body.get(key) if isinstance(body.get(key), list) else []
            return list(dict.fromkeys(str(x).strip()[:size] for x in found if str(x).strip()))[:count]

        new = {"tagline": line("tagline", 80), "welcome": str(body.get("welcome") or "").strip()[:800],
               "deposit_percent": whole(body.get("deposit_percent"), "The deposit", 0, 100),
               "hold_minutes": whole(body.get("hold_minutes"), "The time to pay", 5, 1440),
               "categories": lines("categories", 20, 30), "terms": lines("terms", 40, 600), "delivery": [],
               "paynow_id": line("paynow_id", 20).replace(" ", ""), "paynow_name": line("paynow_name", 25),
               "support": line("support", 40).lstrip("@")}
        for i, d in enumerate(body.get("delivery") if isinstance(body.get("delivery"), list) else []):
            label = " ".join(str(d.get("label") or "").split())[:60] if isinstance(d, dict) else ""
            if not label:
                raise Problem("Each delivery option needs a name.")
            only = " ".join(str(d.get("only_tab") or "").split())[:30]
            only = next((c for c in new["categories"] if c.lower() == only.lower()), only)
            if only and only not in new["categories"]:
                raise Problem(f"{label} is limited to the tab {only}, but that isn't in your list of tabs.")
            new["delivery"].append({"only_tab": only, "per_items": whole(d.get("per_items", 0), "Items per fee", 0, 10000), "id": f"d{i}-{label.lower()}", "label": label, "needs_address": bool(d.get("needs_address")),
                                    "fee_cents": whole(d.get("fee_cents"), "A delivery fee", 0, 10**6)})
        if not new["welcome"]:
            raise Problem("The welcome message can't be empty.")
        if not 1 <= len(new["delivery"]) <= 10:
            raise Problem("Add between 1 and 10 delivery options.")
        if new["paynow_id"] and not PAYNOW_ID.fullmatch(new["paynow_id"]):
            raise Problem("The PayNow number should be a mobile like +6591234567 or a UEN.")
        self.save_setting("shop", json.dumps(new))
        self.config.update(new)

    def check_product(self, body):
        name = str(body.get("name") or "").strip()[:120]
        if not name:
            raise Problem("Give the product a name.")
        cents = whole(body.get("cents"), "The price", 1, 10**8)
        raw = body.get("tiers") or []
        if not isinstance(raw, list) or len(raw) > 10 or not all(isinstance(t, dict) for t in raw):
            raise Problem("The bulk prices aren't valid.")
        tiers = sorted(({"qty": whole(t.get("qty"), "A bulk quantity", 2, 10**6),
                         "cents": whole(t.get("cents"), "A bulk price", 1, 10**8)} for t in raw),
                       key=lambda t: t["qty"])
        if any(t["cents"] >= cents for t in tiers):
            raise Problem("Bulk prices must be lower than the normal price.")
        change = whole(body.get("stock_change", 0), "The stock", -10**6, 10**6)
        category = " ".join(str(body.get("category") or "").split())[:30]
        category = next((c for c in self.categories() if c.lower() == category.lower()), category)
        values = (name, str(body.get("descr") or "").strip()[:1500], cents, int(bool(body.get("preorder"))),
                  str(body.get("eta") or "").strip()[:40], json.dumps(tiers), int(bool(body.get("hidden"))), category)
        return values, change

    def insert_product(self, body):
        values, change = self.check_product(body)
        return self.db.execute(
            "INSERT INTO products(name,descr,cents,preorder,eta,tiers,hidden,category,stock) VALUES(?,?,?,?,?,?,?,?,?)",
            values + (max(0, change),)).lastrowid

    def save_product(self, body):
        with self.db:
            if not body.get("id"):
                return self.insert_product(body)
            product_id = whole(body["id"], "The product", 1, 10**9)
            values, change = self.check_product(body)
            done = self.db.execute(
                "UPDATE products SET name=?,descr=?,cents=?,preorder=?,eta=?,tiers=?,hidden=?,category=?,"
                "stock=MAX(0,stock+?) WHERE id=? AND hidden<2", values + (change, product_id))
            if not done.rowcount:
                raise Problem("Product not found.", 404)
            return product_id

    def add_products(self, items):
        """Add a whole list, or nothing if any line is wrong."""
        if not isinstance(items, list) or not 1 <= len(items) <= 300:
            raise Problem("Paste between 1 and 300 products.")
        with self.db:
            for number, item in enumerate(items, 1):
                try:
                    self.insert_product(item if isinstance(item, dict) else {})
                except Problem as err:
                    raise Problem(f"Product {number}: {err.message} Nothing was added.")

    def remove_products(self, product_id=None):
        """Take one product, or every sold-out one, off the shop. hidden=2 keeps old orders intact."""
        self.expire()
        with self.db:
            if product_id:
                self.db.execute("UPDATE products SET hidden=2 WHERE id=?", (product_id,))
                return
            held = {i["id"] for o in self.db.execute("SELECT items FROM orders WHERE status IN('unpaid','review')")
                    for i in json.loads(o["items"])}  # these may still come back on sale
            for row in self.db.execute("SELECT id FROM products WHERE stock<1 AND hidden<2").fetchall():
                if row["id"] not in held:
                    self.db.execute("UPDATE products SET hidden=2 WHERE id=?", (row["id"],))


# ---------- Web server ----------

SHOP = web.AppKey("shop", Shop)
routes = web.RouteTableDef()


def signed_in(request, admin=False):
    shop = request.app[SHOP]
    user = check_init_data(request.headers.get("X-Init-Data", ""), shop.token)
    if admin and user["id"] not in shop.admins:
        raise Problem("Only the shop owner can do that.", 403)
    return shop, user


async def read_json(request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Problem("That request wasn't valid.")
    return body


async def read_picture(request):
    data = await request.read()
    return data, image_type(data)


@web.middleware
async def errors(request, handler):
    try:
        response = await handler(request)
    except Problem as err:
        response = web.json_response({"error": err.message}, status=err.status)
    except web.HTTPRequestEntityTooLarge:
        response = web.json_response({"error": "That picture is too big (8 MB at most)."}, status=413)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@routes.get("/")
async def page(request):
    return web.FileResponse(HERE / "shop.html", headers={"Cache-Control": "no-cache"})


@routes.get("/health")
async def health(request):
    return web.Response(text="ok")


@routes.get("/api/state")
async def get_state(request):
    shop, user = signed_in(request)
    return web.json_response(shop.state(user))


@routes.post("/api/lang")
async def post_lang(request):
    shop, user = signed_in(request)
    lang = (await read_json(request)).get("lang")
    if not isinstance(lang, str) or lang not in LANGS:
        raise Problem("That request wasn't valid.")
    shop.set_lang(user["id"], lang)
    return web.json_response(shop.state(user))


@routes.post("/api/details")
async def post_details(request):
    shop, user = signed_in(request)
    body = await read_json(request)
    with shop.db:
        shop.save_details(user["id"], shop.clean_details(body))
    return web.json_response(shop.state(user))


@routes.post("/api/order")
async def post_order(request):
    shop, user = signed_in(request)
    order_id = shop.place_order(user, await read_json(request))
    return web.json_response({**shop.state(user), "order_id": order_id})


def own_order(shop, user, request, allowed):
    shop.expire()
    order = shop.order(int(request.match_info["id"]))
    if order["user_id"] != user["id"]:
        raise Problem("Order not found.", 404)
    if order["status"] not in allowed:
        raise Problem(f"This order has changed: {STATUS_TEXT[order['status']]}. If you have paid, "
                      "message us with the order number.", 409)
    return order


@routes.post(r"/api/order/{id:\d+}/cancel")
async def post_cancel(request):
    shop, user = signed_in(request)
    order = own_order(shop, user, request, ("unpaid",))
    with shop.db:
        shop.release(order, "cancelled")
    shop.post_update(order["id"])
    return web.json_response(shop.state(user))


@routes.post(r"/api/order/{id:\d+}/proof")
async def post_proof(request):
    shop, user = signed_in(request)
    before = own_order(shop, user, request, ("unpaid", "deposit"))
    data, kind = await read_picture(request)
    order = own_order(shop, user, request, (before["status"],))  # the upload took time, so check again
    name = f"{order['id']}-{secrets.token_hex(8)}.{kind}"
    (shop.data / "proofs" / name).write_bytes(data)
    with shop.db:
        shop.db.execute("UPDATE orders SET status=?, proof=? WHERE id=?",
                        ("review2" if order["status"] == "deposit" else "review", name, order["id"]))
    shop.later(shop.send_proof_to_admins(order["id"]))
    shop.post_update(order["id"])
    return web.json_response(shop.state(user))


@routes.post("/api/admin/product")
async def post_product(request):
    shop, user = signed_in(request, admin=True)
    product_id = shop.save_product(await read_json(request))
    return web.json_response({**shop.state(user), "product_id": product_id})


@routes.post("/api/admin/products")
async def post_products(request):
    shop, user = signed_in(request, admin=True)
    shop.add_products((await read_json(request)).get("items"))
    return web.json_response(shop.state(user))


@routes.post("/api/code")
async def post_code(request):
    shop, user = signed_in(request)
    shop.unlock_bulk(user, (await read_json(request)).get("code"))
    return web.json_response(shop.state(user))


@routes.post("/api/admin/bulk-code")
async def post_bulk_code(request):
    shop, user = signed_in(request, admin=True)
    code = " ".join(str((await read_json(request)).get("code") or "").split())
    if code and not 4 <= len(code) <= 40:
        raise Problem("Use a code with 4 to 40 characters.")
    shop.save_setting("bulk_code", code)
    return web.json_response(shop.state(user))


@routes.post("/api/admin/notice")
async def post_notice(request):
    shop, user = signed_in(request, admin=True)
    shop.save_setting("notice", str((await read_json(request)).get("text") or "").strip()[:200])
    return web.json_response(shop.state(user))


@routes.post("/api/admin/shop")
async def post_shop(request):
    shop, user = signed_in(request, admin=True)
    shop.save_shop(await read_json(request))
    return web.json_response(shop.state(user))


@routes.post("/api/admin/picture/{key:logo|payqr}")
async def post_picture(request):
    shop, user = signed_in(request, admin=True)
    name = ""
    if request.query.get("remove") != "1":
        data, kind = await read_picture(request)
        name = f"{secrets.token_hex(12)}.{kind}"
        (shop.data / "photos" / name).write_bytes(data)
    shop.save_setting(request.match_info["key"], name)
    return web.json_response(shop.state(user))


@routes.post(r"/api/admin/product/{id:\d+}/payqr")
async def post_product_qr(request):
    """Give one product its own payment QR, take it away again, or make it the main QR for the rest of the shop."""
    shop, user = signed_in(request, admin=True)
    product_id, action = int(request.match_info["id"]), request.query.get("do")
    row = shop.db.execute("SELECT payqr FROM products WHERE id=?", (product_id,)).fetchone()
    if not row:
        raise Problem("Product not found.", 404)
    if action == "main":
        if not row["payqr"]:
            raise Problem("This product has no QR of its own.")
        shop.save_setting("payqr", row["payqr"])
        return web.json_response(shop.state(user))
    name = ""
    if action != "remove":
        data, kind = await read_picture(request)
        name = f"{secrets.token_hex(12)}.{kind}"
        (shop.data / "photos" / name).write_bytes(data)
    with shop.db:
        shop.db.execute("UPDATE products SET payqr=? WHERE id=?", (name, product_id))
    return web.json_response(shop.state(user))


@routes.post("/api/admin/remove-sold-out")
async def post_remove_sold_out(request):
    shop, user = signed_in(request, admin=True)
    shop.remove_products()
    return web.json_response(shop.state(user))


@routes.post(r"/api/admin/product/{id:\d+}/remove")
async def post_remove(request):
    shop, user = signed_in(request, admin=True)
    shop.remove_products(int(request.match_info["id"]))
    return web.json_response(shop.state(user))


@routes.post(r"/api/admin/product/{id:\d+}/photo")
async def post_photo(request):
    shop, user = signed_in(request, admin=True)
    data, kind = await read_picture(request)
    row = shop.db.execute("SELECT photo FROM products WHERE id=?", (int(request.match_info["id"]),)).fetchone()
    if not row:
        raise Problem("Product not found.", 404)
    name = f"{secrets.token_hex(12)}.{kind}"
    (shop.data / "photos" / name).write_bytes(data)
    with shop.db:
        shop.db.execute("UPDATE products SET photo=? WHERE id=?", (name, int(request.match_info["id"])))
    if row["photo"]:
        (shop.data / "photos" / row["photo"]).unlink(missing_ok=True)
    return web.json_response(shop.state(user))


@routes.post(r"/api/admin/order/{id:\d+}/{action}")
async def post_move(request):
    shop, user = signed_in(request, admin=True)
    body = await read_json(request)
    shop.move_order(int(request.match_info["id"]), request.match_info["action"], body.get("seen"))
    return web.json_response(shop.state(user))


@routes.get(r"/api/admin/order/{id:\d+}/proof")
async def get_proof(request):
    shop, _ = signed_in(request, admin=True)
    order = shop.order(int(request.match_info["id"]))
    if not order["proof"]:
        raise Problem("No screenshot on this order.", 404)
    return web.FileResponse(shop.data / "proofs" / order["proof"])


async def lifespan(app):
    shop = app[SHOP]
    shop.http = aiohttp.ClientSession()
    jobs = [asyncio.create_task(shop.poll()), asyncio.create_task(shop.expire_loop()),
            asyncio.create_task(shop.track_loop()), asyncio.create_task(shop.list_loop()),
            asyncio.create_task(shop.meetups.loop())]
    yield
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, *shop.background, return_exceptions=True)
    await shop.meetups.stop()
    await shop.http.close()
    shop.db.close()


def make_app(env=os.environ):
    app = web.Application(middlewares=[errors], client_max_size=MAX_UPLOAD)
    app[SHOP] = Shop(env)
    app.add_routes(routes)
    app.router.add_static("/photos/", app[SHOP].data / "photos")
    app.cleanup_ctx.append(lifespan)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if absent := [k for k in ("BOT_TOKEN", "PUBLIC_URL") if not os.environ.get(k)]:
        raise SystemExit(f"Missing settings: {', '.join(absent)}. See README.md.")
    web.run_app(make_app(), port=int(os.environ.get("PORT", "8080")), access_log=None)
