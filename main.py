import asyncio
import csv
import io
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "shop.db")
TZ = timezone(timedelta(hours=int(os.getenv("TZ_OFFSET", "3"))))
DEMO = os.getenv("DEMO_MODE", "0") == "1"
ADMIN_IDS = {
    int(x)
    for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "") + "," + os.getenv("ADMIN_CHAT_ID", ""))
    if x.strip().lstrip("-").isdigit()
}
ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
STAT = {"new": "🆕 Новый", "accepted": "👨‍🍳 Готовится", "ready": "✅ Готов", "done": "🏁 Выполнен", "cancelled": "❌ Отменён"}
PAY = {"cash": "Наличными при получении", "card": "Картой при получении", "sbp": "Переводом по СБП"}

DEFAULTS = {
    "shop_name": "Кофейня «Зерно»",
    "welcome": "Свежий кофе, десерты и выпечка. Закажите онлайн: заберём к вашему приходу или привезём.",
    "address": "ул. Примерная, 1",
    "phone": "+7 900 000-00-00",
    "open": "08:00",
    "close": "21:00",
    "delivery_fee": "150",
    "free_from": "1000",
    "min_order": "400",
    "cashback": "5",
    "bonus_max": "50",
    "pay_info": "Перевод по СБП на +7 900 000-00-00 (Т-Банк), получатель: Иван И.",
    "about": "Обжариваем зерно сами, десерты печём каждое утро. Есть мороженое и безлактозное молоко.",
    "accepting": "1",
    "pause_text": "Сейчас мы не принимаем онлайн-заказы. Загляните позже!",
}


def is_admin(uid: int) -> bool:
    if DEMO or uid in ADMIN_IDS:
        return True
    try:
        return run("SELECT 1 FROM admins WHERE user_id=?", (uid,), "one") is not None
    except sqlite3.Error:
        return False


def all_admin_ids() -> set:
    try:
        return set(ADMIN_IDS) | {r[0] for r in run("SELECT user_id FROM admins", (), "all")}
    except sqlite3.Error:
        return set(ADMIN_IDS)


class IsAdmin(BaseFilter):
    async def __call__(self, obj) -> bool:
        return bool(obj.from_user) and is_admin(obj.from_user.id)


class Item(StatesGroup):
    pass


class Order(StatesGroup):
    address = State()
    phone = State()
    comment = State()
    promo = State()


class Adm(StatesGroup):
    cat_add = State()
    cat_ren = State()
    item_add = State()
    edit = State()
    opt_add = State()
    addon_add = State()
    setting = State()
    promo = State()
    broadcast = State()
    admin = State()


# ================= база данных =================
def conn_():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def run(sql, args=(), fetch=None):
    c = conn_()
    try:
        cur = c.execute(sql, args)
        c.commit()
        if fetch == "all":
            return cur.fetchall()
        if fetch == "one":
            return cur.fetchone()
        return cur.lastrowid
    finally:
        c.close()


