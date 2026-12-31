"""SaveK bot: foydalanuvchi o'z akkauntini QR orqali ulaydi va o'zi a'zo bo'lgan
kanaldagi postni havola bilan Saved Messages'ga saqlaydi. To'lov: Telegram Stars."""
import asyncio
import hashlib
import html
import io
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, LabeledPrice, Message, PreCheckoutQuery)
from cryptography.fernet import Fernet
from telethon import TelegramClient
from telethon.errors import (FloodWaitError, PasswordHashInvalidError,
                             PhoneCodeExpiredError, PhoneCodeInvalidError,
                             PhoneNumberInvalidError, SessionPasswordNeededError)
from telethon.sessions import StringSession

BASE = Path(__file__).resolve().parent


def load_env():
    f = BASE / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("savek")

# ---------------- Baza ----------------
db = sqlite3.connect(BASE / "savek.db")
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, credits INTEGER NOT NULL DEFAULT 0,
  banned INTEGER NOT NULL DEFAULT 0, session BLOB, joined INTEGER, seen INTEGER,
  accepted TEXT);
CREATE TABLE IF NOT EXISTS payments(charge_id TEXT PRIMARY KEY, user_id INTEGER, stars INTEGER,
  credits INTEGER, refunded INTEGER NOT NULL DEFAULT 0, at INTEGER);
