"""SaveK bot: foydalanuvchi o'z akkauntini ulaydi va o'zi a'zo bo'lgan
kanaldagi postni havola bilan Saved Messages'ga saqlaydi. To'lov: Karta (chek orqali)."""
import asyncio
import hashlib
import html
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (CallbackQuery, ChatJoinRequest, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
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
CREATE TABLE IF NOT EXISTS card_orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  credits INTEGER, amount INTEGER, status TEXT NOT NULL DEFAULT 'pending', at INTEGER);
CREATE TABLE IF NOT EXISTS downloads(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  status TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS force_channels(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL,
  link TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS join_requests(
  user_id INTEGER NOT NULL,
  chat_id TEXT NOT NULL,
  at INTEGER,
  PRIMARY KEY(user_id, chat_id)
);
INSERT OR IGNORE INTO settings VALUES
  ('free','3'),
  ('packs','10:10000,50:40000,200:120000'),
  ('card','8600 0000 0000 0000 (Ism Familiya)'),
  ('pay_chat',''),
  ('cast_rpm','120');
""")
for _col, _col_type in [("acc_id", "INTEGER"), ("acc_phone", "TEXT")]:
    try:
        db.execute(f"ALTER TABLE users ADD COLUMN {_col} {_col_type}")
    except sqlite3.OperationalError:
        pass
db.executescript("""
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  file_id TEXT,
  text TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  reply_text TEXT,
  at INTEGER
);
INSERT OR IGNORE INTO settings VALUES ('support_chat', '');
""")
db.commit()
def q(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def setting(key):
    row = one("SELECT value FROM settings WHERE key=?", key)
    return row[0] if row else ""


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", key, str(value))


def parse_packs(text):
    """'10:10000,50:40000' -> {10: 10000, 50: 40000} (yuklash soni: so'm)."""
    packs = {}
    for part in text.split(","):
        c, s = part.strip().split(":")
        c, s = int(c), int(s)
        if c <= 0 or s <= 0:
            raise ValueError("noto'g'ri paket")
        packs[c] = s
    return packs


def ensure_user(u):
    now = int(time.time())
    q("INSERT OR IGNORE INTO users(id,name,credits,joined,seen) VALUES(?,?,?,?,?)",
      u.id, u.full_name, int(setting("free") or 0), now, now)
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


def get_cast_rpm() -> int:
    try:
        v = int(setting("cast_rpm") or "120")
        return max(10, min(1500, v))
    except ValueError:
        return 120


router = Router()
BOT_TOKEN = API_HASH = ""
API_ID = 0
ADMINS = set()
crypto = None
MAX_MB = int(os.environ.get("MAX_MB", "2000"))
slots = asyncio.Semaphore(3)
busy = set()
logins = {}
pending_text = {}
pending_receipt = {}

# Yagona holat boshqaruvi (eski holat avtomatik tozalanadi)
admin_state = {}      # uid -> {"mode": ..., "kind": ...}
user_state = {}       # uid -> {"mode": "support"}
cast_drafts = {}      # uid -> {"kind": ..., "file_id": ..., "text": ..., "buttons": [...]}
direct_drafts = {}    # admin_uid -> {"target_id": int, "kind": ..., "file_id": ..., "text": ..., "buttons": [...]}
active_casts = {}     # uid -> asyncio.Task


def clear_admin_state(uid: int, *, clear_draft: bool = False):
    admin_state.pop(uid, None)
    if clear_draft:
        cast_drafts.pop(uid, None)
        direct_drafts.pop(uid, None)


def clear_user_flows(uid: int, *, clear_draft: bool = False):
    pending_receipt.pop(uid, None)
    user_state.pop(uid, None)
    clear_admin_state(uid, clear_draft=clear_draft)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def parse_broadcast_buttons(raw: str):
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        row = []
        for part in re.split(r"\s*\|\|\s*|\s*;\s*", line):
            part = part.strip()
            if not part or "|" not in part:
                raise ValueError("tugma formati")
            title, url = [x.strip() for x in part.split("|", 1)]
            if not title or not re.match(r"^https?://", url):
                raise ValueError("noto'g'ri havola")
            row.append(InlineKeyboardButton(text=title[:64], url=url))
        if row:
            rows.append(row[:3])
    if not rows:
        raise ValueError("tugma yo'q")
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_cast_markup(draft: dict):
    btns = draft.get("buttons") or []
    if not btns:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b["text"], url=b["url"]) for b in row] for row in btns
    ])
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
            [("👤 Profil", "profile"), ("💳 Sotib olish", "buy")],
            [("🆘 Qo'llab-quvvatlash", "support")]]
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


# ---------------- Majburiy obuna (ochiq, yopiq, zayafkali) ----------------
@router.chat_join_request()
async def on_join_request(req: ChatJoinRequest):
    """Zayafkali kanalga so'rov yuborilganda bazaga qayd etadi."""
    q("INSERT OR REPLACE INTO join_requests(user_id, chat_id, at) VALUES(?, ?, ?)",
      req.from_user.id, str(req.chat.id), int(time.time()))


async def get_missing_channels(bot: Bot, uid: int):
    """Foydalanuvchi hali obuna bo'lmagan (yoki zayafka yubormagan) kanallarni qaytaradi."""
    if uid in ADMINS:
        return []
    channels = db.execute("SELECT * FROM force_channels ORDER BY id").fetchall()
    if not channels:
        return []
    missing = []
    for ch in channels:
        chat_id_str = str(ch["chat_id"])
        # Zayafkali kanal: avval bazada so'rov bor-yo'qligini tekshiramiz
        if ch["kind"] == "request":
            if one("SELECT 1 FROM join_requests WHERE user_id=? AND chat_id=?", uid, chat_id_str):
                continue
        try:
            chat_id = int(chat_id_str) if chat_id_str.lstrip("-").isdigit() else chat_id_str
            member = await bot.get_chat_member(chat_id, uid)
            if member.status in ("member", "administrator", "creator"):
                continue
            if ch["kind"] == "request" and member.status == "restricted":
                continue
        except Exception as e:
            log.warning("obuna tekshirishda xato ch=%s uid=%s: %s", chat_id_str, uid, e)
            # Agar bot kanalga admin bo'lmasa yoki xato bo'lsa, foydalanuvchini bloklamaslik uchun o'tkazib yuboramiz
            continue
        missing.append(ch)
    return missing


def sub_markup(missing):
    rows = [[InlineKeyboardButton(text=f"➕ {ch['title']}", url=ch["link"])] for ch in missing]
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_sub_prompt(bot: Bot, uid: int, missing):
    await bot.send_message(
        uid,
        "🔒 <b>Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling</b> "
        "(yoki zayafka yuboring):",
        reply_markup=sub_markup(missing)
    )