def pick_db_path():
    global DB_PATH
    DB_PATH = DB_PATH.strip().strip("\"'")
    try:
        folder = os.path.dirname(DB_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        conn_().close()
    except (OSError, sqlite3.Error) as e:
        logging.warning("DB_PATH=%r недоступен (%s). Использую shop.db без сохранения между деплоями.", DB_PATH, e)
        DB_PATH = "shop.db"


SEED = {
    "Кофе": ("coffee", [
        ("Эспрессо", 150, "Классический, плотный и насыщенный.", [("30 мл", 150), ("60 мл (доппио)", 220)]),
        ("Американо", 170, "Эспрессо с горячей водой.", [("250 мл", 170), ("350 мл", 210)]),
        ("Капучино", 250, "Эспрессо, тёплое молоко и нежная пенка.", [("250 мл", 250), ("350 мл", 300), ("450 мл", 350)]),
        ("Латте", 270, "Много молока, мягкий вкус.", [("250 мл", 270), ("350 мл", 320), ("450 мл", 370)]),
        ("Флэт уайт", 290, "Двойной эспрессо и бархатное молоко.", []),
        ("Раф", 330, "Сливки, ваниль и эспрессо.", [("250 мл", 330), ("350 мл", 390)]),
    ]),
    "Чай и не кофе": ("tea", [
        ("Чай чёрный", 190, "Цейлонский, листовой.", [("400 мл", 190)]),
        ("Чай зелёный с жасмином", 200, "Лёгкий и ароматный.", [("400 мл", 200)]),
        ("Облепиховый чай", 280, "Облепиха, мёд, имбирь.", [("400 мл", 280)]),
        ("Матча-латте", 330, "Японская матча на молоке.", [("250 мл", 330), ("350 мл", 390)]),
        ("Какао", 240, "Густое, на молоке.", []),
    ]),
    "Десерты": ("dessert", [
        ("Чизкейк Нью-Йорк", 290, "Классический, на песочной основе.", []),
        ("Тирамису", 310, "Маскарпоне, савоярди и кофе.", []),
        ("Брауни", 230, "Шоколадный, с грецким орехом.", []),
        ("Медовик", 260, "Тонкие коржи и нежный крем.", []),
        ("Макарон", 90, "Ассорти вкусов: фисташка, малина, шоколад.", []),
    ]),
    "Выпечка": ("pastry", [
        ("Круассан классический", 160, "Хрустящий, на сливочном масле.", []),
        ("Круассан миндальный", 200, "С миндальным кремом.", []),
        ("Синнабон", 220, "Булочка с корицей и сливочным кремом.", []),
        ("Сэндвич с лососем", 350, "Слабосолёный лосось, сливочный сыр, зелень.", []),
    ]),
}
SEED_ADDONS = {
    "Кофе": [("Овсяное молоко", 60), ("Сироп (ваниль, карамель, лесной орех)", 40), ("Дополнительный шот", 70), ("Взбитые сливки", 50)],
    "Чай и не кофе": [("Овсяное молоко", 60), ("Мёд", 40)],
    "Десерты": [("Шарик мороженого", 80), ("Подогреть", 0)],
}


def seed_menu(c):
    for si, (cname, (icon, items)) in enumerate(SEED.items()):
        cur = c.execute("INSERT INTO categories(name,icon,sort) VALUES(?,?,?)", (cname, icon, si))
        cid = cur.lastrowid
        for name, price, descr, opts in items:
            ic = c.execute("INSERT INTO items(cat_id,name,price,descr) VALUES(?,?,?,?)", (cid, name, price, descr)).lastrowid
            for on, op in opts:
                c.execute("INSERT INTO options(item_id,name,price) VALUES(?,?,?)", (ic, on, op))
        for an, ap in SEED_ADDONS.get(cname, []):
            c.execute("INSERT INTO addons(cat_id,name,price) VALUES(?,?,?)", (cid, an, ap))


def init_db():
    pick_db_path()
    c = conn_()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, icon TEXT DEFAULT 'default',
            active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY AUTOINCREMENT, cat_id INTEGER, name TEXT, price INTEGER,
            descr TEXT DEFAULT '', photo TEXT, avail INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS options(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, name TEXT, price INTEGER);
        CREATE TABLE IF NOT EXISTS addons(id INTEGER PRIMARY KEY AUTOINCREMENT, cat_id INTEGER, name TEXT, price INTEGER);
        CREATE TABLE IF NOT EXISTS cart(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, item_id INTEGER, opt_id INTEGER DEFAULT 0,
            addons TEXT DEFAULT '', qty INTEGER DEFAULT 1, added TEXT);
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, name TEXT, phone TEXT, address TEXT, username TEXT,
            bonus INTEGER DEFAULT 0, reminded INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, phone TEXT, type TEXT,
            address TEXT, when_t TEXT, pay TEXT, comment TEXT, items TEXT, subtotal INTEGER, discount INTEGER DEFAULT 0,
            bonus_used INTEGER DEFAULT 0, fee INTEGER DEFAULT 0, total INTEGER, status TEXT DEFAULT 'new', created TEXT,
            promo TEXT, rating INTEGER, bonus_earned INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, percent INTEGER, active INTEGER DEFAULT 1, uses INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS filecache(path TEXT PRIMARY KEY, file_id TEXT);
        """
    )
    c.commit()
    if not c.execute("SELECT 1 FROM categories").fetchone():
        seed_menu(c)
        c.commit()
    c.close()


def get(k):
    r = run("SELECT v FROM settings WHERE k=?", (k,), "one")
    return r["v"] if r else DEFAULTS[k]


def put(k, v):
    run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def geti(k) -> int:
    try:
        return int(get(k))
    except ValueError:
        return int(DEFAULTS[k])


# ================= время =================
def now():
    return datetime.now(TZ)


def to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def is_open_now() -> bool:
    n = now()
    cur = n.hour * 60 + n.minute
    return to_min(get("open")) <= cur < to_min(get("close"))


def time_options() -> list:
    """Варианты времени получения: «как можно скорее» (если открыты) и слоты по 30 минут."""
    n = now()
    o, cl = to_min(get("open")), to_min(get("close"))
    cur = n.hour * 60 + n.minute
    opts = ["Как можно скорее"] if is_open_now() else []
    t = max(cur + 30, o)
    t = (t + 29) // 30 * 30
    day = "Сегодня"
    if t > cl - 15:
        t, day = o, "Завтра"
    while len(opts) < 9 and t <= cl - 15:
        opts.append(f"{day} {hm(t)}")
        t += 30
    return opts


# ================= интерфейс =================
def money(v) -> str:
    return f"{int(v)} ₽"


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows]
    )


async def safe_delete(m):
    try:
        await m.delete()
    except Exception:
        pass


def photo_src(photo, icon):
    if photo:
        return ("id", photo)
    p = os.path.join(ASSETS, f"{icon or 'default'}.png")
    return ("file", p) if os.path.exists(p) else None


async def send_photo(bot: Bot, chat_id, src, caption, markup):
    """Отправляет картинку; файл из папки assets загружается один раз, дальше берётся из кеша Telegram."""
    if src is None:
        return await bot.send_message(chat_id, caption, reply_markup=markup)
    kind, val = src
    try:
        if kind == "id":
            return await bot.send_photo(chat_id, val, caption=caption, reply_markup=markup)
        cached = run("SELECT file_id FROM filecache WHERE path=?", (val,), "one")
        if cached:
            return await bot.send_photo(chat_id, cached["file_id"], caption=caption, reply_markup=markup)
        msg = await bot.send_photo(chat_id, FSInputFile(val), caption=caption, reply_markup=markup)
        if msg.photo:
            run("INSERT OR REPLACE INTO filecache(path,file_id) VALUES(?,?)", (val, msg.photo[-1].file_id))
        return msg
    except TelegramBadRequest:
        return await bot.send_message(chat_id, caption, reply_markup=markup)


async def screen(c: CallbackQuery, bot: Bot, text, markup=None, src=None):
    """Показывает экран: с картинкой (новое сообщение) или текстом (правка сообщения)."""
    chat = c.message.chat.id
    if src:
        await safe_delete(c.message)
        await send_photo(bot, chat, src, text, markup)
    elif c.message.photo:
        await safe_delete(c.message)
        await bot.send_message(chat, text, reply_markup=markup)
    else:
        try:
            await c.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass
    await c.answer()


async def notify_admins(bot: Bot, text, markup=None):
    for uid in all_admin_ids():
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except Exception:
            logging.warning("Не удалось уведомить админа %s", uid)


client = Router()
admin = Router()
admin.message.filter(IsAdmin())
admin.callback_query.filter(IsAdmin())


# ================= корзина и расчёты =================
def item_row(iid):
    return run("SELECT i.*, c.name AS cat, c.icon FROM items i LEFT JOIN categories c ON c.id=i.cat_id WHERE i.id=?", (iid,), "one")


def unit_price(item, opt_id, addon_ids) -> int:
    price = item["price"]
    if opt_id:
        o = run("SELECT price FROM options WHERE id=? AND item_id=?", (opt_id, item["id"]), "one")
        if o:
            price = o["price"]
    for aid in addon_ids:
        a = run("SELECT price FROM addons WHERE id=?", (aid,), "one")
        if a:
            price += a["price"]
    return price


def line_label(item, opt_id, addon_ids) -> str:
    s = item["name"]
    if opt_id:
        o = run("SELECT name FROM options WHERE id=?", (opt_id,), "one")
        if o:
            s += f" {o['name']}"
    names = [a["name"].split(" (")[0] for a in (run("SELECT name FROM addons WHERE id=?", (i,), "one") for i in addon_ids) if a]
    if names:
        s += " + " + ", ".join(names)
    return s


def cart_lines(uid) -> list:
    out = []
    for r in run("SELECT * FROM cart WHERE user_id=? ORDER BY id", (uid,), "all"):
        it = item_row(r["item_id"])
        if not it or not it["avail"]:
            run("DELETE FROM cart WHERE id=?", (r["id"],))
            continue
        addon_ids = [int(x) for x in r["addons"].split(",") if x]
        u = unit_price(it, r["opt_id"], addon_ids)
        out.append({"id": r["id"], "name": line_label(it, r["opt_id"], addon_ids), "unit": u, "qty": r["qty"], "total": u * r["qty"],
                    "item": r["item_id"], "opt": r["opt_id"], "addons": addon_ids})
    return out


def cart_sum(uid):
    ls = cart_lines(uid)
    return sum(l["qty"] for l in ls), sum(l["total"] for l in ls)


def touch_cart(uid):
    run("UPDATE users SET reminded=0 WHERE user_id=?", (uid,))


def add_to_cart(uid, item_id, opt_id, addon_ids, qty):
    ad = ",".join(str(i) for i in sorted(addon_ids))
    ex = run("SELECT id FROM cart WHERE user_id=? AND item_id=? AND opt_id=? AND addons=?", (uid, item_id, opt_id, ad), "one")
    if ex:
        run("UPDATE cart SET qty=MIN(qty+?,50) WHERE id=?", (qty, ex["id"]))
    else:
        run("INSERT INTO cart(user_id,item_id,opt_id,addons,qty,added) VALUES(?,?,?,?,?,?)",
            (uid, item_id, opt_id, ad, qty, now().isoformat()))
    touch_cart(uid)


def get_promo(code):
    if not code:
        return None
    return run("SELECT * FROM promos WHERE code=? AND active=1", (code.strip().upper(),), "one")


def calc_totals(uid, co) -> dict:
    ls = cart_lines(uid)
    sub = sum(l["total"] for l in ls)
    pr = get_promo(co.get("promo"))
    disc = sub * pr["percent"] // 100 if pr else 0
    u = run("SELECT bonus FROM users WHERE user_id=?", (uid,), "one")
    balance = u["bonus"] if u else 0
    bonus = 0
    if co.get("use_bonus"):
        bonus = min(balance, (sub - disc) * geti("bonus_max") // 100)
    fee = 0
    if co.get("type") == "delivery" and sub < geti("free_from"):
        fee = geti("delivery_fee")
    return {"lines": ls, "sub": sub, "disc": disc, "bonus": bonus, "balance": balance, "fee": fee,
            "total": sub - disc - bonus + fee, "promo": pr["code"] if pr else None, "pct": pr["percent"] if pr else 0}


def lines_text(ls) -> str:
    return "\n".join(f"• {l['name']} × {l['qty']} = {money(l['total'])}" for l in ls)


def order_items_text(items_json) -> str:
    return "\n".join(f"• {i['name']} × {i['qty']} = {money(i['unit'] * i['qty'])}" for i in json.loads(items_json))


def order_text(o, for_admin=True) -> str:
    s = f"{'Заказ' if not for_admin else '🧾 Заказ'} №{o['id']} · {STAT.get(o['status'], o['status'])}\n"
    if for_admin:
        s += f"Клиент: {o['name']}, {o['phone']}\n"
    s += f"{'🛵 Доставка: ' + (o['address'] or '') if o['type'] == 'delivery' else '🏪 Самовывоз'}\n🕒 {o['when_t']}\n💳 {PAY.get(o['pay'], o['pay'])}\n\n"
    s += order_items_text(o["items"]) + "\n\n"
    if o["discount"]:
        s += f"Скидка{' (' + o['promo'] + ')' if o['promo'] else ''}: −{money(o['discount'])}\n"
    if o["bonus_used"]:
        s += f"Списано бонусов: −{money(o['bonus_used'])}\n"
    if o["fee"]:
        s += f"Доставка: {money(o['fee'])}\n"
    s += f"Итого: {money(o['total'])}"
    if o["comment"]:
        s += f"\n💬 {o['comment']}"
    return s


# ================= клиент: меню =================
def remember_user(m):
    u = m.from_user
    run("INSERT INTO users(user_id,name,username) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
        (u.id, u.full_name, u.username))


def main_menu(uid):
    n, total = cart_sum(uid)
    cart = f"🛒 Корзина ({n} · {money(total)})" if n else "🛒 Корзина"
    rows = [
        [("☕ Меню", "cats")],
        [(cart, "cart")],
        [("📦 Мои заказы", "orders"), ("👤 Кабинет", "me")],
        [("ℹ️ О нас", "about")],
    ]
    if is_admin(uid):
        rows.append([("🛠 Админ-панель", "adm")])
    return kb(rows)


def welcome_text() -> str:
    state = "🟢 Сейчас открыто" if is_open_now() and get("accepting") == "1" else "🔴 Сейчас не принимаем заказы"
    return f"{get('shop_name')}\n\n{get('welcome')}\n\n🕒 {get('open')}–{get('close')}\n{state}"


@client.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    remember_user(m)
    await m.answer(welcome_text(), reply_markup=main_menu(m.from_user.id))


@client.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await screen(c, bot, welcome_text(), main_menu(c.from_user.id))


@client.callback_query(F.data == "about")
async def about(c: CallbackQuery, bot: Bot):
    text = (
        f"ℹ️ {get('shop_name')}\n\n📍 {get('address')}\n📞 {get('phone')}\n🕒 {get('open')}–{get('close')}\n\n{get('about')}\n\n"
        f"🛵 Доставка: {money(get('delivery_fee'))}, бесплатно от {money(get('free_from'))}\n"
        f"🎁 Кэшбэк {get('cashback')}% бонусами с каждого заказа"
    )
    await screen(c, bot, text, kb([[("☕ Меню", "cats")], [("« Назад", "menu")]]))


@client.callback_query(F.data == "cats")
async def cats(c: CallbackQuery, bot: Bot):
    rows = run("SELECT * FROM categories WHERE active=1 ORDER BY sort,id", (), "all")
    btns = [[(r["name"], f"c:{r['id']}")] for r in rows]
    n, total = cart_sum(c.from_user.id)
    if n:
        btns.append([(f"🛒 Корзина ({n} · {money(total)})", "cart")])
    await screen(c, bot, "☕ Выберите раздел:", kb(btns + [[("« Назад", "menu")]]))


@client.callback_query(F.data.startswith("c:"))
async def category(c: CallbackQuery, bot: Bot):
    cid = int(c.data[2:])
    cat = run("SELECT * FROM categories WHERE id=?", (cid,), "one")
    if not cat:
        return await c.answer("Раздел не найден", show_alert=True)
    items = run("SELECT * FROM items WHERE cat_id=? ORDER BY id", (cid,), "all")
    btns = []
    for it in items:
        opts = run("SELECT MIN(price) FROM options WHERE item_id=?", (it["id"],), "one")[0]
        pr = f"от {opts}" if opts and len(run("SELECT 1 FROM options WHERE item_id=?", (it["id"],), "all")) > 1 else (opts or it["price"])
        mark = "" if it["avail"] else "🚫 "
        btns.append([(f"{mark}{it['name']} — {pr} ₽", f"i:{it['id']}")])
    n, total = cart_sum(c.from_user.id)
    if n:
        btns.append([(f"🛒 Корзина ({n} · {money(total)})", "cart")])
    await screen(c, bot, f"{cat['name']}", kb(btns + [[("« Разделы", "cats")]]), src=photo_src(None, cat["icon"]))


def card_view(sel):
    it = item_row(sel["item"])
    opts = run("SELECT * FROM options WHERE item_id=? ORDER BY id", (it["id"],), "all")
    addons = run("SELECT * FROM addons WHERE cat_id=? ORDER BY id", (it["cat_id"],), "all")
    unit = unit_price(it, sel["opt"], sel["addons"])
    text = f"{it['name']}\n{it['descr']}\n\n"
    if not it["avail"]:
        return text + "🚫 Временно нет в наличии", kb([[("« Назад", f"c:{it['cat_id']}")]]), it
    text += f"Цена: {money(unit)} × {sel['qty']} = {money(unit * sel['qty'])}"
    rows = []
    if len(opts) > 1:
        for o in opts:
            rows.append([(("✅ " if o["id"] == sel["opt"] else "▫️ ") + f"{o['name']} — {o['price']} ₽", f"so:{o['id']}")])
    for a in addons:
        on = a["id"] in sel["addons"]
        rows.append([(("☑️ " if on else "⬜ ") + f"{a['name']} +{a['price']} ₽" if a["price"] else ("☑️ " if on else "⬜ ") + a["name"], f"sa:{a['id']}")])
    rows.append([("➖", "qq:-"), (f"{sel['qty']} шт", "noop"), ("➕", "qq:+")])
    rows.append([(f"🛒 В корзину — {money(unit * sel['qty'])}", "ad")])
    rows.append([("« Назад", f"c:{it['cat_id']}"), ("🛒 Корзина", "cart")])
    return text, kb(rows), it


@client.callback_query(F.data.startswith("i:"))
async def open_item(c: CallbackQuery, state: FSMContext, bot: Bot):
    iid = int(c.data[2:])
    it = item_row(iid)
    if not it:
        return await c.answer("Товар не найден", show_alert=True)
    opts = run("SELECT id FROM options WHERE item_id=? ORDER BY id", (iid,), "all")
    sel = {"item": iid, "opt": opts[0]["id"] if opts else 0, "addons": [], "qty": 1}
    await state.update_data(sel=sel)
    text, markup, _ = card_view(sel)
    await screen(c, bot, text, markup, src=photo_src(it["photo"], it["icon"]))


async def refresh_card(c: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("sel")
    if not sel:
        return await c.answer("Откройте товар заново", show_alert=True)
    text, markup, _ = card_view(sel)
    try:
        if c.message.photo:
            await c.message.edit_caption(caption=text, reply_markup=markup)
        else:
            await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await c.answer()


@client.callback_query(F.data.startswith("so:"))
async def sel_opt(c: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("sel")
    if sel:
        sel["opt"] = int(c.data[3:])
        await state.update_data(sel=sel)
    await refresh_card(c, state)


@client.callback_query(F.data.startswith("sa:"))
async def sel_addon(c: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("sel")
    if sel:
        a = int(c.data[3:])
        sel["addons"] = [x for x in sel["addons"] if x != a] if a in sel["addons"] else sel["addons"] + [a]
        await state.update_data(sel=sel)
    await refresh_card(c, state)


@client.callback_query(F.data.startswith("qq:"))
async def sel_qty(c: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("sel")
    if sel:
        sel["qty"] = max(1, min(20, sel["qty"] + (1 if c.data.endswith("+") else -1)))
        await state.update_data(sel=sel)
    await refresh_card(c, state)


@client.callback_query(F.data == "noop")
async def noop(c: CallbackQuery):
    await c.answer()


@client.callback_query(F.data == "ad")
async def add_cart(c: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("sel")
    it = item_row(sel["item"]) if sel else None
    if not it or not it["avail"]:
        return await c.answer("Товар недоступен", show_alert=True)
    add_to_cart(c.from_user.id, sel["item"], sel["opt"], sel["addons"], sel["qty"])
    n, total = cart_sum(c.from_user.id)
    text = f"✅ Добавлено: {line_label(it, sel['opt'], sel['addons'])} × {sel['qty']}\n\nВ корзине: {n} шт на {money(total)}"
    markup = kb([[("🛒 Оформить заказ", "cart")], [(f"☕ Ещё из раздела «{it['cat']}»", f"c:{it['cat_id']}")], [("« Все разделы", "cats")]])
    try:
        if c.message.photo:
            await c.message.edit_caption(caption=text, reply_markup=markup)
        else:
            await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await c.answer("Добавлено ✅")


# ================= корзина =================
def cart_view(uid):
    ls = cart_lines(uid)
    if not ls:
        return "🛒 Корзина пуста.\nВыберите что-нибудь вкусное в меню.", kb([[("☕ Меню", "cats")], [("« Назад", "menu")]])
    sub = sum(l["total"] for l in ls)
    text = "🛒 Ваша корзина\n\n" + lines_text(ls) + f"\n\nСумма: {money(sub)}"
    need = geti("min_order") - sub
    if need > 0:
        text += f"\nДля доставки не хватает {money(need)} (минимум {money(geti('min_order'))})"
    rows = []
    for l in ls:
        rows.append([("➖", f"k-:{l['id']}"), (f"{l['name'][:18]} ×{l['qty']}", "noop"), ("➕", f"k+:{l['id']}"), ("✖", f"kx:{l['id']}")])
    rows.append([("✅ Оформить заказ", "co")])
    rows.append([("☕ Добавить ещё", "cats"), ("🗑 Очистить", "kc")])
    rows.append([("« Меню", "menu")])
    return text, kb(rows)


@client.callback_query(F.data == "cart")
async def cart(c: CallbackQuery, bot: Bot):
    text, markup = cart_view(c.from_user.id)
    await screen(c, bot, text, markup)


@client.callback_query(F.data.regexp(r"^k[+\-x]:\d+$"))
async def cart_edit(c: CallbackQuery, bot: Bot):
    op, lid = c.data[1], int(c.data[3:])
    r = run("SELECT * FROM cart WHERE id=? AND user_id=?", (lid, c.from_user.id), "one")
    if r:
        if op == "x" or (op == "-" and r["qty"] <= 1):
            run("DELETE FROM cart WHERE id=?", (lid,))
        else:
            run("UPDATE cart SET qty=? WHERE id=?", (min(50, r["qty"] + (1 if op == "+" else -1)), lid))
        touch_cart(c.from_user.id)
    text, markup = cart_view(c.from_user.id)
    await screen(c, bot, text, markup)


@client.callback_query(F.data == "kc")
async def cart_clear(c: CallbackQuery, bot: Bot):
    run("DELETE FROM cart WHERE user_id=?", (c.from_user.id,))
    text, markup = cart_view(c.from_user.id)
    await screen(c, bot, text, markup)


# ================= оформление заказа =================
async def checkout_summary(target, bot: Bot, state: FSMContext, uid, edit=True):
    d = await state.get_data()
    co = d.get("co", {})
    t = calc_totals(uid, co)
    if not t["lines"]:
        text, markup = "Корзина пуста.", kb([[("☕ Меню", "cats")]])
    else:
        text = "📋 Проверьте заказ\n\n" + lines_text(t["lines"]) + "\n\n"
        text += f"{'🛵 Доставка: ' + co.get('address', '') if co.get('type') == 'delivery' else '🏪 Самовывоз: ' + get('address')}\n"
        text += f"🕒 {co.get('when', '')}\n💳 {PAY.get(co.get('pay'), '')}\n"
        if co.get("comment"):
            text += f"💬 {co['comment']}\n"
        text += f"\nСумма: {money(t['sub'])}\n"
        if t["disc"]:
            text += f"Промокод {t['promo']}: −{money(t['disc'])}\n"
        if t["bonus"]:
            text += f"Бонусами: −{money(t['bonus'])}\n"
        if co.get("type") == "delivery":
            text += f"Доставка: {money(t['fee']) if t['fee'] else 'бесплатно'}\n"
        text += f"К оплате: {money(t['total'])}"
        earn = (t["total"] - t["fee"]) * geti("cashback") // 100
        if earn > 0:
            text += f"\n🎁 Начислим бонусов после заказа: {earn}"
        bonus_btn = (f"🎁 Списать бонусы (доступно {t['balance']})" if not co.get("use_bonus") else "✅ Бонусы списываются (отменить)")
        rows = [[("✅ Подтвердить заказ", "ook")], [("🏷 Промокод", "opr")]]
        if t["balance"] > 0:
            rows.append([(bonus_btn, "obn")])
        rows.append([("✏️ Комментарий", "ocm"), ("« Корзина", "cart")])
        markup = kb(rows)
    if isinstance(target, CallbackQuery):
        await screen(target, bot, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


@client.callback_query(F.data == "co")
async def checkout(c: CallbackQuery, state: FSMContext, bot: Bot):
    n, sub = cart_sum(c.from_user.id)
    if not n:
        return await c.answer("Корзина пуста", show_alert=True)
    if get("accepting") != "1":
        return await c.answer(get("pause_text"), show_alert=True)
    remember = (await state.get_data()).get("co", {})
    await state.update_data(co={"promo": remember.get("promo")})
    rows = [[("🏪 Самовывоз", "ot:pickup")], [("🛵 Доставка", "ot:delivery")], [("« Корзина", "cart")]]
    await screen(c, bot, "Как получите заказ?", kb(rows))


@client.callback_query(F.data.startswith("ot:"))
async def pick_type(c: CallbackQuery, state: FSMContext, bot: Bot):
    typ = c.data[3:]
    n, sub = cart_sum(c.from_user.id)
    if typ == "delivery" and sub < geti("min_order"):
        return await c.answer(f"Минимальная сумма доставки — {money(geti('min_order'))}. В корзине {money(sub)}.", show_alert=True)
    d = await state.get_data()
    co = d.get("co", {})
    co["type"] = typ
    await state.update_data(co=co)
    if typ == "pickup":
        return await ask_time(c, state, bot)
    u = run("SELECT address FROM users WHERE user_id=?", (c.from_user.id,), "one")
    rows = []
    if u and u["address"]:
        rows.append([(f"📍 {u['address'][:40]}", "oa")])
    rows.append([("« Назад", "co")])
    await state.set_state(Order.address)
    await screen(c, bot, "Напишите адрес доставки (улица, дом, квартира, подъезд):", kb(rows))


@client.callback_query(F.data == "oa")
async def saved_address(c: CallbackQuery, state: FSMContext, bot: Bot):
    u = run("SELECT address FROM users WHERE user_id=?", (c.from_user.id,), "one")
    co = (await state.get_data()).get("co", {})
    co["address"] = u["address"]
    await state.update_data(co=co)
    await state.set_state(None)
    await ask_time(c, state, bot)


@client.message(Order.address)
async def got_address(m: Message, state: FSMContext, bot: Bot):
    addr = (m.text or "").strip()
    if len(addr) < 6:
        return await m.answer("Напишите адрес полностью: улица, дом, квартира.")
    co = (await state.get_data()).get("co", {})
    co["address"] = addr[:200]
    await state.update_data(co=co)
    await state.set_state(None)
    run("UPDATE users SET address=? WHERE user_id=?", (addr[:200], m.from_user.id))
    opts = time_options()
    await state.update_data(opts=opts)
    await m.answer("Когда доставить/приготовить?", reply_markup=kb(time_rows(opts)))


def time_rows(opts):
    btns = [(o, f"ow:{i}") for i, o in enumerate(opts)]
    return [btns[i : i + 2] for i in range(0, len(btns), 2)] + [[("« Корзина", "cart")]]


async def ask_time(c: CallbackQuery, state: FSMContext, bot: Bot):
    opts = time_options()
    await state.update_data(opts=opts)
    await screen(c, bot, "Когда доставить/приготовить?", kb(time_rows(opts)))


@client.callback_query(F.data.startswith("ow:"))
async def pick_time(c: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    opts = d.get("opts") or []
    i = int(c.data[3:])
    if i >= len(opts):
        return await c.answer("Список устарел, выберите ещё раз", show_alert=True)
    co = d.get("co", {})
    co["when"] = opts[i]
    await state.update_data(co=co)
    u = run("SELECT * FROM users WHERE user_id=?", (c.from_user.id,), "one")
    if not u or not u["phone"]:
        await state.set_state(Order.phone)
        await c.message.answer(
            "Оставьте номер телефона: кнопкой или текстом.",
            reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
                                             resize_keyboard=True, one_time_keyboard=True),
        )
        return await c.answer()
    await ask_pay(c, bot)


@client.message(Order.phone)
async def got_phone(m: Message, state: FSMContext):
    if m.contact:
        name, phone = m.contact.first_name or m.from_user.full_name, m.contact.phone_number
    else:
        text = (m.text or "").strip()
        found = re.search(r"\+?\d[\d\s\-()]{5,}", text)
        if not found:
            return await m.answer("Не вижу номера. Пример: +7 900 123-45-67")
        phone, name = found.group().strip(), (text.replace(found.group(), "").strip(" ,.-") or m.from_user.full_name)[:60]
    run("INSERT INTO users(user_id,name,phone,username) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, "
        "phone=excluded.phone, username=excluded.username", (m.from_user.id, name, phone, m.from_user.username))
    await state.set_state(None)
    await m.answer("Спасибо!", reply_markup=ReplyKeyboardRemove())
    await m.answer("Как оплатите?", reply_markup=pay_kb())


def pay_kb():
    return kb([[("💵 Наличными", "opay:cash"), ("💳 Картой", "opay:card")], [("📲 Переводом по СБП", "opay:sbp")], [("« Корзина", "cart")]])


async def ask_pay(c: CallbackQuery, bot: Bot):
    await screen(c, bot, "Как оплатите?", pay_kb())


@client.callback_query(F.data.startswith("opay:"))
async def pick_pay(c: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    co = d.get("co", {})
    co["pay"] = c.data[5:]
    await state.update_data(co=co)
    await checkout_summary(c, bot, state, c.from_user.id)


@client.callback_query(F.data == "obn")
async def toggle_bonus(c: CallbackQuery, state: FSMContext, bot: Bot):
    co = (await state.get_data()).get("co", {})
    co["use_bonus"] = not co.get("use_bonus")
    await state.update_data(co=co)
    await checkout_summary(c, bot, state, c.from_user.id)


@client.callback_query(F.data == "opr")
async def ask_promo(c: CallbackQuery, state: FSMContext):
    await state.set_state(Order.promo)
    await c.message.answer("Введите промокод:")
    await c.answer()


@client.message(Order.promo)
async def got_promo(m: Message, state: FSMContext, bot: Bot):
    await state.set_state(None)
    co = (await state.get_data()).get("co", {})
    pr = get_promo(m.text or "")
    if pr:
        co["promo"] = pr["code"]
        await state.update_data(co=co)
        await m.answer(f"Промокод применён: −{pr['percent']}%")
    else:
        await m.answer("Такого промокода нет или он отключён.")
    await checkout_summary(m, bot, state, m.from_user.id)


@client.callback_query(F.data == "ocm")
async def ask_comment(c: CallbackQuery, state: FSMContext):
    await state.set_state(Order.comment)
    await c.message.answer("Напишите комментарий к заказу (например, «без сахара», «позвонить у двери»):")
    await c.answer()


@client.message(Order.comment)
async def got_comment(m: Message, state: FSMContext, bot: Bot):
    co = (await state.get_data()).get("co", {})
    co["comment"] = (m.text or "").strip()[:300]
    await state.update_data(co=co)
    await state.set_state(None)
    await checkout_summary(m, bot, state, m.from_user.id)


def status_kb(o):
    oid, st = o["id"], o["status"]
    if st == "new":
        return kb([[("✅ Принять", f"os:{oid}:accepted"), ("❌ Отклонить", f"os:{oid}:cancelled")]])
    if st == "accepted":
        return kb([[("🍽 Готов" if o["type"] == "pickup" else "🛵 Передан курьеру", f"os:{oid}:ready"), ("❌ Отменить", f"os:{oid}:cancelled")]])
    if st == "ready":
        return kb([[("🏁 Выдан/доставлен", f"os:{oid}:done")]])
    return None


@client.callback_query(F.data == "ook")
async def confirm_order(c: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    co = d.get("co", {})
    u = run("SELECT * FROM users WHERE user_id=?", (c.from_user.id,), "one")
    if not co.get("pay") or not co.get("when") or not u or not u["phone"]:
        return await screen(c, bot, "Сессия устарела, начнём заново.", kb([[("🛒 Корзина", "cart")]]))
    if get("accepting") != "1":
        return await c.answer(get("pause_text"), show_alert=True)
    t = calc_totals(c.from_user.id, co)
    if not t["lines"]:
        return await c.answer("Корзина пуста", show_alert=True)
    items = json.dumps([{"name": l["name"], "qty": l["qty"], "unit": l["unit"], "item": l["item"], "opt": l["opt"], "addons": l["addons"]}
                        for l in t["lines"]], ensure_ascii=False)
    oid = run(
        "INSERT INTO orders(user_id,name,phone,type,address,when_t,pay,comment,items,subtotal,discount,bonus_used,fee,total,created,promo) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (c.from_user.id, u["name"], u["phone"], co["type"], co.get("address", ""), co["when"], co["pay"], co.get("comment", ""), items,
         t["sub"], t["disc"], t["bonus"], t["fee"], t["total"], now().isoformat(), t["promo"]),
    )
    run("DELETE FROM cart WHERE user_id=?", (c.from_user.id,))
    if t["bonus"]:
        run("UPDATE users SET bonus=bonus-? WHERE user_id=?", (t["bonus"], c.from_user.id))
    if t["promo"]:
        run("UPDATE promos SET uses=uses+1 WHERE code=?", (t["promo"],))
    await state.clear()
    o = run("SELECT * FROM orders WHERE id=?", (oid,), "one")
    text = f"✅ Заказ №{oid} принят!\n\n" + order_text(o, False).split("\n", 1)[1]
    if o["pay"] == "sbp":
        text += f"\n\n📲 Оплата: {get('pay_info')}\nПосле перевода нажмите кнопку ниже."
    rows = [[("📦 Мои заказы", "orders")], [("« Меню", "menu")]]
    if o["pay"] == "sbp":
        rows.insert(0, [("✅ Я оплатил", f"paid:{oid}")])
    await screen(c, bot, text, kb(rows))
    await notify_admins(bot, order_text(o), status_kb(o))


@client.callback_query(F.data.startswith("paid:"))
async def paid(c: CallbackQuery, bot: Bot):
    o = run("SELECT * FROM orders WHERE id=? AND user_id=?", (int(c.data[5:]), c.from_user.id), "one")
    if not o:
        return await c.answer()
    await notify_admins(bot, f"💸 Клиент сообщает об оплате заказа №{o['id']} ({money(o['total'])}). Проверьте поступление.")
    await c.answer("Спасибо! Проверим поступление.", show_alert=True)


# ================= заказы клиента =================
def user_orders(uid, limit=5):
    return run("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit), "all")


@client.callback_query(F.data == "orders")
async def my_orders(c: CallbackQuery, bot: Bot):
    rows = user_orders(c.from_user.id)
    if not rows:
        return await screen(c, bot, "Заказов пока нет.", kb([[("☕ Меню", "cats")], [("« Назад", "menu")]]))
    text = "📦 Ваши заказы\n\n" + "\n".join(f"№{o['id']} · {STAT.get(o['status'])} · {money(o['total'])}" for o in rows)
    btns = [[(f"№{o['id']} — подробнее", f"od:{o['id']}")] for o in rows]
    await screen(c, bot, text, kb(btns + [[("« Назад", "menu")]]))


@client.callback_query(F.data.startswith("od:"))
async def order_detail(c: CallbackQuery, bot: Bot):
    o = run("SELECT * FROM orders WHERE id=? AND user_id=?", (int(c.data[3:]), c.from_user.id), "one")
    if not o:
        return await c.answer("Заказ не найден", show_alert=True)
    rows = [[("🔁 Повторить заказ", f"rp:{o['id']}")]]
    if o["status"] == "new":
        rows.insert(0, [("❌ Отменить заказ", f"oc:{o['id']}")])
    await screen(c, bot, order_text(o, False), kb(rows + [[("« Заказы", "orders")]]))


@client.callback_query(F.data.startswith("rp:"))
async def repeat_order(c: CallbackQuery, bot: Bot):
    o = run("SELECT * FROM orders WHERE id=? AND user_id=?", (int(c.data[3:]), c.from_user.id), "one")
    if not o:
        return await c.answer()
    added = 0
    for it in json.loads(o["items"]):
        if it.get("item"):
            row = item_row(it["item"])
            opt = it["opt"] if run("SELECT 1 FROM options WHERE id=?", (it["opt"],), "one") else 0
            addons = [a for a in it.get("addons", []) if run("SELECT 1 FROM addons WHERE id=?", (a,), "one")]
        else:
            row = run("SELECT id FROM items WHERE ? LIKE name || '%' AND avail=1 ORDER BY length(name) DESC LIMIT 1", (it["name"],), "one")
            opt, addons = 0, []
        if row and (row["avail"] if "avail" in row.keys() else True):
            add_to_cart(c.from_user.id, row["id"] if "id" in row.keys() else it["item"], opt, addons, it["qty"])
            added += 1
    text = f"🔁 В корзину добавлено позиций: {added}. Проверьте состав и оформите заказ." if added else "Не удалось повторить: товаров уже нет в меню."
    await screen(c, bot, text, kb([[("🛒 Корзина", "cart")], [("« Меню", "menu")]]))


@client.callback_query(F.data.startswith("oc:"))
async def cancel_own(c: CallbackQuery, bot: Bot):
    o = run("SELECT * FROM orders WHERE id=? AND user_id=?", (int(c.data[3:]), c.from_user.id), "one")
    if not o or o["status"] != "new":
        return await c.answer("Заказ уже в работе, отмена только по телефону.", show_alert=True)
    await set_status(bot, o["id"], "cancelled", by_client=True)
    await screen(c, bot, "Заказ отменён.", kb([[("« Меню", "menu")]]))


STATUS_MSG = {
    "accepted": "👨‍🍳 Заказ №{id} принят, готовим!",
    "done": "🏁 Заказ №{id} выполнен. Приятного аппетита!",
}


async def set_status(bot: Bot, oid: int, status: str, by_client=False):
    o = run("SELECT * FROM orders WHERE id=?", (oid,), "one")
    if not o or o["status"] in ("done", "cancelled") or o["status"] == status:
        return None
    run("UPDATE orders SET status=? WHERE id=?", (status, oid))
    uid, text, markup = o["user_id"], None, None
    if status == "ready":
        text = f"✅ Заказ №{oid} готов — ждём вас!" if o["type"] == "pickup" else f"🛵 Заказ №{oid} передан курьеру, скоро будет у вас."
    elif status == "cancelled":
        text = f"❌ Заказ №{oid} отменён." + ("" if by_client else f" Если это ошибка, позвоните: {get('phone')}")
        if o["bonus_used"]:
            run("UPDATE users SET bonus=bonus+? WHERE user_id=?", (o["bonus_used"], uid))
            text += f"\nБонусы ({o['bonus_used']}) возвращены на счёт."
        if by_client:
            await notify_admins(bot, f"❌ Клиент отменил заказ №{oid} ({money(o['total'])}).")
    elif status == "done":
        earn = (o["total"] - o["fee"]) * geti("cashback") // 100
        if earn > 0:
            run("UPDATE users SET bonus=bonus+? WHERE user_id=?", (earn, uid))
            run("UPDATE orders SET bonus_earned=? WHERE id=?", (earn, oid))
        text = STATUS_MSG["done"].format(id=oid) + (f"\n🎁 Начислено бонусов: {earn}" if earn > 0 else "") + "\n\nОцените заказ:"
        markup = kb([[("⭐" * i, f"rv:{oid}:{i}") for i in (1, 2, 3, 4, 5)]])
    else:
        text = STATUS_MSG[status].format(id=oid)
    if uid > 0 and text:
        try:
            await bot.send_message(uid, text, reply_markup=markup)
        except Exception:
            logging.warning("Не удалось уведомить клиента %s", uid)
    return run("SELECT * FROM orders WHERE id=?", (oid,), "one")


@client.callback_query(F.data.startswith("rv:"))
async def review(c: CallbackQuery, bot: Bot):
    _, oid, stars = c.data.split(":")
    o = run("SELECT * FROM orders WHERE id=? AND user_id=?", (int(oid), c.from_user.id), "one")
    if not o:
        return await c.answer()
    run("UPDATE orders SET rating=? WHERE id=?", (int(stars), int(oid)))
    await screen(c, bot, "Спасибо за оценку! Ждём вас снова ☕", kb([[("☕ Заказать ещё", "cats")]]))
    flag = "⚠️ Низкая оценка! " if int(stars) <= 3 else ""
    await notify_admins(bot, f"{flag}{'⭐' * int(stars)} Оценка заказа №{oid}: {o['name']}, {o['phone']}")


@client.callback_query(F.data == "me")
async def cabinet(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    u = run("SELECT * FROM users WHERE user_id=?", (uid,), "one")
    q = lambda sql: run(sql, (uid,), "one")[0] or 0
    cnt = q("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='done'")
    spent = q("SELECT SUM(total) FROM orders WHERE user_id=? AND status='done'")
    text = (
        f"👤 Личный кабинет\n\nИмя: {(u and u['name']) or c.from_user.full_name}\nТелефон: {(u and u['phone']) or 'не указан'}\n"
        f"Адрес: {(u and u['address']) or 'не указан'}\n\n🎁 Бонусов на счёте: {(u and u['bonus']) or 0}\n"
        f"Заказов: {cnt}\nПотрачено: {money(spent)}\n\nКэшбэк {get('cashback')}% бонусами, можно оплатить до {get('bonus_max')}% следующего заказа."
    )
    await screen(c, bot, text, kb([[("📦 Мои заказы", "orders"), ("✏️ Изменить телефон", "chp")], [("« Назад", "menu")]]))


@client.callback_query(F.data == "chp")
async def change_phone(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Order.phone)
    await c.message.answer(
        "Отправьте новый контакт кнопкой или текстом.",
        reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
                                         resize_keyboard=True, one_time_keyboard=True),
    )
    await c.answer()


# ================= админка =================
def adm_summary() -> str:
    today = now().strftime("%Y-%m-%d")
    q = lambda sql, a=(): run(sql, a, "one")[0] or 0
    new = q("SELECT COUNT(*) FROM orders WHERE status='new'")
    act = q("SELECT COUNT(*) FROM orders WHERE status IN ('accepted','ready')")
    cnt = q("SELECT COUNT(*) FROM orders WHERE created LIKE ? AND status!='cancelled'", (today + "%",))
    rev = q("SELECT SUM(total) FROM orders WHERE created LIKE ? AND status!='cancelled'", (today + "%",))
    avg = rev // cnt if cnt else 0
    accepting = "🟢 принимаем заказы" if get("accepting") == "1" else "🔴 приём заказов выключен"
    return (
        f"🛠 Дашборд{' (демо)' if DEMO else ''}\n\n🆕 Новых заказов: {new}\n👨‍🍳 В работе: {act}\n\n"
        f"Сегодня: {cnt} заказов на {money(rev)}\nСредний чек: {money(avg)}\n"
        f"Клиентов в базе: {q('SELECT COUNT(*) FROM users')}\n\n{accepting}"
    )


def adm_menu():
    rows = [
        [("🆕 Новые", "a:new"), ("👨‍🍳 В работе", "a:act")],
        [("📅 Сегодня", "a:tod"), ("📊 Статистика", "a:st")],
        [("🍽 Меню и цены", "a:m"), ("➕ Добавки", "a:ao")],
        [("🏷 Промокоды", "a:pr"), ("⚙️ Настройки", "a:set")],
        [("📢 Рассылка", "a:bc"), ("📤 Экспорт CSV", "a:csv")],
        [("👑 Админы", "a:ad")],
    ]
    rows.append([("⏸ Пауза/приём заказов", "a:pause")])
    if DEMO:
        rows.append([("🎲 Наполнить примерами", "a:seed")])
    rows.append([("« Клиентское меню", "menu")])
    return kb(rows)


BACK = [("« Админка", "adm")]


@admin.message(Command("admin"))
async def adm_cmd(m: Message, state: FSMContext):
    await state.clear()
    remember_user(m)
    await m.answer(adm_summary(), reply_markup=adm_menu())


@admin.callback_query(F.data == "adm")
async def adm_cb(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await screen(c, bot, adm_summary(), adm_menu())


@admin.callback_query(F.data == "a:pause")
async def adm_pause(c: CallbackQuery, bot: Bot):
    put("accepting", "0" if get("accepting") == "1" else "1")
    await screen(c, bot, adm_summary(), adm_menu())


async def show_orders(c, bot, title, rows):
    if not rows:
        return await screen(c, bot, f"{title}\n\nЗаказов нет.", kb([BACK]))
    text = title + "\n\n" + "\n".join(f"№{o['id']} · {STAT.get(o['status'])} · {o['name']} · {money(o['total'])} · {o['when_t']}" for o in rows)
    btns = [[(f"№{o['id']} {o['name'][:12]} {money(o['total'])}", f"a:o:{o['id']}")] for o in rows]
    await screen(c, bot, text, kb(btns + [BACK]))


@admin.callback_query(F.data == "a:new")
async def adm_new(c: CallbackQuery, bot: Bot):
    await show_orders(c, bot, "🆕 Новые заказы", run("SELECT * FROM orders WHERE status='new' ORDER BY id LIMIT 15", (), "all"))


@admin.callback_query(F.data == "a:act")
async def adm_act(c: CallbackQuery, bot: Bot):
    await show_orders(c, bot, "👨‍🍳 В работе", run("SELECT * FROM orders WHERE status IN ('accepted','ready') ORDER BY id LIMIT 15", (), "all"))


@admin.callback_query(F.data == "a:tod")
async def adm_today(c: CallbackQuery, bot: Bot):
    d = now().strftime("%Y-%m-%d")
    await show_orders(c, bot, "📅 Заказы за сегодня", run("SELECT * FROM orders WHERE created LIKE ? ORDER BY id DESC LIMIT 15", (d + "%",), "all"))


@admin.callback_query(F.data.startswith("a:o:"))
async def adm_order(c: CallbackQuery, bot: Bot):
    o = run("SELECT * FROM orders WHERE id=?", (int(c.data[4:]),), "one")
    if not o:
        return await c.answer("Не найден", show_alert=True)
    markup = status_kb(o)
    rows = markup.inline_keyboard if markup else []
    await screen(c, bot, order_text(o), InlineKeyboardMarkup(inline_keyboard=list(rows) + [[InlineKeyboardButton(text="« Админка", callback_data="adm")]]))


@admin.callback_query(F.data.startswith("os:"))
async def adm_status(c: CallbackQuery, bot: Bot):
    _, oid, status = c.data.split(":")
    o = await set_status(bot, int(oid), status)
    if o is None:
        await c.answer("Статус уже изменён", show_alert=True)
        cur = run("SELECT * FROM orders WHERE id=?", (int(oid),), "one")
        if cur:
            try:
                await c.message.edit_text(order_text(cur), reply_markup=status_kb(cur))
            except TelegramBadRequest:
                pass
        return
    try:
        await c.message.edit_text(order_text(o), reply_markup=status_kb(o))
    except TelegramBadRequest:
        pass
    await c.answer(STAT[status])


@admin.callback_query(F.data == "a:st")
async def adm_stats(c: CallbackQuery, bot: Bot):
    n = now()
    today, month = n.strftime("%Y-%m-%d"), n.strftime("%Y-%m")
    week = (n - timedelta(days=6)).strftime("%Y-%m-%d")
    q = lambda sql, a=(): run(sql, a, "one")[0] or 0
    ok = "status!='cancelled'"
    t_c, t_r = q(f"SELECT COUNT(*) FROM orders WHERE substr(created,1,10)=? AND {ok}", (today,)), q(f"SELECT SUM(total) FROM orders WHERE substr(created,1,10)=? AND {ok}", (today,))
    w_c, w_r = q(f"SELECT COUNT(*) FROM orders WHERE substr(created,1,10)>=? AND {ok}", (week,)), q(f"SELECT SUM(total) FROM orders WHERE substr(created,1,10)>=? AND {ok}", (week,))
    m_c, m_r = q(f"SELECT COUNT(*) FROM orders WHERE created LIKE ? AND {ok}", (month + "%",)), q(f"SELECT SUM(total) FROM orders WHERE created LIKE ? AND {ok}", (month + "%",))
    canc = q("SELECT COUNT(*) FROM orders WHERE created LIKE ? AND status='cancelled'", (month + "%",))
    deliv = q(f"SELECT COUNT(*) FROM orders WHERE created LIKE ? AND type='delivery' AND {ok}", (month + "%",))
    rt = run("SELECT AVG(rating) FROM orders WHERE rating IS NOT NULL", (), "one")[0]
    tops: dict = {}
    for o in run(f"SELECT items FROM orders WHERE created LIKE ? AND {ok}", (month + "%",), "all"):
        for it in json.loads(o["items"]):
            key = re.split(r" \d+ мл| \+ ", it["name"])[0].strip()
            tops[key] = tops.get(key, 0) + it["qty"]
    top = sorted(tops.items(), key=lambda x: -x[1])[:5]
    text = (
        f"📊 Статистика\n\nСегодня: {t_c} зак. · {money(t_r)}\n7 дней: {w_c} зак. · {money(w_r)}\nМесяц: {m_c} зак. · {money(m_r)}\n"
        f"Средний чек (месяц): {money(m_r // m_c) if m_c else '0 ₽'}\nДоставок: {deliv} из {m_c}\nОтмен: {canc}\n"
        f"Средняя оценка: {round(rt, 1) if rt else '—'}\n\n🏆 Топ-5 за месяц:\n" + ("\n".join(f"{i}. {n} — {k} шт" for i, (n, k) in enumerate(top, 1)) or "пока нет данных")
    )
    await screen(c, bot, text, kb([BACK]))


# ----- меню: категории и товары -----
@admin.callback_query(F.data == "a:m")
async def adm_cats(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    rows = run("SELECT * FROM categories ORDER BY sort,id", (), "all")
    btns = [[(("✅ " if r["active"] else "🚫 ") + r["name"], f"a:mc:{r['id']}")] for r in rows]
    btns.append([("➕ Новый раздел", "a:mca")])
    await screen(c, bot, "🍽 Разделы меню. Нажмите на раздел, чтобы изменить товары.", kb(btns + [BACK]))


@admin.callback_query(F.data == "a:mca")
async def adm_cat_add(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.cat_add)
    await screen(c, bot, "Напишите название нового раздела:")


@admin.message(Adm.cat_add)
async def adm_cat_save(m: Message, state: FSMContext):
    run("INSERT INTO categories(name,sort) VALUES(?,99)", ((m.text or "Раздел").strip()[:40],))
    await state.clear()
    await m.answer("Раздел добавлен ✅", reply_markup=kb([[("🍽 Меню", "a:m")], BACK]))


@admin.callback_query(F.data.startswith("a:mc:"))
async def adm_cat(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    cid = int(c.data[5:])
    cat = run("SELECT * FROM categories WHERE id=?", (cid,), "one")
    items = run("SELECT * FROM items WHERE cat_id=?", (cid,), "all")
    btns = [[(("✅ " if i["avail"] else "🚫 ") + f"{i['name']} — {i['price']} ₽", f"a:mi:{i['id']}")] for i in items]
    btns.append([("➕ Добавить товар", f"a:mia:{cid}")])
    btns.append([("✏️ Переименовать", f"a:mcr:{cid}"), ("👁 Скрыть/показать", f"a:mct:{cid}")])
    if not items:
        btns.append([("🗑 Удалить раздел", f"a:mcd:{cid}")])
    await screen(c, bot, f"Раздел «{cat['name']}»", kb(btns + [[("« Разделы", "a:m")]]))


@admin.callback_query(F.data.startswith("a:mct:"))
async def adm_cat_toggle(c: CallbackQuery, state: FSMContext, bot: Bot):
    run("UPDATE categories SET active=1-active WHERE id=?", (int(c.data[6:]),))
    await adm_cats(c, state, bot)


@admin.callback_query(F.data.startswith("a:mcd:"))
async def adm_cat_del(c: CallbackQuery, state: FSMContext, bot: Bot):
    cid = int(c.data[6:])
    if not run("SELECT 1 FROM items WHERE cat_id=?", (cid,), "one"):
        run("DELETE FROM categories WHERE id=?", (cid,))
    await adm_cats(c, state, bot)


@admin.callback_query(F.data.startswith("a:mcr:"))
async def adm_cat_ren(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.cat_ren)
    await state.update_data(cid=int(c.data[6:]))
    await screen(c, bot, "Напишите новое название раздела:")


@admin.message(Adm.cat_ren)
async def adm_cat_ren_save(m: Message, state: FSMContext):
    run("UPDATE categories SET name=? WHERE id=?", ((m.text or "").strip()[:40], (await state.get_data())["cid"]))
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("🍽 Меню", "a:m")], BACK]))


@admin.callback_query(F.data.startswith("a:mia:"))
async def adm_item_add_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.item_add)
    await state.update_data(cid=int(c.data[6:]))
    await screen(c, bot, "Отправьте: Название; цена; описание\nНапример: Раф лавандовый; 350; Раф с лавандовым сиропом\nФото можно добавить после.")


@admin.message(Adm.item_add)
async def adm_item_add_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    if len(parts) < 2 or not parts[1].isdigit():
        return await m.answer("Формат: Название; цена; описание (описание можно пропустить).")
    cid = (await state.get_data())["cid"]
    iid = run("INSERT INTO items(cat_id,name,price,descr) VALUES(?,?,?,?)", (cid, parts[0][:60], int(parts[1]), (parts[2] if len(parts) > 2 else "")[:300]))
    await state.clear()
    await m.answer("Товар добавлен ✅", reply_markup=kb([[("Открыть товар", f"a:mi:{iid}")], [("🍽 Меню", "a:m")]]))


def adm_item_view(iid):
    it = item_row(iid)
    opts = run("SELECT * FROM options WHERE item_id=? ORDER BY id", (iid,), "all")
    text = (f"{it['name']}\n{it['descr'] or '(нет описания)'}\n\nЦена: {money(it['price'])}\n"
            f"Размеры: {', '.join(o['name'] + ' ' + str(o['price']) + ' ₽' for o in opts) or 'нет'}\n"
            f"Фото: {'своё' if it['photo'] else 'стандартное'}\nСтатус: {'в наличии' if it['avail'] else '🚫 в стоп-листе'}")
    rows = [
        [("🚫 В стоп-лист" if it["avail"] else "✅ Вернуть в меню", f"a:mis:{iid}")],
        [("💰 Цена", f"a:mie:{iid}:price"), ("✏️ Название", f"a:mie:{iid}:name")],
        [("📝 Описание", f"a:mie:{iid}:descr"), ("📷 Фото", f"a:mie:{iid}:photo")],
        [("📏 Размеры", f"a:mio:{iid}"), ("🗑 Удалить", f"a:mid:{iid}")],
        [("« К разделу", f"a:mc:{it['cat_id']}")],
    ]
    return text, kb(rows)


@admin.callback_query(F.data.startswith("a:mi:"))
async def adm_item(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    text, markup = adm_item_view(int(c.data[5:]))
    await screen(c, bot, text, markup)


@admin.callback_query(F.data.startswith("a:mis:"))
async def adm_item_stop(c: CallbackQuery, bot: Bot):
    iid = int(c.data[6:])
    run("UPDATE items SET avail=1-avail WHERE id=?", (iid,))
    text, markup = adm_item_view(iid)
    await screen(c, bot, text, markup)


@admin.callback_query(F.data.startswith("a:mid:"))
async def adm_item_del(c: CallbackQuery, state: FSMContext, bot: Bot):
    iid = int(c.data[6:])
    it = item_row(iid)
    run("DELETE FROM options WHERE item_id=?", (iid,))
    run("DELETE FROM items WHERE id=?", (iid,))
    c.data = f"a:mc:{it['cat_id']}" if it else "a:m"
    await adm_cat(c, state, bot) if it else await adm_cats(c, state, bot)


FIELD_NAMES = {"price": "новую цену (число)", "name": "новое название", "descr": "новое описание", "photo": "фото товара"}


@admin.callback_query(F.data.startswith("a:mie:"))
async def adm_item_edit_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    _, _, iid, field = c.data.split(":")
    await state.set_state(Adm.edit)
    await state.update_data(iid=int(iid), field=field)
    await screen(c, bot, f"Отправьте {FIELD_NAMES[field]}:")


@admin.message(Adm.edit, F.photo)
async def adm_item_photo(m: Message, state: FSMContext):
    d = await state.get_data()
    if d.get("field") != "photo":
        return await m.answer("Сейчас нужен текст, а не фото.")
    run("UPDATE items SET photo=? WHERE id=?", (m.photo[-1].file_id, d["iid"]))
    await state.clear()
    await m.answer("Фото сохранено ✅", reply_markup=kb([[("Открыть товар", f"a:mi:{d['iid']}")]]))


@admin.message(Adm.edit)
async def adm_item_edit_save(m: Message, state: FSMContext):
    d = await state.get_data()
    val = (m.text or "").strip()
    if d["field"] == "photo":
        return await m.answer("Нужно отправить именно фото.")
    if d["field"] == "price":
        if not val.isdigit():
            return await m.answer("Цена — число, например 250.")
        run("UPDATE items SET price=? WHERE id=?", (int(val), d["iid"]))
    else:
        col = {"name": "name", "descr": "descr"}[d["field"]]
        run(f"UPDATE items SET {col}=? WHERE id=?", (val[:300], d["iid"]))
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("Открыть товар", f"a:mi:{d['iid']}")]]))


@admin.callback_query(F.data.startswith("a:mio:"))
async def adm_options(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    iid = int(c.data[6:])
    opts = run("SELECT * FROM options WHERE item_id=?", (iid,), "all")
    btns = [[(f"🗑 {o['name']} — {o['price']} ₽", f"a:mod:{o['id']}:{iid}")] for o in opts]
    btns.append([("➕ Добавить размер", f"a:moa:{iid}")])
    await screen(c, bot, "📏 Размеры и объёмы (у каждого своя цена). Нажмите, чтобы удалить.", kb(btns + [[("« Товар", f"a:mi:{iid}")]]))


@admin.callback_query(F.data.startswith("a:mod:"))
async def adm_option_del(c: CallbackQuery, state: FSMContext, bot: Bot):
    _, _, oid, iid = c.data.split(":")
    run("DELETE FROM options WHERE id=?", (int(oid),))
    c.data = f"a:mio:{iid}"
    await adm_options(c, state, bot)


@admin.callback_query(F.data.startswith("a:moa:"))
async def adm_option_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.opt_add)
    await state.update_data(iid=int(c.data[6:]))
    await screen(c, bot, "Отправьте: Название; цена\nНапример: 350 мл; 300")


@admin.message(Adm.opt_add)
async def adm_option_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    if len(parts) != 2 or not parts[1].isdigit():
        return await m.answer("Формат: Название; цена")
    iid = (await state.get_data())["iid"]
    run("INSERT INTO options(item_id,name,price) VALUES(?,?,?)", (iid, parts[0][:30], int(parts[1])))
    await state.clear()
    await m.answer("Размер добавлен ✅", reply_markup=kb([[("📏 Размеры", f"a:mio:{iid}")]]))


# ----- добавки -----
@admin.callback_query(F.data == "a:ao")
async def adm_addons(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    rows = run("SELECT a.*, c.name AS cat FROM addons a LEFT JOIN categories c ON c.id=a.cat_id ORDER BY a.cat_id,a.id", (), "all")
    btns = [[(f"🗑 {r['cat']}: {r['name'][:22]} +{r['price']} ₽", f"a:aod:{r['id']}")] for r in rows]
    btns.append([("➕ Добавить", "a:aoa")])
    await screen(c, bot, "➕ Добавки (молоко, сиропы, шарик мороженого). Нажмите, чтобы удалить.", kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:aod:"))
async def adm_addon_del(c: CallbackQuery, state: FSMContext, bot: Bot):
    run("DELETE FROM addons WHERE id=?", (int(c.data[6:]),))
    await adm_addons(c, state, bot)


@admin.callback_query(F.data == "a:aoa")
async def adm_addon_cat(c: CallbackQuery, bot: Bot):
    rows = run("SELECT * FROM categories ORDER BY sort,id", (), "all")
    await screen(c, bot, "Для какого раздела добавка?", kb([[(r["name"], f"a:aoc:{r['id']}")] for r in rows] + [[("« Назад", "a:ao")]]))


@admin.callback_query(F.data.startswith("a:aoc:"))
async def adm_addon_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.addon_add)
    await state.update_data(cid=int(c.data[6:]))
    await screen(c, bot, "Отправьте: Название; цена\nНапример: Кокосовое молоко; 70")


@admin.message(Adm.addon_add)
async def adm_addon_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    if len(parts) != 2 or not parts[1].isdigit():
        return await m.answer("Формат: Название; цена")
    cid = (await state.get_data())["cid"]
    run("INSERT INTO addons(cat_id,name,price) VALUES(?,?,?)", (cid, parts[0][:40], int(parts[1])))
    await state.clear()
    await m.answer("Добавка сохранена ✅", reply_markup=kb([[("➕ Добавки", "a:ao")]]))


# ----- настройки -----
SET_FIELDS = {
    "shop_name": ("Название", "text"), "welcome": ("Приветствие", "text"), "address": ("Адрес", "text"), "phone": ("Телефон", "text"),
    "hours": ("Часы работы (08:00-21:00)", "hours"), "delivery_fee": ("Стоимость доставки, ₽", "num"),
    "free_from": ("Бесплатная доставка от, ₽", "num"), "min_order": ("Минимальный заказ на доставку, ₽", "num"),
    "cashback": ("Кэшбэк, %", "pct"), "bonus_max": ("Макс. доля оплаты бонусами, %", "pct"),
    "pay_info": ("Реквизиты для СБП", "text"), "about": ("Описание «О нас»", "text"), "pause_text": ("Сообщение при паузе", "text"),
}


@admin.callback_query(F.data == "a:set")
async def adm_settings(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    lines = []
    for k, (title, _) in SET_FIELDS.items():
        v = f"{get('open')}-{get('close')}" if k == "hours" else get(k)
        lines.append(f"{title}: {v[:50]}")
    btns = [[(f"✏️ {t}", f"a:sf:{k}")] for k, (t, _) in SET_FIELDS.items()]
    await screen(c, bot, "⚙️ Настройки\n\n" + "\n".join(lines), kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:sf:"))
async def adm_setting_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    key = c.data[5:]
    if key not in SET_FIELDS:
        return await c.answer()
    await state.set_state(Adm.setting)
    await state.update_data(key=key)
    await screen(c, bot, f"Напишите новое значение: {SET_FIELDS[key][0]}")


@admin.message(Adm.setting)
async def adm_setting_save(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    kind, val = SET_FIELDS[key][1], (m.text or "").strip()
    if kind == "num" and not val.isdigit():
        return await m.answer("Нужно число.")
    if kind == "pct" and not (val.isdigit() and 0 <= int(val) <= 100):
        return await m.answer("Нужно число от 0 до 100.")
    if kind == "hours":
        r = re.match(r"^(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})$", val)
        if not r or int(r[1]) * 60 + int(r[2]) >= int(r[3]) * 60 + int(r[4]):
            return await m.answer("Формат: 08:00-21:00")
        put("open", hm(int(r[1]) * 60 + int(r[2])))
        put("close", hm(int(r[3]) * 60 + int(r[4])))
    else:
        put(key, val[:400])
    await state.clear()
    await m.answer("Сохранено ✅", reply_markup=kb([[("⚙️ Настройки", "a:set")]]))


# ----- промокоды, рассылка, админы -----
@admin.callback_query(F.data == "a:pr")
async def adm_promos(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    rows = run("SELECT * FROM promos", (), "all")
    btns = [[(("✅ " if p["active"] else "🚫 ") + f"{p['code']} −{p['percent']}% (исп. {p['uses']})", f"a:prt:{p['code']}")] for p in rows]
    btns.append([("➕ Добавить", "a:pra")])
    await screen(c, bot, "🏷 Промокоды (скидка на сумму заказа). Нажмите на код, чтобы включить или выключить.", kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:prt:"))
async def adm_promo_toggle(c: CallbackQuery, state: FSMContext, bot: Bot):
    run("UPDATE promos SET active=1-active WHERE code=?", (c.data[6:],))
    await adm_promos(c, state, bot)


@admin.callback_query(F.data == "a:pra")
async def adm_promo_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.promo)
    await screen(c, bot, "Отправьте: КОД; процент\nНапример: КОФЕ10; 10")


@admin.message(Adm.promo)
async def adm_promo_save(m: Message, state: FSMContext):
    parts = [p.strip() for p in (m.text or "").split(";")]
    ok = len(parts) == 2 and re.fullmatch(r"[A-Za-zА-Яа-я0-9_-]{2,20}", parts[0]) and parts[1].isdigit() and 1 <= int(parts[1]) <= 90
    if not ok:
        return await m.answer("Формат: КОД; процент (1-90).")
    run("INSERT INTO promos(code,percent) VALUES(?,?) ON CONFLICT(code) DO UPDATE SET percent=excluded.percent, active=1", (parts[0].upper(), int(parts[1])))
    await state.clear()
    await m.answer("Промокод сохранён ✅", reply_markup=kb([[("🏷 Промокоды", "a:pr")]]))


@admin.callback_query(F.data == "a:bc")
async def adm_bc(c: CallbackQuery, state: FSMContext, bot: Bot):
    if DEMO:
        return await c.answer("В демо-режиме рассылка отключена. В рабочем боте она есть.", show_alert=True)
    await state.set_state(Adm.broadcast)
    await screen(c, bot, "Напишите текст рассылки. Его получат все, кто запускал бота.")


@admin.message(Adm.broadcast)
async def adm_bc_preview(m: Message, state: FSMContext):
    await state.update_data(text=m.text or "")
    n = run("SELECT COUNT(*) FROM users", (), "one")[0]
    await m.answer(f"Отправить {n} получателям?\n\n{m.text}", reply_markup=kb([[("✅ Отправить", "a:bcok")], BACK]))


@admin.callback_query(F.data == "a:bcok")
async def adm_bc_send(c: CallbackQuery, state: FSMContext, bot: Bot):
    text = (await state.get_data()).get("text")
    await state.clear()
    if not text or DEMO:
        return await c.answer("Нечего отправлять", show_alert=True)
    sent = 0
    for u in run("SELECT user_id FROM users", (), "all"):
        try:
            await bot.send_message(u["user_id"], text, reply_markup=kb([[("☕ Заказать", "cats")]]))
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await screen(c, bot, f"Отправлено: {sent}", kb([BACK]))


@admin.callback_query(F.data == "a:ad")
async def adm_admins(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    extra = run("SELECT user_id FROM admins", (), "all")
    text = "👑 Администраторы\n\nОсновные (из настроек сервера): " + (", ".join(map(str, sorted(ADMIN_IDS))) or "нет")
    if DEMO:
        text += "\n\nВ демо-режиме админкой может пользоваться любой."
    btns = [[(f"❌ Убрать {r['user_id']}", f"a:adr:{r['user_id']}")] for r in extra] + [[("➕ Добавить", "a:ada")]]
    await screen(c, bot, text, kb(btns + [BACK]))


@admin.callback_query(F.data.startswith("a:adr:"))
async def adm_admin_remove(c: CallbackQuery, state: FSMContext, bot: Bot):
    run("DELETE FROM admins WHERE user_id=?", (int(c.data[6:]),))
    await adm_admins(c, state, bot)


@admin.callback_query(F.data == "a:ada")
async def adm_admin_ask(c: CallbackQuery, state: FSMContext, bot: Bot):
    await state.set_state(Adm.admin)
    await screen(c, bot, "Отправьте числовой id нового администратора (его можно узнать у бота @userinfobot).")


@admin.message(Adm.admin)
async def adm_admin_save(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not t.isdigit():
        return await m.answer("Нужен числовой id.")
    run("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (int(t),))
    await state.clear()
    await m.answer("Администратор добавлен ✅", reply_markup=kb([[("👑 Админы", "a:ad")]]))


@admin.callback_query(F.data == "a:csv")
async def adm_csv(c: CallbackQuery):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["№", "дата", "клиент", "телефон", "тип", "адрес", "время", "оплата", "состав", "сумма", "скидка", "бонусы", "доставка", "итого", "статус", "промокод", "оценка"])
    for o in run("SELECT * FROM orders ORDER BY id", (), "all"):
        items = "; ".join(f"{i['name']} x{i['qty']}" for i in json.loads(o["items"]))
        w.writerow([o["id"], o["created"][:16].replace("T", " "), o["name"], o["phone"], o["type"], o["address"], o["when_t"], PAY.get(o["pay"], o["pay"]),
                    items, o["subtotal"], o["discount"], o["bonus_used"], o["fee"], o["total"], STAT.get(o["status"]), o["promo"] or "", o["rating"] or ""])
    await c.message.answer_document(BufferedInputFile(("﻿" + buf.getvalue()).encode("utf-8"), "orders.csv"), caption="Все заказы (откройте в Excel)")
    await c.answer()


@admin.callback_query(F.data == "a:seed")
async def adm_seed(c: CallbackQuery, bot: Bot):
    if not DEMO:
        return await c.answer()
    run("DELETE FROM orders WHERE user_id=0")
    samples = [
        ("Анна", "+7 900 111-22-33", "pickup", "", "Как можно скорее", "card", [("Капучино 350 мл", 300, 1), ("Чизкейк Нью-Йорк", 290, 1)], "done", 5),
        ("Сергей", "+7 900 222-33-44", "delivery", "ул. Ленина, 15, кв. 4", "Сегодня 13:30", "sbp", [("Латте 450 мл + Овсяное молоко", 430, 2), ("Круассан миндальный", 200, 2)], "accepted", None),
        ("Мария", "+7 900 333-44-55", "pickup", "", "Сегодня 15:00", "cash", [("Матча-латте 350 мл", 390, 1), ("Макарон", 90, 3)], "new", None),
        ("Олег", "+7 900 444-55-66", "delivery", "пр. Мира, 8, под. 2", "Как можно скорее", "card", [("Американо 350 мл", 210, 2), ("Тирамису", 310, 2), ("Сэндвич с лососем", 350, 1)], "ready", None),
        ("Ирина", "+7 900 555-66-77", "pickup", "", "Как можно скорее", "card", [("Флэт уайт", 290, 1)], "done", 4),
    ]
    for name, phone, typ, addr, when, pay, items, status, rating in samples:
        sub = sum(p * q for _, p, q in items)
        fee = 150 if typ == "delivery" and sub < geti("free_from") else 0
        js = json.dumps([{"name": n, "unit": p, "qty": q} for n, p, q in items], ensure_ascii=False)
        run("INSERT INTO orders(user_id,name,phone,type,address,when_t,pay,comment,items,subtotal,fee,total,status,created,rating) "
            "VALUES(0,?,?,?,?,?,?,'',?,?,?,?,?,?,?)", (name, phone, typ, addr, when, pay, js, sub, fee, sub + fee, status, now().isoformat(), rating))
    await screen(c, bot, "Примеры заказов добавлены. Загляните в «Новые», «В работе» и «Статистику».", kb([BACK]))


# ================= фоновые задачи =================
async def background(bot: Bot):
    while True:
        try:
            border = (now() - timedelta(hours=3)).isoformat()
            for u in run("SELECT u.user_id FROM users u WHERE u.reminded=0 AND EXISTS (SELECT 1 FROM cart c WHERE c.user_id=u.user_id) "
                         "AND (SELECT MAX(added) FROM cart c WHERE c.user_id=u.user_id)<?", (border,), "all"):
                run("UPDATE users SET reminded=1 WHERE user_id=?", (u["user_id"],))
                if cart_lines(u["user_id"]):
                    try:
                        await bot.send_message(u["user_id"], "☕ В корзине остались позиции. Оформим заказ?", reply_markup=kb([[("🛒 Открыть корзину", "cart")]]))
                    except Exception:
                        pass
        except Exception:
            logging.exception("Ошибка в фоновых задачах")
        await asyncio.sleep(300)


@client.message(F.text)
async def fallback(m: Message):
    await m.answer("Нажмите /start, чтобы открыть меню.", reply_markup=main_menu(m.from_user.id))


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задана переменная BOT_TOKEN")
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(admin)
    dp.include_router(client)
    task = asyncio.create_task(background(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