CREATE TABLE IF NOT EXISTS downloads(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  status TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
INSERT OR IGNORE INTO settings VALUES('free','3'),('packs','10:25,50:100,200:300');
""")
db.commit()


def q(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def setting(key):
    return one("SELECT value FROM settings WHERE key=?", key)[0]


def set_setting(key, value):
    q("UPDATE settings SET value=? WHERE key=?", str(value), key)


def parse_packs(text):
    """'10:25,50:100' -> {10: 25, 50: 100} (yuklash soni: Stars)."""
    packs = {}
    for part in text.split(","):
        c, s = part.split(":")
        c, s = int(c), int(s)
        if c <= 0 or not 1 <= s <= 10000:
            raise ValueError("noto'g'ri paket")
        packs[c] = s
    return packs


def ensure_user(u):
    now = int(time.time())
    q("INSERT OR IGNORE INTO users(id,name,credits,joined,seen) VALUES(?,?,?,?,?)",
      u.id, u.full_name, int(setting("free")), now, now)
    q("UPDATE users SET name=?, seen=? WHERE id=?", u.full_name, now, u.id)
    return one("SELECT * FROM users WHERE id=?", u.id)


def reserve(user_id):
    """1 ta yuklashni band qiladi. Balans yetmasa None."""
    with db:
        ok = db.execute("UPDATE users SET credits=credits-1 WHERE id=? AND credits>0 AND banned=0",
                        (user_id,)).rowcount
        if not ok:
            return None
        return db.execute("INSERT INTO downloads(user_id,status,at) VALUES(?,'pending',?)",
                          (user_id, int(time.time()))).lastrowid


def finish(download_id, success):
    """Muvaffaqiyatsiz bo'lsa balans qaytariladi (faqat bir marta)."""
    with db:
        row = db.execute("SELECT user_id,status FROM downloads WHERE id=?", (download_id,)).fetchone()
        if not row or row["status"] != "pending":
            return
        db.execute("UPDATE downloads SET status=? WHERE id=?", ("ok" if success else "fail", download_id))
        if not success:
            db.execute("UPDATE users SET credits=credits+1 WHERE id=?", (row["user_id"],))


LINK = re.compile(r"^(?:https?://)?t\.me/(?:c/(\d+)|([A-Za-z]\w{3,31}))(?:/\d+)?/(\d+)/?(?:\?\S*)?$")


def parse_link(text):
    m = LINK.match(text.strip())
    if not m:
        return None
    private_id, username, msg_id = m.groups()
    return (int("-100" + private_id) if private_id else username), int(msg_id)


# ---------------- Sozlamalar ----------------
def config():
    need = ["BOT_TOKEN", "API_ID", "API_HASH", "ADMIN_IDS", "SESSION_KEY"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        raise SystemExit(".env da yetishmaydi: " + ", ".join(missing))
    return (os.environ["BOT_TOKEN"], int(os.environ["API_ID"]), os.environ["API_HASH"],
            {int(x) for x in os.environ["ADMIN_IDS"].split(",")},
            Fernet(os.environ["SESSION_KEY"].encode()))


router = Router()
router.message.filter(F.chat.type == "private")
BOT_TOKEN = API_HASH = ""
API_ID = 0
ADMINS = set()
crypto = None
MAX_MB = int(os.environ.get("MAX_MB", "2000"))
slots = asyncio.Semaphore(3)          # bir vaqtda 3 ta yuklash
busy = set()                          # yuklayotgan foydalanuvchilar
logins = {}                           # uid -> asyncio.Task (login jarayoni)
pending_text = {}                     # uid -> Future (kod/parol kutish)
broadcasting = set()                  # xabar matni kutilayotgan adminlar
editing_oferta = set()                # yangi oferta matni kutilayotgan adminlar


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


PHONE_RE = re.compile(r"^\+\d{9,15}$")


async def ask(bot, uid, text):
    """Foydalanuvchidan matn kutadi (telefon, kod yoki parol), javobni o'chirib tashlaydi."""
    await bot.send_message(uid, text)
    pending_text[uid] = asyncio.get_running_loop().create_future()
    try:
        return await asyncio.wait_for(pending_text[uid], 180)
    finally:
        pending_text.pop(uid, None)


def menu(uid):
    rows = [[("🔗 Akkaunt ulash", "connect"), ("🔌 Uzish", "disconnect")],
            [("👤 Balans", "balance"), ("⭐ Sotib olish", "buy")]]
    if uid in ADMINS:
        rows.append([("🛠 Admin panel", "admin")])
    return kb(*rows)


def oferta():
    text = (BASE / "oferta.txt").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:12]


def accepted(uid):
    row = one("SELECT accepted FROM users WHERE id=?", uid)
    return uid in ADMINS or bool(row and row["accepted"] == oferta()[1])


async def show_oferta(bot, uid):
    text, version = oferta()
    for i in range(0, len(text), 4000):
        await bot.send_message(uid, text[i:i + 4000], parse_mode=None)
    await bot.send_message(uid, "Davom etish uchun ofertani qabul qiling.",
                           reply_markup=kb([("✅ Qabul qilaman", f"accept:{version}")]))


async def require_oferta(handler, event, data):
    """Oferta qabul qilinmaguncha botning boshqa funksiyalari yopiq."""
    uid = event.from_user.id
    if isinstance(event, Message):
        allowed = bool(event.successful_payment) or (event.text or "").startswith(
            ("/terms", "/paysupport"))
        private = event.chat.type == "private"
    else:
        allowed = event.data.startswith("accept:")
        private = True
    if not private or allowed or accepted(uid):
        return await handler(event, data)
    ensure_user(event.from_user)
    await show_oferta(data["bot"], uid)
    if isinstance(event, CallbackQuery):
        await event.answer()


def new_client(session=""):
    return TelegramClient(StringSession(session), API_ID, API_HASH, flood_sleep_threshold=60)


def load_session(uid):
    row = one("SELECT session FROM users WHERE id=?", uid)
    return crypto.decrypt(row["session"]).decode() if row and row["session"] else None


def drop_session(uid):
    q("UPDATE users SET session=NULL WHERE id=?", uid)


# ---------------- Asosiy buyruqlar ----------------
@router.message(CommandStart())
async def start(m: Message):
    u = ensure_user(m.from_user)
    await m.answer(
        "👋 <b>SaveK</b>\nO'zingiz a'zo bo'lgan kanal postini Saved Messages'ga saqlaydi.\n\n"
        "1. Akkauntni ulang\n2. Post havolasini yuboring\n\n"
        f"Balans: <b>{u['credits']}</b> ta yuklash", reply_markup=menu(u["id"]))


@router.message(Command("terms"))
async def terms(m: Message):
    await m.answer(oferta()[0][:4000], parse_mode=None)


@router.callback_query(F.data.startswith("accept:"))
async def accept(c: CallbackQuery):
    u = ensure_user(c.from_user)
    if c.data.split(":")[1] != oferta()[1]:
        return await c.answer("Oferta yangilangan, /start bosing.", show_alert=True)
    q("UPDATE users SET accepted=? WHERE id=?", oferta()[1], u["id"])
    await c.message.edit_text("✅ Oferta qabul qilindi.")
    await c.message.answer(f"Balans: <b>{u['credits']}</b> ta yuklash", reply_markup=menu(u["id"]))
    await c.answer()


@router.message(Command("paysupport"))
async def paysupport(m: Message):
    admins = ", ".join(f'<a href="tg://user?id={a}">admin</a>' for a in ADMINS)
    await m.answer(f"To'lov bo'yicha savollar: {admins}. ID: <code>{m.from_user.id}</code>")


@router.callback_query(F.data == "balance")
async def balance(c: CallbackQuery):
    u = ensure_user(c.from_user)
    status = "ulangan ✅" if u["session"] else "ulanmagan"
    await c.message.answer(f"Balans: <b>{u['credits']}</b>\nAkkaunt: {status}")
    await c.answer()


# ---------------- Akkaunt ulash (telefon raqami) ----------------
@router.callback_query(F.data == "connect")
async def connect_info(c: CallbackQuery):
    await c.message.answer(
        "⚠️ <b>Diqqat.</b> Ulanganda bot serveri akkauntingizga to'liq kirish huquqini oladi. "
        "Sessiya shifrlab saqlanadi va faqat siz yuborgan havolalar uchun ishlatiladi, "
        "lekin bot egasiga ishonsangizgina ulang.\n\n"
        "Istalgan payt «Uzish» tugmasi yoki Sozlamalar → Qurilmalar orqali bekor qilasiz.\n"
        "Kodingizni boshqa odamga aytmang.",
        reply_markup=kb([("✅ Roziman, boshlash", "phone_login")]))
    await c.answer()


@router.callback_query(F.data == "phone_login")
async def phone_login_start(c: CallbackQuery, bot: Bot):
    u = ensure_user(c.from_user)
    await c.answer()
    if u["banned"]:
        return
    if u["id"] in logins:
        return await c.message.answer("Ulash jarayoni allaqachon ketyapti.")
    task = asyncio.create_task(phone_login(bot, u["id"]))
    logins[u["id"]] = task
    task.add_done_callback(lambda _: logins.pop(u["id"], None))


async def phone_login(bot, uid):
    client = new_client()
    saved = False
    try:
        await client.connect()
        phone = None
        for _ in range(3):
            raw = await ask(bot, uid, "📱 Telefon raqamingizni xalqaro formatda yuboring, "
                                      "masalan: +998901234567")
            if PHONE_RE.match(raw.strip()):
                phone = raw.strip()
                break
            await bot.send_message(uid, "Format noto'g'ri, qayta urining.")
        if not phone:
            return await bot.send_message(uid, "❌ To'g'ri raqam kiritilmadi, bekor qilindi.")

        try:
            sent_code = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            return await bot.send_message(uid, "❌ Bunday raqam Telegram'da ro'yxatdan "
                                                "o'tmagan.")

        signed_in = False
        for _ in range(4):
            raw_code = await ask(bot, uid, "💬 Telegram'dan kelgan kodni yuboring.\n"
                                          "⚠️ Telegram xavfsizlik tizimi kodni ichida "
                                          "to'g'ridan-to'g'ri yuborsangiz uni bekor qiladi — "
                                          "shuning uchun raqamlar orasiga bitta nuqta yoki "
                                          "bo'sh joy qo'shib yuboring, masalan kod 12345 "
                                          "bo'lsa: <code>1.2345</code> yoki <code>123 45</code>.")
            code = re.sub(r"\D", "", raw_code)
            if not code:
                await bot.send_message(uid, "Kodda raqam topilmadi, qayta yuboring.")
                continue
            try:
                await client.sign_in(phone, code, phone_code_hash=sent_code.phone_code_hash)
                signed_in = True
                break
            except PhoneCodeInvalidError:
                await bot.send_message(uid, "Kod noto'g'ri, qayta urining.")
            except PhoneCodeExpiredError:
                sent_code = await client.send_code_request(phone)
                await bot.send_message(uid, "⌛ Kod eskirgan, yangi kod yuborildi. "
                                            "Tezroq kiriting.")
            except SessionPasswordNeededError:
                if await ask_password(bot, uid, client):
                    signed_in = True
                break
        if not signed_in:
            return await bot.send_message(uid, "❌ Kirish amalga oshmadi, qaytadan urinib ko'ring.")

        me = await client.get_me()
        if me.id != uid:
            await client.log_out()
            return await bot.send_message(uid, "❌ Faqat o'z akkauntingizni ulashingiz mumkin.")
        q("UPDATE users SET session=? WHERE id=?",
          crypto.encrypt(client.session.save().encode()), uid)
        saved = True
        await bot.send_message(uid, "✅ Ulandi. Endi post havolasini yuboring.")
    except asyncio.TimeoutError:
        await bot.send_message(uid, "⌛ Vaqt tugadi. Qaytadan urinib ko'ring.")
    except Exception:
        log.exception("login xatosi uid=%s", uid)
        await bot.send_message(uid, "❌ Ulashda xato. Keyinroq urinib ko'ring.")
    finally:
        if not saved and client.is_connected():
            try:
                if await client.is_user_authorized():
                    await client.log_out()
            except Exception:
                log.warning("tozalashda xato uid=%s", uid)
        await client.disconnect()


async def ask_password(bot, uid, client):
    """2FA parolini so'raydi; saqlamaydi, faqat shu kirish uchun ishlatadi."""
    for _ in range(3):
        password = await ask(bot, uid, "🔐 2 bosqichli parolingizni yuboring. "
                                       "U hech qayerga saqlanmaydi.")
        try:
            await client.sign_in(password=password)
            return True
        except PasswordHashInvalidError:
            await bot.send_message(uid, "Parol noto'g'ri, qayta yuboring.")
    return False


@router.callback_query(F.data == "disconnect")
async def disconnect(c: CallbackQuery):
    uid = c.from_user.id
    await c.answer()
    if uid in busy:
        return await c.message.answer("Avval yuklash tugasin.")
    session = load_session(uid)
    if not session:
        return await c.message.answer("Akkaunt ulanmagan.")
    client = new_client(session)
    revoked = False
    try:
        await client.connect()
        revoked = await client.log_out()
    except Exception:
        log.warning("logout xatosi uid=%s", uid)
    finally:
        await client.disconnect()
        drop_session(uid)
    await c.message.answer("🔌 Uzildi, sessiya o'chirildi." if revoked else
                           "Sessiya bazadan o'chirildi. Sozlamalar → Qurilmalardan ham tekshiring.")


# ---------------- To'lov (Telegram Stars) ----------------
@router.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    packs = parse_packs(setting("packs"))
    await c.message.answer("Paketni tanlang:", reply_markup=kb(
        *[[(f"{n} ta yuklash — {s} ⭐", f"pack:{n}")] for n, s in packs.items()]))
    await c.answer()


@router.callback_query(F.data.startswith("pack:"))
async def invoice(c: CallbackQuery, bot: Bot):
    n = int(c.data.split(":")[1])
    stars = parse_packs(setting("packs")).get(n)
    await c.answer()
    if stars:
        await bot.send_invoice(c.from_user.id, title=f"{n} ta yuklash", description="SaveK balansi",
                               payload=f"{n}:{stars}", currency="XTR", provider_token="",
                               prices=[LabeledPrice(label=f"{n} ta yuklash", amount=stars)])


@router.pre_checkout_query()
async def pre_checkout(p: PreCheckoutQuery):
    u = ensure_user(p.from_user)
    n, stars = map(int, p.invoice_payload.split(":"))
    ok = not u["banned"] and parse_packs(setting("packs")).get(n) == stars == p.total_amount
    await p.answer(ok=ok, error_message=None if ok else "Narx o'zgargan, qaytadan tanlang.")


@router.message(F.successful_payment)
async def paid(m: Message):
    ensure_user(m.from_user)
    p = m.successful_payment
    n = int(p.invoice_payload.split(":")[0])
    with db:
        new = db.execute("INSERT OR IGNORE INTO payments(charge_id,user_id,stars,credits,at) "
                         "VALUES(?,?,?,?,?)", (p.telegram_payment_charge_id, m.from_user.id,
                                               p.total_amount, n, int(time.time()))).rowcount
        if new:
            db.execute("UPDATE users SET credits=credits+? WHERE id=?", (n, m.from_user.id))
    await m.answer(f"✅ Balansga {n} ta yuklash qo'shildi.")


# ---------------- Admin panel ----------------
ADMIN_KB = kb([("📊 Statistika", "a:stats"), ("👥 Foydalanuvchilar", "a:users")],
              [("💳 To'lovlar", "a:pays"), ("📣 Xabar yuborish", "a:cast")],
              [("📝 Ofertani tahrirlash", "a:oferta"), ("⚙️ Sozlamalar", "a:set")])


@router.message(Command("admin"), F.from_user.id.func(lambda i: i in ADMINS))
async def admin_cmd(m: Message):
    await m.answer("🛠 Admin panel", reply_markup=ADMIN_KB)


def stats_text():
    day = int(time.time()) - 86400
    v = lambda sql, *a: one(sql, *a)[0] or 0
    return (
        "📊 <b>Statistika</b>\n"
        f"Foydalanuvchilar: {v('SELECT COUNT(*) FROM users')}\n"
        f"Yangi (24 soat): {v('SELECT COUNT(*) FROM users WHERE joined>?', day)}\n"
        f"Faol (24 soat): {v('SELECT COUNT(*) FROM users WHERE seen>?', day)}\n"
        f"Ulangan akkauntlar: {v('SELECT COUNT(*) FROM users WHERE session IS NOT NULL')}\n"
        f"Bloklangan: {v('SELECT COUNT(*) FROM users WHERE banned=1')}\n\n"
        f"Yuklashlar: {v('SELECT COUNT(*) FROM downloads WHERE status=?', 'ok')}\n"
        f"Yuklashlar (24 soat): {v('SELECT COUNT(*) FROM downloads WHERE status=? AND at>?', 'ok', day)}\n"
        f"Xatolar: {v('SELECT COUNT(*) FROM downloads WHERE status=?', 'fail')}\n\n"
        f"Tushum: {v('SELECT SUM(stars) FROM payments WHERE refunded=0')} ⭐\n"
        f"Tushum (24 soat): {v('SELECT SUM(stars) FROM payments WHERE refunded=0 AND at>?', day)} ⭐\n"
        f"Qaytarilgan: {v('SELECT SUM(stars) FROM payments WHERE refunded=1')} ⭐")


@router.callback_query(F.data.in_({"admin", "a:stats", "a:users", "a:pays", "a:cast", "a:oferta", "a:set"}))
async def admin_cb(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    if c.data == "admin":
        text = "🛠 Admin panel"
    elif c.data == "a:stats":
        text = stats_text()
    elif c.data == "a:users":
        rows = db.execute("SELECT * FROM users ORDER BY seen DESC LIMIT 15").fetchall()
        text = "👥 Oxirgi faollar:\n" + "\n".join(
            f"<code>{r['id']}</code> {html.escape(r['name'][:20])} | {r['credits']} ta"
            f"{' | 🚫' if r['banned'] else ''}" for r in rows)
    elif c.data == "a:pays":
        rows = db.execute("SELECT * FROM payments ORDER BY at DESC LIMIT 10").fetchall()
        text = "💳 Oxirgi to'lovlar:\n" + ("\n".join(
            f"<code>{r['user_id']}</code> {r['stars']}⭐ {'(qaytarilgan)' if r['refunded'] else ''}\n"
            f"<code>{r['charge_id']}</code>" for r in rows) or "yo'q")
    elif c.data == "a:cast":
        broadcasting.add(c.from_user.id)
        text = "Hammaga yuboriladigan xabarni yuboring. Bekor qilish: /cancel"
    elif c.data == "a:oferta":
        editing_oferta.add(c.from_user.id)
        text = "Yangi oferta matnini yuboring. Bekor qilish: /cancel"
    else:
        text = (f"⚙️ Bepul limit: {setting('free')}\nPaketlar: {setting('packs')}\n\n"
                "/setfree 3\n/setpacks 10:25,50:100 (soni:stars)\n/give ID 10\n"
                "/ban ID\n/unban ID\n/refund CHARGE_ID")
    await c.message.answer(text, reply_markup=ADMIN_KB)
    await c.answer()


@router.message(Command("setfree", "setpacks", "give", "ban", "unban", "refund", "cancel"),
                F.from_user.id.func(lambda i: i in ADMINS))
async def admin_commands(m: Message, bot: Bot):
    cmd, *args = m.text.split()
    cmd = cmd[1:].split("@")[0]
    try:
        if cmd == "cancel":
            broadcasting.discard(m.from_user.id)
            editing_oferta.discard(m.from_user.id)
        elif cmd == "setfree":
            set_setting("free", max(0, int(args[0])))
        elif cmd == "setpacks":
            parse_packs(args[0])
            set_setting("packs", args[0])
        elif cmd == "give":
            if not q("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?",
                     int(args[1]), int(args[0])).rowcount:
                return await m.answer("Foydalanuvchi topilmadi.")
        elif cmd in ("ban", "unban"):
            if not q("UPDATE users SET banned=? WHERE id=?", int(cmd == "ban"), int(args[0])).rowcount:
                return await m.answer("Foydalanuvchi topilmadi.")
        elif cmd == "refund":
            p = one("SELECT * FROM payments WHERE charge_id=? AND refunded=0", args[0])
            if not p:
                return await m.answer("To'lov topilmadi yoki qaytarilgan.")
            await bot.refund_star_payment(p["user_id"], p["charge_id"])
            q("UPDATE payments SET refunded=1 WHERE charge_id=?", p["charge_id"])
            q("UPDATE users SET credits=MAX(0,credits-?) WHERE id=?", p["credits"], p["user_id"])
        await m.answer("✅ Bajarildi")
    except (IndexError, ValueError):
        await m.answer("Format noto'g'ri. Admin panel → Sozlamalar.")


# ---------------- Matnlar: parol, broadcast, oferta, havola ----------------
@router.message(F.text)
async def on_text(m: Message, bot: Bot):
    u = ensure_user(m.from_user)
    uid = u["id"]
    future = pending_text.get(uid)
    if future and not future.done():
        future.set_result(m.text)
        return await m.delete()
    if uid in editing_oferta:
        editing_oferta.discard(uid)
        (BASE / "oferta.txt").write_text(m.text.strip(), encoding="utf-8")
        return await m.answer("✅ Oferta yangilandi. Endi foydalanuvchilardan yangi ofertani qabul qilish so'raladi.")
    if uid in broadcasting:
        broadcasting.discard(uid)
        sent = 0
        for row in db.execute("SELECT id FROM users WHERE banned=0").fetchall():
            try:
                await m.copy_to(row["id"])
                sent += 1
            except Exception:
                pass  # botni bloklaganlar
            await asyncio.sleep(0.05)
        return await m.answer(f"📣 Yuborildi: {sent}")
    if u["banned"]:
        return await m.answer("🚫 Siz bloklangansiz.")
    link = parse_link(m.text)
    if not link:
        return await m.answer("Post havolasini yuboring, masalan: https://t.me/c/1234567890/125",
                              reply_markup=menu(uid))
    session = load_session(uid)
    if not session:
        return await m.answer("Avval akkauntni ulang.", reply_markup=menu(uid))
    if uid in busy:
        return await m.answer("Oldingi yuklash tugashini kuting.")
    download_id = reserve(uid)
    if download_id is None:
        return await m.answer("Balans tugagan.", reply_markup=kb([("⭐ Sotib olish", "buy")]))
    busy.add(uid)
    success = False
    status = None
    try:
        status = await m.answer("⏳ Navbatda...")
        async with slots:
            await save_post(uid, session, *link, m.text.strip(), status)
        success = True
        await status.edit_text("✅ Saved Messages'ga yuborildi.")
    except UserError as e:
        await status.edit_text(f"❌ {e}\nBalansdan yechilmadi.")
    except FloodWaitError as e:
        await status.edit_text(f"Telegram cheklovi: {e.seconds} soniya kuting. Balansdan yechilmadi.")
    except Exception:
        log.exception("yuklash xatosi uid=%s", uid)
        if status:
            await m.answer("❌ Yuklab bo'lmadi. Balansdan yechilmadi.")
    finally:
        finish(download_id, success)
        busy.discard(uid)


class UserError(Exception):
    pass


async def save_post(uid, session, entity, msg_id, link, status):
    client = new_client(session)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            drop_session(uid)
            raise UserError("Sessiya bekor qilingan, akkauntni qayta ulang.")
        try:
            chat = await client.get_entity(entity)
        except ValueError:
            await client.get_dialogs()  # yopiq kanalni keshga olish
            try:
                chat = await client.get_entity(entity)
            except ValueError:
                raise UserError("Kanal topilmadi. Unga a'zo ekaningizni tekshiring.")
        msg = await client.get_messages(chat, ids=msg_id)
        if not msg:
            raise UserError("Xabar topilmadi.")
        items = [msg]
        if msg.grouped_id:  # albom
            near = await client.get_messages(chat, ids=list(range(max(1, msg_id - 9), msg_id + 10)))
            items = [x for x in near if x and x.grouped_id == msg.grouped_id]
        text = next((x.raw_text for x in items if x.raw_text), "")
        media = [x for x in items if x.file]
        if not media:
            if not text:
                raise UserError("Bu postda saqlanadigan narsa yo'q.")
            await client.send_message("me", f"{text[:3900]}\n\n🔗 {link}", parse_mode=None)
            return
        if sum(x.file.size or 0 for x in media) > MAX_MB * 1024 * 1024:
            raise UserError(f"Fayl {MAX_MB} MB dan katta.")

        last = 0

        async def progress(current, total):
            nonlocal last
            if total and time.monotonic() - last > 3:
                last = time.monotonic()
                try:
                    await status.edit_text(f"⏬ {int(current * 100 / total)}%")
                except Exception:
                    pass  # progress xatosi yuklashni to'xtatmasin

        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i, x in enumerate(media):
                folder = Path(tmp, str(i))
                folder.mkdir()
                path = await x.download_media(file=str(folder) + os.sep, progress_callback=progress)
                if not path:
                    raise UserError("Media yuklab bo'lmadi.")
                paths.append(path)
            caption = f"{text[:900]}\n\n🔗 {link}".strip()
            if len(paths) == 1:
                await client.send_file("me", paths[0], caption=caption, parse_mode=None,
                                       voice_note=bool(media[0].voice),
                                       video_note=bool(media[0].video_note),
                                       supports_streaming=True)
            else:
                await client.send_file("me", paths, caption=[caption] + [""] * (len(paths) - 1),
                                       parse_mode=None)
    finally:
        await client.disconnect()


async def main():
    global BOT_TOKEN, API_ID, API_HASH, ADMINS, crypto
    BOT_TOKEN, API_ID, API_HASH, ADMINS, crypto = config()
    # o'chib qolganda yarim qolgan yuklashlar balansini qaytarish
    for row in db.execute("SELECT id FROM downloads WHERE status='pending'").fetchall():
        finish(row["id"], False)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    oferta()  # fayl borligini ishga tushishda tekshirish
    dp = Dispatcher()
    router.message.middleware(require_oferta)
    router.callback_query.middleware(require_oferta)
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