async def require_access(handler, event, data):
    """Avval oferta, keyin majburiy obuna tekshiriladi."""
    uid = event.from_user.id
    if isinstance(event, Message):
        allowed = (event.text or "").startswith(("/terms", "/paysupport"))
        private = event.chat.type == "private"
    elif isinstance(event, CallbackQuery):
        allowed = event.data.startswith(("accept:", "pay_ok:", "pay_no:", "check_sub"))
        private = True
    else:
        return await handler(event, data)

    if not private or allowed:
        return await handler(event, data)

    ensure_user(event.from_user)
    if not accepted(uid):
        await show_oferta(data["bot"], uid)
        if isinstance(event, CallbackQuery):
            await event.answer()
        return

    missing = await get_missing_channels(data["bot"], uid)
    if missing:
        await show_sub_prompt(data["bot"], uid, missing)
        if isinstance(event, CallbackQuery):
            await event.answer("Avval kanallarga obuna bo'ling!", show_alert=True)
        return

    return await handler(event, data)


@router.callback_query(F.data == "check_sub")
async def check_sub_cb(c: CallbackQuery, bot: Bot):
    missing = await get_missing_channels(bot, c.from_user.id)
    if missing:
        try:
            await c.message.edit_reply_markup(reply_markup=sub_markup(missing))
        except Exception:
            pass
        return await c.answer("Hali hamma kanallarga obuna bo'lmadingiz!", show_alert=True)
    await c.message.edit_text("✅ Obuna tasdiqlandi! Botdan foydalanishingiz mumkin.")
    u = ensure_user(c.from_user)
    await c.message.answer(f"Balans: <b>{u['credits']}</b> ta yuklash", reply_markup=menu(u["id"]))
    await c.answer()


def new_client(session=""):
    return TelegramClient(StringSession(session), API_ID, API_HASH, flood_sleep_threshold=60)


def load_session(uid):
    row = one("SELECT session FROM users WHERE id=?", uid)
    return crypto.decrypt(row["session"]).decode() if row and row["session"] else None


def drop_session(uid):
    q("UPDATE users SET session=NULL, acc_id=NULL, acc_phone=NULL WHERE id=?", uid)


# ---------------- Asosiy buyruqlar ----------------
@router.message(CommandStart(), F.chat.type == "private")
async def start(m: Message):
    clear_user_flows(m.from_user.id)
    u = ensure_user(m.from_user)
    args = (m.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].startswith("reply_") and m.from_user.id in ADMINS:
        try:
            tid = int(args[1].split("_", 1)[1])
            t = one("SELECT * FROM tickets WHERE id=?", tid)
            if t:
                admin_state[m.from_user.id] = {"mode": "ticket_reply", "ticket_id": tid, "user_id": t["user_id"]}
                return await m.answer(
                    f"✉️ <b>Murojaat #{tid}</b>ga javob yozing (matn yoki rasm/fayl):",
                    reply_markup=CANCEL_ADMIN_KB
                )
        except Exception:
            pass
    await m.answer(
        "👋 <b>SaveK</b>\nO'zingiz a'zo bo'lgan kanal postini Saved Messages'ga saqlaydi.\n\n"
        "1. Akkauntni ulang\n2. Post havolasini yuboring\n\n"
        f"Balans: <b>{u['credits']}</b> ta yuklash", reply_markup=menu(u["id"]))


@router.message(Command("terms"), F.chat.type == "private")
async def terms(m: Message):
    await m.answer(oferta()[0][:4000], parse_mode=None)


@router.callback_query(F.data.startswith("accept:"))
async def accept(c: CallbackQuery, bot: Bot):
    u = ensure_user(c.from_user)
    if c.data.split(":")[1] != oferta()[1]:
        return await c.answer("Oferta yangilangan, /start bosing.", show_alert=True)
    q("UPDATE users SET accepted=? WHERE id=?", oferta()[1], u["id"])
    await c.message.edit_text("✅ Oferta qabul qilindi.")
    missing = await get_missing_channels(bot, u["id"])
    if missing:
        await show_sub_prompt(bot, u["id"], missing)
    else:
        await c.message.answer(f"Balans: <b>{u['credits']}</b> ta yuklash", reply_markup=menu(u["id"]))
    await c.answer()


@router.message(Command("paysupport"), F.chat.type == "private")
async def paysupport(m: Message):
    clear_user_flows(m.from_user.id)
    await m.answer(
        f"🆘 Savol yoki murojaatingiz bo'lsa, quyidagi tugmani bosing. ID: <code>{m.from_user.id}</code>",
        reply_markup=kb([("🆘 Qo'llab-quvvatlash", "support")])
    )


@router.callback_query(F.data == "support")
async def support_cb(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
    user_state[c.from_user.id] = {"mode": "support"}
    await c.message.answer(
        "🆘 <b>Qo'llab-quvvatlash</b>\n\n"
        "Murojaatingizni (matn, <b>rasm</b> yoki <b>fayl</b>) shu yerga yuboring. "
        "Operatorlarimiz tez orada botning o'zida javob berishadi.",
        reply_markup=kb([("❌ Bekor qilish", "cancel_user")])
    )
    await c.answer()


@router.callback_query(F.data == "cancel_user")
async def cancel_user_cb(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
    await c.message.edit_text("Bekor qilindi.", reply_markup=menu(c.from_user.id))
    await c.answer()


async def send_ticket_to_staff(bot: Bot, ticket_id: int, u, kind: str, file_id, text: str):
    me = await bot.get_me()
    reply_url = f"https://t.me/{me.username}?start=reply_{ticket_id}"
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✉️ Javob berish (Botda)", url=reply_url)]
    ])
    caption = (
        f"📩 <b>Yangi murojaat #{ticket_id}</b>\n"
        f"👤 {html.escape(u['name'])}\n"
        f"🆔 Bot ID: <code>{u['id']}</code>\n"
        f"📱 Raqam: <code>{html.escape(u['acc_phone'] or '—')}</code>\n\n"
        f"{html.escape(text or '')}"
    )
    sup_chat = setting("support_chat").strip()
    targets = [sup_chat] if sup_chat else list(ADMINS)
    for t in targets:
        try:
            cid = int(t) if str(t).lstrip("-").isdigit() else t
            if kind == "photo" and file_id:
                await bot.send_photo(cid, file_id, caption=caption, reply_markup=markup)
            elif kind == "document" and file_id:
                await bot.send_document(cid, file_id, caption=caption, reply_markup=markup)
            else:
                await bot.send_message(cid, caption, reply_markup=markup)
        except Exception:
            log.exception("murojaat yuborishda xato target=%s", t)


@router.callback_query(F.data.in_({"balance", "profile"}))
async def profile_cb(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
    u = ensure_user(c.from_user)
    status = "Ulangan ✅" if u["session"] else "Ulanmagan ❌"
    acc_phone = f"<code>{html.escape(u['acc_phone'])}</code>" if u["acc_phone"] else "—"
    acc_id = f"<code>{u['acc_id']}</code>" if u["acc_id"] else "—"
    await c.message.answer(
        "👤 <b>Profil</b>\n\n"
        f"🆔 Botdagi ID: <code>{u['id']}</code>\n"
        f"📱 Ulangan raqam: {acc_phone}\n"
        f"🪪 Ulangan akkaunt ID: {acc_id}\n"
        f"🔗 Akkaunt holati: {status}\n"
        f"💳 Balans: <b>{u['credits']}</b> ta yuklash",
        reply_markup=kb([("💳 Sotib olish", "buy"), ("🆘 Qo'llab-quvvatlash", "support")])
    )
    await c.answer()


# ---------------- Akkaunt ulash (telefon raqami) ----------------
@router.callback_query(F.data == "connect")
async def connect_info(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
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
        q("UPDATE users SET acc_id=?, acc_phone=? WHERE id=?", me.id, getattr(me, "phone", None) or "", uid)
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
    clear_user_flows(c.from_user.id)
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


# ---------------- To'lov (Karta / Chek orqali) ----------------
@router.callback_query(F.data == "buy")
async def buy(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
    packs = parse_packs(setting("packs"))
    await c.message.answer("Paketni tanlang:", reply_markup=kb(
        *[[(f"{n} ta yuklash — {s:,} so'm".replace(",", " "), f"pack:{n}")] for n, s in packs.items()]))
    await c.answer()


@router.callback_query(F.data.startswith("pack:"))
async def select_pack(c: CallbackQuery):
    clear_user_flows(c.from_user.id)
    u = ensure_user(c.from_user)
    if u["banned"]:
        return await c.answer("Siz bloklangansiz.", show_alert=True)
    n = int(c.data.split(":")[1])
    amount = parse_packs(setting("packs")).get(n)
    await c.answer()
    if not amount:
        return await c.message.answer("Paket topilmadi, qaytadan tanlang.")
    pending_receipt[u["id"]] = (n, amount)
    card_info = setting("card") or "Karta raqami kiritilmagan"
    amount_fmt = f"{amount:,}".replace(",", " ")
    await c.message.answer(
        f"💳 <b>To'lov ma'lumotlari</b>\n\n"
        f"Paket: <b>{n} ta yuklash</b>\n"
        f"Summa: <b>{amount_fmt} so'm</b>\n"
        f"Karta: <code>{html.escape(card_info)}</code>\n\n"
        "To'lovni amalga oshirgach, <b>chek rasmini (skrinshot) yoki PDF faylini</b> shu yerga yuboring.",
        reply_markup=kb([("❌ Bekor qilish", "cancel_pay")]))


@router.callback_query(F.data == "cancel_pay")
async def cancel_pay(c: CallbackQuery):
    pending_receipt.pop(c.from_user.id, None)
    await c.message.edit_text("To'lov bekor qilindi.")
    await c.answer()


@router.message(F.chat.type == "private", F.photo | F.document)
async def on_media_private(m: Message, bot: Bot):
    u = ensure_user(m.from_user)
    uid = u["id"]

    st = admin_state.get(uid)
    if uid in ADMINS and st and st.get("mode") == "ticket_reply":
        clear_admin_state(uid)
        tid, target_uid = st["ticket_id"], st["user_id"]
        q("UPDATE tickets SET status='answered', reply_text=? WHERE id=?", m.caption or "[media]", tid)
        cap = f"📩 <b>Murojaat #{tid} bo'yicha javob:</b>\n\n{html.escape(m.caption or '')}"
        if m.photo:
            await bot.send_photo(target_uid, m.photo[-1].file_id, caption=cap)
        else:
            await bot.send_document(target_uid, m.document.file_id, caption=cap)
        return await m.answer(f"✅ Murojaat #{tid} ga javob yuborildi.", reply_markup=ADMIN_KB)

    if uid in ADMINS and st and st.get("mode") == "dm_media":
        clear_admin_state(uid)
        tid = st["target_id"]
        if m.photo:
            draft = {"target_id": tid, "kind": "photo", "file_id": m.photo[-1].file_id, "text": m.caption or "", "buttons": []}
        else:
            draft = {"target_id": tid, "kind": "document", "file_id": m.document.file_id, "text": m.caption or "", "buttons": []}
        direct_drafts[uid] = draft
        return await show_dm_preview(bot, uid, draft)

    ust = user_state.get(uid)
    if ust and ust.get("mode") == "support":
        user_state.pop(uid, None)
        kind = "photo" if m.photo else "document"
        fid = m.photo[-1].file_id if m.photo else m.document.file_id
        cur = q("INSERT INTO tickets(user_id, kind, file_id, text, status, at) VALUES(?,?,?,?, 'open', ?)",
                uid, kind, fid, m.caption or "", int(time.time()))
        await send_ticket_to_staff(bot, cur.lastrowid, u, kind, fid, m.caption or "")
        return await m.answer(f"✅ Murojaatingiz (#{cur.lastrowid}) qabul qilindi. Tez orada shu yerda javob beramiz.", reply_markup=menu(uid))

    if uid in ADMINS and st and st.get("mode") == "cast_media":
        clear_admin_state(uid)
        if m.photo:
            draft = {"kind": "photo", "file_id": m.photo[-1].file_id, "text": m.caption or "", "buttons": []}
        else:
            draft = {"kind": "document", "file_id": m.document.file_id, "text": m.caption or "", "buttons": []}
        cast_drafts[uid] = draft
        return await show_cast_preview(bot, uid, draft)

    order_data = pending_receipt.get(uid)
    if not order_data:
        return await m.answer("Avval paketni tanlang.", reply_markup=kb([("💳 Sotib olish", "buy")]))
    credits_n, amount = order_data

    pay_chat = setting("pay_chat").strip()
    targets = []
    if pay_chat:
        targets.append(pay_chat)
    for aid in ADMINS:
        if str(aid) not in {str(t) for t in targets}:
            targets.append(aid)

    amount_fmt = f"{amount:,}".replace(",", " ")
    username = f"@{m.from_user.username}" if m.from_user.username else "yo'q"
    draft_order_id = (one("SELECT COALESCE(MAX(id), 0) + 1 FROM card_orders")[0])
    caption = (
        f"🧾 <b>Yangi to'lov zayavkasi #{draft_order_id}</b>\n\n"
        f"👤 Foydalanuvchi: {html.escape(m.from_user.full_name)}\n"
        f"🆔 ID: <code>{uid}</code> | Username: {username}\n"
        f"📦 Paket: <b>{credits_n} ta yuklash</b>\n"
        f"💰 Summa: <b>{amount_fmt} so'm</b>"
    )
    markup = kb([("✅ Tasdiqlash", f"pay_ok:{draft_order_id}"), ("❌ Rad etish", f"pay_no:{draft_order_id}")])

    sent_any = False
    for target in targets:
        try:
            chat_id = int(target) if str(target).lstrip("-").isdigit() else target
            if m.photo:
                await bot.send_photo(chat_id, m.photo[-1].file_id, caption=caption, reply_markup=markup)
            else:
                await bot.send_document(chat_id, m.document.file_id, caption=caption, reply_markup=markup)
            sent_any = True
            if pay_chat:
                break
        except Exception:
            log.exception("chek yuborishda xato target=%s", target)

    if sent_any:
        pending_receipt.pop(uid, None)
        cur = q("INSERT INTO card_orders(user_id, credits, amount, status, at) VALUES(?,?,?,'pending',?)",
                uid, credits_n, amount, int(time.time()))
        order_id = cur.lastrowid
        await m.answer(
            f"✅ Chekingiz (#{order_id}) adminga yuborildi. Tasdiqlangach balansingizga {credits_n} ta yuklash qo'shiladi.",
            reply_markup=kb([("🆘 Qo'llab-quvvatlash", "support")])
        )
    else:
        await m.answer(
            "❌ Chekni yuborishda texnik xato yuz berdi. Qayta yuborib ko'ring yoki qo'llab-quvvatlashga murojaat qiling.",
            reply_markup=kb([("🆘 Qo'llab-quvvatlash", "support"), ("💳 Sotib olish", "buy")])
        )


@router.callback_query(F.data.startswith(("pay_ok:", "pay_no:")))
async def handle_payment_decision(c: CallbackQuery, bot: Bot):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    action, oid_str = c.data.split(":")
    order_id = int(oid_str)
    with db:
        row = db.execute("SELECT * FROM card_orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            return await c.answer("Zayavka topilmadi.", show_alert=True)
        if row["status"] != "pending":
            return await c.answer(f"Allaqachon ko'rib chiqilgan: {row['status']}", show_alert=True)
        new_status = "approved" if action == "pay_ok" else "rejected"
        db.execute("UPDATE card_orders SET status=? WHERE id=?", (new_status, order_id))
        if new_status == "approved":
            db.execute("UPDATE users SET credits=credits+? WHERE id=?", (row["credits"], row["user_id"]))

    old_caption = c.message.caption or c.message.text or ""
    badge = "✅ TASDIQLANDI" if new_status == "approved" else "❌ RAD ETILDI"
    admin_tag = html.escape(c.from_user.full_name)
    new_text = f"{old_caption}\n\n<b>{badge}</b> ({admin_tag})"
    try:
        if c.message.caption is not None:
            await c.message.edit_caption(caption=new_text, reply_markup=None)
        else:
            await c.message.edit_text(text=new_text, reply_markup=None)
    except Exception:
        pass

    try:
        if new_status == "approved":
            await bot.send_message(
                row["user_id"],
                f"✅ To'lovingiz (#{order_id}) tasdiqlandi! Balansingizga <b>{row['credits']}</b> ta yuklash qo'shildi."
            )
        else:
            await bot.send_message(
                row["user_id"],
                f"❌ To'lovingiz (#{order_id}) rad etildi. Savollar bo'lsa, pastdagi tugmadan foydalaning."
            )
    except Exception:
        pass
    await c.answer(badge)


# ---------------- Admin panel (tugmalar bilan) ----------------
ADMIN_KB = kb(
    [("📊 Statistika", "a:stats"), ("👥 Foydalanuvchilar", "a:users")],
    [("💳 To'lovlar", "a:pays"), ("📣 Xabar yuborish", "a:cast")],
    [("🔎 ID bo'yicha qidirish", "a:find"), ("📩 Murojaatlar", "a:tickets")],
    [("📢 Majburiy obuna", "a:fsub"), ("📝 Ofertani tahrirlash", "a:oferta")],
    [("⚙️ Sozlamalar", "a:set")]
)

SETTINGS_KB = kb(
    [("🎁 Bepul limit", "as:free"), ("📦 Paketlar", "as:packs")],
    [("💳 Karta", "as:card"), ("🧾 Cheklar kanali", "as:paychat")],
    [("🚀 Yuborish tezligi", "as:castrpm"), ("➕ Balans berish", "as:give")],
    [("🚫 Bloklash", "as:ban"), ("✅ Blokdan ochish", "as:unban")],
    [("⬅️ Orqaga", "admin")]
)

CANCEL_ADMIN_KB = kb([("❌ Bekor qilish", "a:cancel")])


async def show_cast_preview(bot: Bot, uid: int, draft: dict):
    rpm = get_cast_rpm()
    kind = draft.get("kind", "text")
    text = draft.get("text") or ""
    markup = build_cast_markup(draft)

    if kind == "photo":
        await bot.send_photo(uid, draft["file_id"], caption=text or None, reply_markup=markup)
    elif kind == "document":
        await bot.send_document(uid, draft["file_id"], caption=text or None, reply_markup=markup)
    else:
        await bot.send_message(uid, text or "(bo'sh matn)", reply_markup=markup, parse_mode=None)

    ctrl = kb(
        [("🔗 Inline tugma qo'shish", "cast:add_btn"), ("🗑 Tugmalarni tozalash", "cast:clr_btn")],
        [("🚀 Yuborishni boshlash", "cast:send"), ("❌ Bekor qilish", "a:cancel")]
    )
    btn_count = sum(len(r) for r in (draft.get("buttons") or []))
    await bot.send_message(
        uid,
        f"📋 <b>Xabar qoralamasi tayyor</b>\n"
        f"Turi: <code>{kind}</code> | Tugmalar: <b>{btn_count} ta</b> | Tezlik: <b>{rpm} ta/min</b>",
        reply_markup=ctrl
    )


def fsub_kb():
    channels = db.execute("SELECT * FROM force_channels ORDER BY id").fetchall()
    rows = []
    kind_icon = {"open": "🌐", "closed": "🔒", "request": "📨"}
    for ch in channels:
        icon = kind_icon.get(ch["kind"], "📢")
        rows.append([(f"{icon} {ch['title']} (🗑 o'chirish)", f"fsub_del:{ch['id']}")])
    rows.append([("➕ Kanal qo'shish", "fsub_add")])
    rows.append([("⬅️ Orqaga", "admin")])
    return kb(*rows)


def fsub_text():
    channels = db.execute("SELECT * FROM force_channels ORDER BY id").fetchall()
    if not channels:
        return "📢 <b>Majburiy obuna kanallari</b>\n\nHozircha kanal qo'shilmagan."
    kind_label = {"open": "Ochiq", "closed": "Yopiq", "request": "Zayafkali"}
    lines = ["📢 <b>Majburiy obuna kanallari</b>\n"]
    for ch in channels:
        lines.append(f"• <b>{html.escape(ch['title'])}</b> ({kind_label.get(ch['kind'], ch['kind'])}) — <code>{ch['chat_id']}</code>")
    lines.append("\nO'chirish uchun kanal tugmasini bosing.")
    return "\n".join(lines)


@router.message(Command("admin"), F.chat.type == "private", F.from_user.id.func(lambda i: i in ADMINS))
async def admin_cmd(m: Message):
    clear_user_flows(m.from_user.id)
    await m.answer("🛠 Admin panel", reply_markup=ADMIN_KB)



def user_card(u):
    status = "Ulangan ✅" if u["session"] else "Ulanmagan"
    ban = "🚫 Bloklangan" if u["banned"] else "✅ Faol"
    return (
        f"👤 <b>{html.escape(u['name'])}</b>\n"
        f"🆔 Bot ID: <code>{u['id']}</code>\n"
        f"📱 Raqam: <code>{html.escape(u['acc_phone'] or '—')}</code>\n"
        f"🪪 Akkaunt ID: <code>{u['acc_id'] or '—'}</code>\n"
        f"🔗 Sessiya: {status}\n"
        f"💳 Balans: <b>{u['credits']}</b> ta\n"
        f"⚙️ Holat: {ban}"
    )


def user_admin_kb(uid: int, banned: int):
    ban_btn = ("✅ Bandan ochish", f"u:unban:{uid}") if banned else ("🚫 Ban qilish", f"u:ban:{uid}")
    return kb(
        [("➕ Balans qo'shish", f"u:add:{uid}"), ("➖ Balans ayirish", f"u:sub:{uid}")],
        [ban_btn, ("✉️ Xabar yuborish", f"u:dm:{uid}")],
        [("⬅️ Admin panel", "admin")]
    )


async def show_dm_preview(bot: Bot, admin_uid: int, draft: dict):
    markup = build_cast_markup(draft)
    ctrl = kb(
        [("🔗 Inline tugma qo'shish", "dm:add_btn")],
        [("🚀 Yuborish", "dm:send"), ("❌ Bekor qilish", "a:cancel")]
    )
    tid = draft["target_id"]
    if draft["kind"] == "photo":
        await bot.send_photo(admin_uid, draft["file_id"], caption=draft.get("text") or "", reply_markup=markup)
    elif draft["kind"] == "document":
        await bot.send_document(admin_uid, draft["file_id"], caption=draft.get("text") or "", reply_markup=markup)
    else:
        await bot.send_message(admin_uid, draft.get("text") or "", reply_markup=markup)
    await bot.send_message(admin_uid, f"👆 <code>{tid}</code> ga yuboriladigan xabar ko'rinishi:", reply_markup=ctrl)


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
        f"Karta tushumi: {v('SELECT SUM(amount) FROM card_orders WHERE status=?', 'approved'):,} so'm\n"
        f"Karta tushumi (24 soat): {v('SELECT SUM(amount) FROM card_orders WHERE status=? AND at>?', 'approved', day):,} so'm\n"
        f"Kutilayotgan zayavkalar: {v('SELECT COUNT(*) FROM card_orders WHERE status=?', 'pending')}".replace(",", " "))


@router.callback_query(F.data.in_({"admin", "a:stats", "a:users", "a:find", "a:tickets", "a:pays", "a:cast", "a:oferta", "a:set", "a:fsub", "a:cancel"}))
async def admin_cb(c: CallbackQuery):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    clear_user_flows(uid, clear_draft=(c.data == "a:cancel"))
    if c.data == "a:cancel":
        task = active_casts.get(uid)
        if task and not task.done():
            task.cancel()
        await c.message.edit_text("Bekor qilindi.", reply_markup=ADMIN_KB)
        return await c.answer()
    if c.data == "admin":
        text, markup = "🛠 Admin panel", ADMIN_KB
    elif c.data == "a:stats":
        text, markup = stats_text(), ADMIN_KB
    elif c.data == "a:find":
        admin_state[uid] = {"mode": "find_user"}
        text, markup = "🔎 Foydalanuvchining <b>botdagi ID</b> raqamini yuboring:", CANCEL_ADMIN_KB
    elif c.data == "a:tickets":
        rows = db.execute("SELECT * FROM tickets ORDER BY id DESC LIMIT 15").fetchall()
        if not rows:
            text, markup = "📩 Murojaatlar yo'q.", ADMIN_KB
        else:
            lines = [f"#{r['id']} | <code>{r['user_id']}</code> | {r['status']} | {html.escape((r['text'] or r['kind'])[:35])}" for r in rows]
            text = "📩 <b>Oxirgi murojaatlar:</b>\n" + "\n".join(lines)
            me = await c.bot.get_me()
            btns = [
                [InlineKeyboardButton(text=f"✉️ #{r['id']} ga javob berish", url=f"https://t.me/{me.username}?start=reply_{r['id']}")]
                for r in rows[:8] if r["status"] == "open"
            ]
            btns.append([InlineKeyboardButton(text="⬅️ Admin panel", callback_data="admin")])
            markup = InlineKeyboardMarkup(inline_keyboard=btns)
    elif c.data == "a:users":
        rows = db.execute("SELECT * FROM users ORDER BY seen DESC LIMIT 15").fetchall()
        text = "👥 Oxirgi faollar:\n" + "\n".join(
            f"<code>{r['id']}</code> {html.escape(r['name'][:20])} | {r['credits']} ta"
            f"{' | 🚫' if r['banned'] else ''}" for r in rows)
        markup = ADMIN_KB
    elif c.data == "a:pays":
        rows = db.execute("SELECT * FROM card_orders ORDER BY at DESC LIMIT 10").fetchall()
        text = "💳 Oxirgi karta zayavkalari:\n" + ("\n".join(
            f"#{r['id']} | <code>{r['user_id']}</code> | {r['credits']} ta | {r['amount']} so'm | {r['status']}"
            for r in rows) or "yo'q")
        markup = ADMIN_KB
    elif c.data == "a:cast":
        admin_state[uid] = {"mode": "cast_media"}
        rpm = get_cast_rpm()
        text = (
            "📣 <b>Xabar yuborish</b>\n\n"
            "Matn yuboring yoki <b>rasm/fayl (ixtiyoriy izoh bilan)</b> yuboring.\n"
            f"Hozirgi tezlik: <b>{rpm} ta/min</b> (Sozlamalar → Yuborish tezligi)."
        )
        markup = kb([("⚙️ Tezlikni sozlash", "as:castrpm"), ("❌ Bekor qilish", "a:cancel")])
    elif c.data == "a:oferta":
        admin_state[uid] = {"mode": "oferta"}
        text, markup = "Yangi oferta matnini yuboring.", CANCEL_ADMIN_KB
    elif c.data == "a:fsub":
        text, markup = fsub_text(), fsub_kb()
    else:
        text = (f"⚙️ <b>Sozlamalar</b>\n"
                f"Bepul limit: <b>{setting('free')}</b>\n"
                f"Paketlar: <code>{setting('packs')}</code>\n"
                f"Karta: <code>{html.escape(setting('card'))}</code>\n"
                f"Cheklar kanali: <code>{setting('pay_chat') or 'adminlarga (shaxsiy)'}</code>\n"
                f"Yuborish tezligi: <b>{get_cast_rpm()} ta/min</b>\n\n"
                "O'zgartirish uchun kerakli tugmani bosing:")
        markup = SETTINGS_KB
    await c.message.answer(text, reply_markup=markup)
    await c.answer()


@router.callback_query(F.data.startswith("u:"))
async def user_manage_cb(c: CallbackQuery):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    _, action, tid_str = c.data.split(":", 2)
    tid = int(tid_str)
    u = one("SELECT * FROM users WHERE id=?", tid)
    if not u:
        return await c.answer("Foydalanuvchi topilmadi.", show_alert=True)
    if action in ("add", "sub"):
        admin_state[uid] = {"mode": "u_bal", "target_id": tid, "sign": 1 if action == "add" else -1}
        word = "qo'shish" if action == "add" else "ayirish"
        await c.message.answer(f"<code>{tid}</code> balansidan {word} uchun miqdorni yuboring:", reply_markup=CANCEL_ADMIN_KB)
    elif action in ("ban", "unban"):
        new_ban = 1 if action == "ban" else 0
        q("UPDATE users SET banned=? WHERE id=?", new_ban, tid)
        u = one("SELECT * FROM users WHERE id=?", tid)
        await c.message.edit_text(user_card(u), reply_markup=user_admin_kb(tid, u["banned"]))
    elif action == "dm":
        admin_state[uid] = {"mode": "dm_media", "target_id": tid}
        await c.message.answer(
            f"✉️ <code>{tid}</code> ga yuborish uchun matn yoki <b>rasm/fayl (izoh bilan)</b> yuboring:",
            reply_markup=CANCEL_ADMIN_KB
        )
    await c.answer()


@router.callback_query(F.data.startswith("dm:"))
async def dm_actions_cb(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    action = c.data.split(":")[1]
    draft = direct_drafts.get(uid)
    if not draft:
        return await c.answer("Qoralama topilmadi.", show_alert=True)
    if action == "add_btn":
        admin_state[uid] = {"mode": "dm_buttons"}
        await c.message.answer(
            "Inline tugmalarni yuboring:\n<code>Nom | https://havola</code>",
            reply_markup=CANCEL_ADMIN_KB
        )
    elif action == "send":
        tid = draft["target_id"]
        markup = build_cast_markup(draft)
        try:
            if draft["kind"] == "photo":
                await bot.send_photo(tid, draft["file_id"], caption=draft.get("text") or "", reply_markup=markup)
            elif draft["kind"] == "document":
                await bot.send_document(tid, draft["file_id"], caption=draft.get("text") or "", reply_markup=markup)
            else:
                await bot.send_message(tid, draft.get("text") or "", reply_markup=markup)
            await c.message.edit_text(f"✅ Xabar <code>{tid}</code> ga yuborildi.", reply_markup=ADMIN_KB)
        except Exception:
            await c.message.edit_text(f"❌ Xabar <code>{tid}</code> ga yuborilmadi.", reply_markup=ADMIN_KB)
        direct_drafts.pop(uid, None)
    await c.answer()


@router.callback_query(F.data.startswith("cast:"))
async def cast_actions_cb(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    action = c.data.split(":")[1]
    draft = cast_drafts.get(uid)
    if not draft:
        return await c.answer("Qoralama topilmadi.", show_alert=True)

    if action == "add_btn":
        clear_admin_state(uid)
        admin_state[uid] = {"mode": "cast_buttons"}
        await c.message.answer(
            "🔗 Inline tugmalarni kiriting.\n"
            "Har bir qator: <code>Matn | https://t.me/...</code>\n"
            "Bir qatorda bir nechta tugma uchun: <code>Tugma 1 | https://... || Tugma 2 | https://...</code>",
            reply_markup=CANCEL_ADMIN_KB
        )
        return await c.answer()

    if action == "clr_btn":
        draft["buttons"] = []
        await show_cast_preview(bot, uid, draft)
        return await c.answer("Tugmalar tozalandi")

    if action == "send":
        if uid in active_casts and not active_casts[uid].done():
            return await c.answer("Xabar yuborish allaqachon ketmoqda!", show_alert=True)
        clear_admin_state(uid)
        cast_drafts.pop(uid, None)
        task = asyncio.create_task(run_broadcast(bot, uid, draft))
        active_casts[uid] = task
        task.add_done_callback(lambda _: active_casts.pop(uid, None))
        await c.message.answer("🚀 Xabar yuborish navbatga qo'yildi...")
        return await c.answer()


async def run_broadcast(bot: Bot, admin_uid: int, draft: dict):
    rpm = get_cast_rpm()
    delay = 60.0 / rpm
    markup = build_cast_markup(draft)
    kind = draft.get("kind", "text")
    text = draft.get("text") or ""
    file_id = draft.get("file_id")

    user_ids = [r["id"] for r in db.execute("SELECT id FROM users WHERE banned=0 ORDER BY id").fetchall()]
    total = len(user_ids)
    sent = 0
    failed = 0
    status_msg = await bot.send_message(
        admin_uid,
        f"📣 Yuborish boshlandi: 0 / {total} (tezlik: {rpm} ta/min)"
    )

    try:
        for idx, uid in enumerate(user_ids, start=1):
            while True:
                try:
                    if kind == "photo":
                        await bot.send_photo(uid, file_id, caption=text or None, reply_markup=markup)
                    elif kind == "document":
                        await bot.send_document(uid, file_id, caption=text or None, reply_markup=markup)
                    else:
                        await bot.send_message(uid, text, reply_markup=markup, parse_mode=None)
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except Exception:
                    failed += 1
                    break

            if idx % 50 == 0 or idx == total:
                try:
                    await status_msg.edit_text(
                        f"📣 Yuborilmoqda: {idx} / {total}\n"
                        f"✅ Yetdi: {sent} | ❌ Xato: {failed}"
                    )
                except Exception:
                    pass

            if idx < total:
                await asyncio.sleep(delay)

        await status_msg.edit_text(
            f"✅ Yuborish yakunlandi!\n"
            f"Jami: {total} | ✅ Yetdi: {sent} | ❌ Xato: {failed}"
        )
    except asyncio.CancelledError:
        await status_msg.edit_text(
            f"🛑 Yuborish to'xtatildi.\n"
            f"✅ Yetdi: {sent} | ❌ Xato: {failed}"
        )


@router.callback_query(F.data.startswith("as:"))
async def admin_setting_btn(c: CallbackQuery):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    key = c.data.split(":")[1]
    prompts = {
        "free": "🎁 Yangi foydalanuvchilar uchun bepul yuklash sonini yuboring (masalan: <code>3</code>):",
        "packs": "📦 Paketlarni <code>soni:so'm</code> ko'rinishida yuboring (masalan: <code>10:10000,50:40000</code>):",
        "card": "💳 Karta raqami va ism-familiyani yuboring (masalan: <code>8600 1234 5678 9012 (Ali Valiyev)</code>):",
        "paychat": "🧾 Cheklar tushadigan kanal ID si (<code>-100...</code>) yoki <code>@username</code> yuboring.\n"
                   "Adminlarga shaxsiy borishi uchun <code>0</code> yuboring.",
        "castrpm": "🚀 Daqiqasiga nechta odamga yuborilsin? (<code>10</code> dan <code>1500</code> gacha, masalan: <code>120</code>):",
        "give": "➕ Foydalanuvchi ID si va qo'shiladigan miqdorni yuboring (masalan: <code>123456789 10</code>):",
        "ban": "🚫 Bloklanadigan foydalanuvchi ID sini yuboring:",
        "unban": "✅ Blokdan ochiladigan foydalanuvchi ID sini yuboring:",
    }
    clear_user_flows(uid)
    admin_state[uid] = {"mode": f"set:{key}"}
    await c.message.answer(prompts[key], reply_markup=CANCEL_ADMIN_KB)
    await c.answer()


@router.callback_query(F.data == "fsub_add")
async def fsub_add_cb(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    clear_user_flows(c.from_user.id)
    await c.message.answer(
        "Qanday kanal qo'shmoqchisiz? Turini tanlang:",
        reply_markup=kb(
            [("🌐 Ochiq kanal (@username)", "fsub_kind:open")],
            [("🔒 Yopiq kanal (invite havola)", "fsub_kind:closed")],
            [("📨 Zayafkali kanal (so'rov bilan)", "fsub_kind:request")],
            [("❌ Bekor qilish", "a:cancel")]
        )
    )
    await c.answer()


@router.callback_query(F.data.startswith("fsub_kind:"))
async def fsub_kind_cb(c: CallbackQuery):
    uid = c.from_user.id
    if uid not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    kind = c.data.split(":")[1]
    clear_user_flows(uid)
    admin_state[uid] = {"mode": "fsub_add", "kind": kind}
    if kind == "open":
        text = "🌐 Ochiq kanal <code>@username</code> yoki ID sini yuboring (bot kanalda admin bo'lsin):"
    elif kind == "closed":
        text = ("🔒 Yopiq kanal ID si va taklif havolasini yuboring.\n"
                "Format: <code>-1001234567890 https://t.me/+abcdef</code>\n"
                "(Bot kanalda admin bo'lishi shart.)")
    else:
        text = ("📨 Zayafkali kanal ID si va so'rov havolasini yuboring.\n"
                "Format: <code>-1001234567890 https://t.me/+abcdef</code>\n"
                "(Bot kanalda admin bo'lishi va zayafkalarni ko'rish huquqiga ega bo'lishi shart.)")
    await c.message.answer(text, reply_markup=CANCEL_ADMIN_KB)
    await c.answer()


@router.callback_query(F.data.startswith("fsub_del:"))
async def fsub_del_cb(c: CallbackQuery):
    if c.from_user.id not in ADMINS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    cid = int(c.data.split(":")[1])
    q("DELETE FROM force_channels WHERE id=?", cid)
    await c.message.edit_text(fsub_text(), reply_markup=fsub_kb())
    await c.answer("O'chirildi ✅")


@router.message(Command("setfree", "setpacks", "setcard", "setpaychat", "setcastrpm", "give", "ban", "unban", "cancel"),
                F.chat.type == "private",
                F.from_user.id.func(lambda i: i in ADMINS))
async def admin_commands(m: Message):
    parts = m.text.split(maxsplit=1)
    cmd = parts[0][1:].split("@")[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    args = rest.split()
    try:
        if cmd == "cancel":
            clear_user_flows(m.from_user.id, clear_draft=True)
        elif cmd == "setfree":
            set_setting("free", max(0, int(args[0])))
        elif cmd == "setpacks":
            parse_packs(args[0])
            set_setting("packs", args[0])
        elif cmd == "setcard":
            if not rest:
                raise ValueError("karta bo'sh")
            set_setting("card", rest)
        elif cmd == "setpaychat":
            set_setting("pay_chat", "" if rest == "0" else rest)
        elif cmd == "setcastrpm":
            rpm = max(10, min(1500, int(args[0])))
            set_setting("cast_rpm", rpm)
        elif cmd == "give":
            if not q("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?",
                     int(args[1]), int(args[0])).rowcount:
                return await m.answer("Foydalanuvchi topilmadi.")
        elif cmd in ("ban", "unban"):
            if not q("UPDATE users SET banned=? WHERE id=?", int(cmd == "ban"), int(args[0])).rowcount:
                return await m.answer("Foydalanuvchi topilmadi.")
        await m.answer("✅ Bajarildi")
    except (IndexError, ValueError):
        await m.answer("Format noto'g'ri. Admin panel → Sozlamalar.")


# ---------------- Matnlar: parol, admin holat, broadcast, oferta, havola ----------------
@router.message(F.chat.type == "private", F.text)
async def on_text(m: Message, bot: Bot):
    u = ensure_user(m.from_user)
    uid = u["id"]
    raw_text = m.text.strip()
    if raw_text == "/cancel":
        clear_user_flows(uid, clear_draft=True)
        return await m.answer("Bekor qilindi.", reply_markup=menu(uid))

    future = pending_text.get(uid)
    if future and not future.done():
        future.set_result(m.text)
        return await m.delete()

    if uid in ADMINS and uid in admin_state:
        st = admin_state.pop(uid)
        mode = st.get("mode")
        try:
            if mode == "set:free":
                set_setting("free", max(0, int(raw_text)))
                return await m.answer("✅ Bepul limit yangilandi.", reply_markup=SETTINGS_KB)
            if mode == "set:packs":
                parse_packs(raw_text)
                set_setting("packs", raw_text)
                return await m.answer("✅ Paketlar yangilandi.", reply_markup=SETTINGS_KB)
            if mode == "set:card":
                set_setting("card", raw_text)
                return await m.answer("✅ Karta ma'lumotlari yangilandi.", reply_markup=SETTINGS_KB)
            if mode == "set:paychat":
                set_setting("pay_chat", "" if raw_text == "0" else raw_text)
                return await m.answer("✅ Cheklar kanali yangilandi.", reply_markup=SETTINGS_KB)
            if mode == "set:castrpm":
                rpm = max(10, min(1500, int(raw_text)))
                set_setting("cast_rpm", rpm)
                return await m.answer(f"✅ Yuborish tezligi yangilandi: <b>{rpm} ta/min</b>.", reply_markup=SETTINGS_KB)
            if mode == "set:give":
                tid, amount_c = map(int, raw_text.split())
                if not q("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?", amount_c, tid).rowcount:
                    return await m.answer("Foydalanuvchi topilmadi.", reply_markup=SETTINGS_KB)
                return await m.answer(f"✅ {tid} balansiga {amount_c} ta yuklash qo'shildi.", reply_markup=SETTINGS_KB)
            if mode in ("set:ban", "set:unban"):
                tid = int(raw_text)
                if not q("UPDATE users SET banned=? WHERE id=?", int(mode == "set:ban"), tid).rowcount:
                    return await m.answer("Foydalanuvchi topilmadi.", reply_markup=SETTINGS_KB)
                msg_b = "bloklandi" if mode == "set:ban" else "blokdan ochildi"
                return await m.answer(f"✅ {tid} {msg_b}.", reply_markup=SETTINGS_KB)
            if mode == "fsub_add":
                kind = st["kind"]
                parts_txt = raw_text.split(maxsplit=1)
                chat_ref = parts_txt[0]
                invite_link = parts_txt[1].strip() if len(parts_txt) > 1 else ""
                chat_id_arg = int(chat_ref) if chat_ref.lstrip("-").isdigit() else chat_ref
                try:
                    chat = await bot.get_chat(chat_id_arg)
                    title = chat.title or str(chat.id)
                    cid_store = str(chat.id)
                    if not invite_link:
                        if chat.username:
                            invite_link = f"https://t.me/{chat.username}"
                        else:
                            invite_link = await bot.export_chat_invite_link(chat.id)
                except Exception as e:
                    log.warning("kanal olishda xato: %s", e)
                    if not invite_link:
                        return await m.answer(
                            "❌ Kanalni topib bo'lmadi. Bot kanalda admin ekanini tekshiring "
                            "yoki <code>-100... https://t.me/+havola</code> ko'rinishida yuboring.",
                            reply_markup=fsub_kb()
                        )
                    title = str(chat_ref)
                    cid_store = str(chat_ref)
                q("INSERT OR REPLACE INTO force_channels(chat_id, title, link, kind) VALUES(?,?,?,?)",
                  cid_store, title, invite_link, kind)
                return await m.answer(f"✅ Kanal qo'shildi: <b>{html.escape(title)}</b>", reply_markup=fsub_kb())
            if mode == "find_user":
                tid = int(raw_text)
                target_u = one("SELECT * FROM users WHERE id=?", tid)
                if not target_u:
                    return await m.answer("Foydalanuvchi topilmadi.", reply_markup=ADMIN_KB)
                return await m.answer(user_card(target_u), reply_markup=user_admin_kb(tid, target_u["banned"]))
            if mode == "u_bal":
                tid, sign = st["target_id"], st["sign"]
                amt = abs(int(raw_text)) * sign
                q("UPDATE users SET credits=MAX(0,credits+?) WHERE id=?", amt, tid)
                target_u = one("SELECT * FROM users WHERE id=?", tid)
                return await m.answer(user_card(target_u), reply_markup=user_admin_kb(tid, target_u["banned"]))
            if mode == "ticket_reply":
                tid, target_uid = st["ticket_id"], st["user_id"]
                q("UPDATE tickets SET status='answered', reply_text=? WHERE id=?", m.text, tid)
                await bot.send_message(target_uid, f"📩 <b>Murojaat #{tid} bo'yicha javob:</b>\n\n{html.escape(m.text)}")
                return await m.answer(f"✅ Murojaat #{tid} ga javob yuborildi.", reply_markup=ADMIN_KB)
            if mode == "dm_media":
                draft = {"target_id": st["target_id"], "kind": "text", "file_id": None, "text": m.text, "buttons": []}
                direct_drafts[uid] = draft
                return await show_dm_preview(bot, uid, draft)
            if mode == "dm_buttons":
                markup = parse_broadcast_buttons(m.text)
                draft = direct_drafts.get(uid)
                if not draft:
                    return await m.answer("Qoralama topilmadi.", reply_markup=ADMIN_KB)
                draft["buttons"] = [[{"text": b.text, "url": b.url} for b in row] for row in markup.inline_keyboard]
                return await show_dm_preview(bot, uid, draft)
            if mode == "oferta":
                (BASE / "oferta.txt").write_text(m.text, encoding="utf-8")
                return await m.answer("✅ Oferta yangilandi. Endi foydalanuvchilardan yangi ofertani qabul qilish so'raladi.")
            if mode == "cast_media":
                draft = {"kind": "text", "file_id": None, "text": m.text, "buttons": []}
                cast_drafts[uid] = draft
                return await show_cast_preview(bot, uid, draft)
            if mode == "cast_buttons":
                markup = parse_broadcast_buttons(m.text)
                draft = cast_drafts.get(uid)
                if not draft:
                    return await m.answer("Qoralama topilmadi, qaytadan boshlang.", reply_markup=ADMIN_KB)
                draft["buttons"] = [
                    [{"text": b.text, "url": b.url} for b in row]
                    for row in markup.inline_keyboard
                ]
                return await show_cast_preview(bot, uid, draft)
        except Exception:
            return await m.answer("❌ Format noto'g'ri, qaytadan urining.", reply_markup=ADMIN_KB)

    ust = user_state.get(uid)
    if ust and ust.get("mode") == "support":
        user_state.pop(uid, None)
        cur = q("INSERT INTO tickets(user_id, kind, file_id, text, status, at) VALUES(?, 'text', NULL, ?, 'open', ?)",
                uid, m.text, int(time.time()))
        await send_ticket_to_staff(bot, cur.lastrowid, u, "text", None, m.text)
        return await m.answer(f"✅ Murojaatingiz (#{cur.lastrowid}) qabul qilindi. Tez orada shu yerda javob beramiz.", reply_markup=menu(uid))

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
        return await m.answer("Balans tugagan.", reply_markup=kb([("💳 Sotib olish", "buy")]))
    busy.add(uid)
    success = False
    status = None
    try:
        status = await m.answer("⏳ Navbatda...")
        async with slots:
            await save_post(uid, session, *link, raw_text, status)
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
    router.message.middleware(require_access)
    router.callback_query.middleware(require_access)
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
