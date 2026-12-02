# -*- coding: utf-8 -*-
"""
MASTER MAFIA - Telegram mafia bot (faqat guruhda o'ynaladi)

O'rnatish:
    pip install "aiogram>=3.13" asyncpg
Ishga tushirish:
    export BOT_TOKEN="123:ABC"
    export ADMIN_IDS="123456789"        # vergul bilan bir nechta bo'lishi mumkin
    export DATABASE_URL="postgresql://user:pass@ep-xxx.neon.tech/neondb"   # Neon
    python master_mafia_bot.py

MUHIM: botga guruhda "Xabarlarni o'chirish" huquqini bering (buyruqlar o'chiriladi).

Buyruqlar:
    /game        - guruhda ro'yxatdan o'tishni ochadi
    /startgame   - o'yinni boshlaydi (kamida 4 o'yinchi)
    /stopgame    - o'yinni to'xtatadi (guruh admini)
    /pul x       - reply qilib pul yuborish   (izoh bilan: /pul 50 Nima gap)
    /olmos x     - reply qilib olmos yuborish
    /para        - reply qilib juft bo'lish taklifi yuborish
    /mypara      - o'z juftingizni ko'rish
    /unpara      - juftdan ajralish
    @bot xabar @username - (inline) sirli xabar; @username yozilmasa juftingizga ketadi
    /profile     - profil: balans va juftingiz balansi
    /admin       - admin panel (shaxsiy chatda)
"""
import asyncio
import html
import logging
import os
import random
import re
from collections import Counter
from dataclasses import dataclass

import asyncpg
from aiohttp import ClientSession, web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQuery, InlineQueryResultArticle, InlineQueryResultsButton,
                           InputTextMessageContent, Message)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("master_mafia")

TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
MIN_PLAYERS = 4
NIGHT_T, DAY_T, VOTE_T = 60, 45, 45

bot: Bot = None  # main() ichida yaratiladi
BOT_USERNAME = ""
router = Router()
GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}

# ------------------------------------------------- DB (Neon Postgres)
pool = None       # asyncpg pool, init_db() ichida yaratiladi
SETTINGS = {}     # sozlamalar xotirada (premium emoji, rasm/gif) - tez o'qish uchun


async def init_db():
    global pool
    url = os.getenv("DATABASE_URL", "")
    if not url:
        raise SystemExit("DATABASE_URL o'rnatilmagan (Neon connection string)")
    # Neon: SSL majburiy; so'rov parametrlarini olib tashlab, ssl ni o'zimiz beramiz
    pool = await asyncpg.create_pool(url.split("?")[0], ssl="require", min_size=1, max_size=5,
                                     statement_cache_size=0)
    async with pool.acquire() as c:
        await c.execute("""
            CREATE TABLE IF NOT EXISTS users(id BIGINT PRIMARY KEY, name TEXT,
                money BIGINT DEFAULT 0, diamonds BIGINT DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
            ALTER TABLE users ADD COLUMN IF NOT EXISTS partner BIGINT;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS pair_at TIMESTAMPTZ;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT;
            CREATE TABLE IF NOT EXISTS secrets(id BIGSERIAL PRIMARY KEY, frm BIGINT, "to" BIGINT,
                text TEXT, created TIMESTAMPTZ DEFAULT NOW());
            CREATE UNIQUE INDEX IF NOT EXISTS secrets_uq ON secrets(frm,"to",text);
        """)
        for r in await c.fetch("SELECT k, v FROM settings"):
            SETTINGS[r["k"]] = r["v"]


async def touch(u):
    await pool.execute(
        "INSERT INTO users(id,name,username) VALUES($1,$2,$3) "
        "ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, username=EXCLUDED.username",
        u.id, u.full_name, u.username)


async def ensure_user(uid, name):
    await pool.execute("INSERT INTO users(id,name) VALUES($1,$2) ON CONFLICT (id) DO NOTHING", uid, name)


async def bal(uid):
    r = await pool.fetchrow("SELECT money, diamonds FROM users WHERE id=$1", uid)
    return (r["money"], r["diamonds"]) if r else (0, 0)


async def add_bal(uid, col, n):  # col faqat "money" yoki "diamonds"
    await pool.execute(f"UPDATE users SET {col}={col}+$1 WHERE id=$2", n, uid)


async def move(frm, to, col, amount):
    """Bir tranzaksiyada o'tkazma. Mablag' yetmasa False."""
    async with pool.acquire() as c:
        async with c.transaction():
            ok = await c.fetchval(
                f"UPDATE users SET {col}={col}-$1 WHERE id=$2 AND {col}>=$1 RETURNING id", amount, frm)
            if ok is None:
                return False
            await c.execute(f"UPDATE users SET {col}={col}+$1 WHERE id=$2", amount, to)
            return True


# ---- para (juftlik)
async def get_partner(uid):
    return await pool.fetchrow(
        "SELECT u.partner AS pid, p.name AS pname, p.money AS money, p.diamonds AS diamonds, "
        "(NOW()::date - u.pair_at::date) AS days "
        "FROM users u JOIN users p ON p.id=u.partner WHERE u.id=$1", uid)


async def has_partner(uid):
    return bool(await pool.fetchval("SELECT partner FROM users WHERE id=$1", uid))


async def uname(uid):
    return await pool.fetchval("SELECT name FROM users WHERE id=$1", uid) or str(uid)


async def make_pair(a, b):
    async with pool.acquire() as c:
        async with c.transaction():
            rows = await c.fetch("SELECT id, partner FROM users WHERE id IN ($1,$2) FOR UPDATE", a, b)
            if len(rows) < 2 or any(r["partner"] for r in rows):
                return False
            await c.execute("UPDATE users SET partner=$2, pair_at=NOW() WHERE id=$1", a, b)
            await c.execute("UPDATE users SET partner=$2, pair_at=NOW() WHERE id=$1", b, a)
            return True


async def break_pair(uid):
    async with pool.acquire() as c:
        async with c.transaction():
            pid = await c.fetchval("SELECT partner FROM users WHERE id=$1 FOR UPDATE", uid)
            if not pid:
                return None
            await c.execute("UPDATE users SET partner=NULL, pair_at=NULL WHERE id IN ($1,$2)", uid, pid)
            return pid


def get(k, d=None):
    return SETTINGS.get(k, d)


async def put(k, v):
    if v is None:
        SETTINGS.pop(k, None)
        await pool.execute("DELETE FROM settings WHERE k=$1", k)
    else:
        SETTINGS[k] = v
        await pool.execute(
            "INSERT INTO settings(k,v) VALUES($1,$2) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v", k, v)


# ------------------------------------------------------- yordamchilar
def esc(s):
    return html.escape(str(s))


def link(uid, name):
    """Ko'k yozuvdagi nick - bosilsa profilga o'tadi."""
    return f'<a href="tg://user?id={uid}">{esc(name)}</a>'


# Admin panelda premium emoji qo'yish mumkin bo'lgan joylar
EMO = {
    "reg": ("🎮", "Ro'yxat xabari"), "join": ("✅", "Qo'shildingiz xabari"),
    "night": ("🌙", "Tun xabari"), "day": ("☀️", "Kun xabari"),
    "vote": ("🗳", "Ovoz berish xabari"), "dead": ("💀", "O'lim xabari"),
    "win": ("🏆", "G'alaba xabari"), "send": ("🎁", "Pul/olmos yuborish"),
    "money": ("💰", "Mafia puli"), "diamond": ("💎", "Olmos"),
    "heart": ("💌", "Para taklifi xabari"), "pair": ("💝", "Juftlik (/mypara)"),
    "unpair": ("💔", "Ajralish (/unpara)"), "profile": ("👤", "Profil"),
    "secret": ("🔐", "Sirli xabar (/secret)"), "secret_pair": ("💝", "Sirli xabar (juftga)"),
    "btn_secret": ("👁", "Tugma: Xabarni ko'rish"),
    "btn_join": ("✅", "Tugma: Qo'shilish"), "btn_vote": ("🗳", "Tugma: Ovoz berish"),
    "btn_yes": ("✅", "Tugma: HA (para)"), "btn_no": ("❌", "Tugma: YO'Q (para)"),
}


def E(k):
    i = get("emo_" + k)
    f = EMO[k][0]
    return f'<tg-emoji emoji-id="{i}">{f}</tg-emoji>' if i else f


def btn(text, key=None, **kw):
    extra = {}
    if key and get("emo_" + key):
        extra["icon_custom_emoji_id"] = get("emo_" + key)  # premium emoji tugmada
    return InlineKeyboardButton(text=text, **kw, **extra)


async def say(chat, text, kind=None, **kw):
    """Xabar yuboradi. kind='night'/'day' bo'lsa admin qo'ygan rasm/gif bilan."""
    m = get("media_" + kind) if kind else None
    try:
        if m:
            t, fid = m.split(":", 1)
            if t == "photo":
                return await bot.send_photo(chat, fid, caption=text, **kw)
            return await bot.send_animation(chat, fid, caption=text, **kw)
        return await bot.send_message(chat, text, **kw)
    except Exception as e:
        log.warning("say failed: %s", e)


async def dm(uid, text, **kw):
    try:
        return await bot.send_message(uid, text, **kw)
    except Exception as e:
        log.info("DM failed %s: %s", uid, e)


# ---------------------------------------- guruhdagi BARCHA buyruqlarni o'chirish
class DeleteCommands(BaseMiddleware):
    """Guruhda yozilgan har qanday /buyruq xabari (handler ishlagach) o'chiriladi."""

    async def __call__(self, handler, event, data):
        try:
            return await handler(event, data)
        finally:
            try:
                txt = event.text or ""
                if event.chat.type in GROUPS and txt.startswith("/"):
                    first = txt.split()[0]
                    target = first.split("@", 1)[1].lower() if "@" in first else ""
                    if not target or target == BOT_USERNAME.lower():
                        await event.delete()
            except Exception as e:
                log.info("delete command failed: %s", e)


router.message.outer_middleware(DeleteCommands())

class AutoTouch(BaseMiddleware):
    """Guruhda yozgan odamning ism/username'i bazaga yoziladi (inline sirli xabar uchun)."""
    seen = {}

    async def __call__(self, handler, event, data):
        u = event.from_user
        if u and not u.is_bot and event.chat.type in GROUPS:
            key = (u.full_name, u.username)
            if self.seen.get(u.id) != key:
                self.seen[u.id] = key
                try:
                    await touch(u)
                except Exception as e:
                    log.info("autotouch failed: %s", e)
        return await handler(event, data)


router.message.outer_middleware(AutoTouch())

# ------------------------------------------------------------ 60 ta rol
# (nom, jamoa, harakat, xususiyat)
# jamoa: civil / mafia / solo / neytral
# harakat (kechasi): none / kill / heal / check / seer / block / protect /
#                    watch / track / silence / frame / cover / poison
# xususiyat (passiv): vote2 / tough / jester / kamikaze / revenge / hidden /
#                     count / rich / lucky
# HAR BIR ROLDA kamida bitta qobiliyat (harakat yoki xususiyat) bor.
ROLES = [
    # --- Tinch aholi (30)
    ("Tinch aholi", "civil", "none", "count"), ("Komissar", "civil", "seer", ""),
    ("Shifokor", "civil", "heal", ""), ("Tansoqchi", "civil", "protect", ""),
    ("Hamshira", "civil", "heal", "lucky"), ("Serjant", "civil", "check", "tough"),
    ("Detektiv", "civil", "track", ""), ("Jurnalist", "civil", "watch", ""),
    ("Folbin", "civil", "check", "hidden"), ("Mer", "civil", "none", "vote2"),
    ("Sudya", "civil", "silence", ""), ("Prokuror", "civil", "check", ""),
    ("Snayper", "civil", "kill", ""), ("Ovchi", "civil", "kill", "tough"),
    ("Politsiyachi", "civil", "block", ""), ("Qo'riqchi", "civil", "protect", ""),
    ("Duradgor", "civil", "none", "tough"), ("O'qituvchi", "civil", "check", "count"),
    ("Haydovchi", "civil", "none", "lucky"), ("Oshpaz", "civil", "heal", ""),
    ("Dehqon", "civil", "none", "rich"), ("Quruvchi", "civil", "protect", "lucky"),
    ("Vrach", "civil", "heal", ""), ("Botir", "civil", "none", "tough"),
    ("Musiqachi", "civil", "none", "hidden"), ("Kuzatuvchi", "civil", "watch", ""),
    ("Ruhoniy", "civil", "heal", "hidden"), ("Askar", "civil", "none", "revenge"),
    ("Tilanchi", "civil", "track", ""), ("Bola", "civil", "none", "hidden"),
    # --- Mafiya (14)
    ("Don", "mafia", "kill", "hidden"), ("Mafiya", "mafia", "kill", ""),
    ("Advokat", "mafia", "cover", ""), ("Shantajchi", "mafia", "silence", ""),
    ("Qaroqchi", "mafia", "kill", "lucky"), ("Zaharlovchi", "mafia", "poison", ""),
    ("O'g'ri", "mafia", "block", ""), ("Josus", "mafia", "check", ""),
    ("Bombachi", "mafia", "kill", "revenge"), ("O'ng qo'l", "mafia", "kill", "tough"),
    ("Firibgar", "mafia", "frame", ""), ("Usta", "mafia", "seer", ""),
    ("Sotqin", "mafia", "watch", ""), ("Yollanma qotil", "mafia", "kill", "tough"),
    # --- Yolg'iz qotillar va neytrallar (16)
    ("Manyak", "solo", "kill", ""), ("Yolg'iz bo'ri", "solo", "kill", "tough"),
    ("Qasoskor", "solo", "kill", "revenge"), ("Ilon", "solo", "poison", ""),
    ("Hazilkash", "neytral", "none", "jester"), ("Kamikadze", "neytral", "none", "kamikaze"),
    ("Sehrgar", "neytral", "block", ""), ("Sirli odam", "neytral", "none", "hidden"),
    ("Daydi", "neytral", "watch", ""), ("Voris", "neytral", "none", "lucky"),
    ("Savdogar", "neytral", "none", "rich"), ("Kolleksioner", "neytral", "seer", ""),
    ("Tentak", "neytral", "none", "tough"), ("Aldamchi", "neytral", "frame", ""),
    ("Dori sotuvchi", "neytral", "heal", ""), ("Sayyoh", "neytral", "track", ""),
]
assert len(ROLES) == 60
assert all(r[2] != "none" or r[3] for r in ROLES), "har bir rolda qobiliyat bo'lishi kerak"

# Kuchli qobiliyatlar necha marta ishlatilishi mumkin (qolganlari cheksiz)
LIMIT = {"Snayper": 2, "Ovchi": 1, "Komissar": 3, "Usta": 2, "Kolleksioner": 2}

TEAM_TXT = {
    "civil": "Tinch aholi - mafiyani toping va ovoz bilan haydang.",
    "mafia": "Mafiya - shaharni qo'lga oling, kechasi birga qurbon tanlang.",
    "solo": "Yolg'iz qotil - oxirigacha tirik qoling.",
    "neytral": "Neytral - tirik qolishga harakat qiling.",
}
ACT_TXT = {  # kechasi so'raladigan savol
    "kill": "Kimni o'ldirasiz?", "heal": "Kimni davolaysiz?",
    "check": "Kimning jamoasini tekshirasiz?", "seer": "Kimning rolini aniqlaysiz?",
    "block": "Kimni to'sib qo'yasiz?", "protect": "Kimni himoya qilasiz?",
    "watch": "Kimning uyini kuzatasiz?", "track": "Kimni ta'qib qilasiz?",
    "silence": "Kimni jim qilasiz?", "frame": "Kimni mafiyaga o'xshatasiz?",
    "cover": "Kimni tekshiruvdan yashirasiz?", "poison": "Kimni zaharlaysiz?",
}
ACT_DESC = {  # rol berilganda ko'rsatiladigan tavsif
    "kill": "kechasi bitta odamni o'ldirasiz.",
    "heal": "kechasi bitta odamni o'limdan qutqarasiz (o'zingizni ham).",
    "check": "kechasi bitta odamning jamoasini (mafiya yoki begunoh) bilasiz.",
    "seer": "kechasi bitta odamning aniq rolini bilasiz.",
    "block": "kechasi bitta odamning harakatini to'sasiz.",
    "protect": "kechasi bitta odamni himoya qilasiz: unga hujum bo'lsa, siz uning o'rniga o'lasiz.",
    "watch": "kechasi tanlangan odamning uyiga kimlar kelganini bilasiz.",
    "track": "kechasi tanlangan odam kimning oldiga borganini bilasiz.",
    "silence": "kechasi bitta odamni jim qilasiz - ertasi kuni u ovoz bera olmaydi.",
    "frame": "kechasi bitta odamni mafiyaga o'xshatasiz - tekshiruvda MAFIYA chiqadi.",
    "cover": "kechasi bitta odamni himoya qilasiz - tekshiruvda begunoh chiqadi.",
    "poison": "kechasi bitta odamni zaharlaysiz - u keyingi tunda o'ladi (davolansa omon qoladi).",
}
PASS_TXT = {
    "vote2": "Sizning ovozingiz 2 ta hisoblanadi.",
    "tough": "Birinchi hujumdan omon qolasiz.",
    "jester": "Kunduzi osib qo'yilsangiz - g'alaba sizniki!",
    "kamikaze": "Osib qo'yilsangiz, o'zingiz bilan bir ovoz bergan odamni olib ketasiz.",
    "revenge": "Agar sizni kechasi o'ldirishsa, qotil ham siz bilan birga ketadi.",
    "hidden": "Tekshiruvlarda doim begunoh ko'rinasiz.",
    "count": "Har tong tirik mafiyalar sonini bilasiz.",
    "rich": "G'alaba qilsangiz, qo'shimcha +50 pul olasiz.",
    "lucky": "Kechasi hujumdan 35% ehtimol bilan omon qolasiz.",
}


def pick(team, k, must=()):
    cand = [r for r in ROLES if r[1] == team]
    chosen = [r for r in cand if r[0] in must][:k]
    rest = [r for r in cand if r not in chosen]
    random.shuffle(rest)
    chosen += rest[:max(0, k - len(chosen))]
    while len(chosen) < k:
        chosen.append(random.choice(cand))
    return chosen


def assign(n):
    m = max(1, n // 4)
    solo = 1 if n >= 8 else 0
    neu = 1 if n >= 6 else 0
    civ = n - m - solo - neu
    roles = (pick("mafia", m, ("Don",)) + pick("solo", solo) + pick("neytral", neu)
             + pick("civil", civ, ("Komissar", "Shifokor")))
    random.shuffle(roles)
    return roles


# ------------------------------------------------------------ o'yin holati
@dataclass
class Player:
    uid: int
    name: str
    role: tuple = None
    alive: bool = True
    tough_used: bool = False
    left: int = 99          # qobiliyat necha marta qoldi


class Game:
    def __init__(s, chat_id):
        s.chat_id = chat_id
        s.players = {}
        s.state = "reg"
        s.phase = ""
        s.reg_msg = None
        s.night, s.mvotes, s.votes = {}, {}, {}
        s.act = {}              # uid -> shu tundagi haqiqiy harakat
        s.silenced = set()      # ertaga ovoz bera olmaydiganlar
        s.poisoned = set()      # zaharlanganlar (keyingi tunda o'ladi)
        s.expected, s.done = set(), set()
        s.event = asyncio.Event()
        s.task = None
        s.round = 0
        s.jester = None


GAMES = {}


def alive(g):
    return [p for p in g.players.values() if p.alive]


def reg_text(g, started=False):
    lines = "\n".join(f"{i}. {link(p.uid, p.name)}" for i, p in enumerate(g.players.values(), 1))
    return (f"{E('reg')} <b>Master Mafia - ro'yxatdan o'tish</b>\n\n"
            f"<b>O'yinchilar:</b>\n{lines or '-'}\n\n"
            f"Jami: <b>{len(g.players)}</b> (kamida {MIN_PLAYERS}). "
            + ("O'yin boshlanmoqda..." if started else "Boshlash: /startgame"))


def reg_kb(g):
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Qo'shilish", "btn_join", url=f"https://t.me/{BOT_USERNAME}?start=join_{g.chat_id}")]])


async def resend_reg(g, started=False):
    """Eski ro'yxat xabarini o'chirib, yangisini (eng pastga) yuboradi."""
    try:
        await bot.delete_message(g.chat_id, g.reg_msg)
    except Exception as e:
        log.info("delete reg: %s", e)
    msg = await bot.send_message(g.chat_id, reg_text(g, started),
                                 reply_markup=None if started else reg_kb(g))
    g.reg_msg = msg.message_id


async def refresh_reg(g):
    try:
        await bot.edit_message_text(reg_text(g), chat_id=g.chat_id, message_id=g.reg_msg,
                                    reply_markup=reg_kb(g))
    except Exception as e:
        log.info("refresh_reg: %s", e)


# ------------------------------------------------------------ guruh buyruqlari
# (buyruq xabarlarini DeleteCommands middleware o'zi o'chiradi)
@router.message(Command("game"))
async def cmd_game(m: Message):
    if m.chat.type not in GROUPS:
        return await m.answer("Bu o'yin faqat guruhda o'ynaladi. Meni guruhga qo'shing.")
    g = GAMES.get(m.chat.id)
    if g and g.state != "reg":
        return await m.answer("O'yin allaqachon boshlangan.")
    if g:  # ro'yxat ochiq: eski ro'yxat o'chadi, yangisi yuboriladi
        return await resend_reg(g)
    g = Game(m.chat.id)
    GAMES[m.chat.id] = g
    msg = await m.answer(reg_text(g), reply_markup=reg_kb(g))
    g.reg_msg = msg.message_id


@router.message(Command("startgame"))
async def cmd_startgame(m: Message):
    if m.chat.type not in GROUPS:
        return
    g = GAMES.get(m.chat.id)
    if not g or g.state != "reg":
        return await m.reply("Avval /game bilan ro'yxatni oching.")
    mem = await bot.get_chat_member(m.chat.id, m.from_user.id)
    if m.from_user.id not in g.players and mem.status not in ("administrator", "creator"):
        return await m.reply("Faqat ro'yxatdagi o'yinchi yoki admin boshlay oladi.")
    if len(g.players) < MIN_PLAYERS:
        return await m.reply(f"Kamida {MIN_PLAYERS} ta o'yinchi kerak. Hozir: {len(g.players)}.")
    g.state = "play"
    g.task = asyncio.create_task(run(g))


@router.message(Command("stopgame"))
async def cmd_stop(m: Message):
    if m.chat.type not in GROUPS:
        return
    mem = await bot.get_chat_member(m.chat.id, m.from_user.id)
    if mem.status not in ("administrator", "creator"):
        return await m.reply("Faqat guruh admini to'xtata oladi.")
    g = GAMES.pop(m.chat.id, None)
    if g and g.task:
        g.task.cancel()
    await m.answer("O'yin to'xtatildi.")


# ---------------------------------------------------- shaxsiy chat: /start
@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject):
    await touch(m.from_user)
    arg = command.args or ""
    if arg.startswith("join_"):
        try:
            cid = int(arg[5:])
        except ValueError:
            return
        g = GAMES.get(cid)
        if not g or g.state != "reg":
            return await m.answer("Bu o'yin uchun ro'yxat yopilgan yoki mavjud emas.")
        if m.from_user.id in g.players:
            return await m.answer("Siz allaqachon ro'yxatdasiz.")
        g.players[m.from_user.id] = Player(m.from_user.id, m.from_user.full_name)
        await m.answer(f"{E('join')} <b>Siz o'yinga muvaffaqiyatli qo'shildingiz!</b>\n"
                       f"Guruhga qayting va o'yin boshlanishini kuting.")
        return await refresh_reg(g)
    await m.answer(f"<b>Master Mafia</b>\nMenga guruhda /game yozing va o'ynang.\n"
                   f"Profil va balans: /profile\nJuft: /para, /mypara, /unpara\nSirli xabar: istalgan chatda @{BOT_USERNAME} xabar @username")


@router.message(Command("profile"))
async def cmd_profile(m: Message):
    await touch(m.from_user)
    mo, di = await bal(m.from_user.id)
    text = (f"{E('profile')} <b>Profil:</b> {link(m.from_user.id, m.from_user.full_name)}\n"
            f"{E('money')} Mafia puli: <b>{mo}</b>\n{E('diamond')} Olmos: <b>{di}</b>\n\n")
    p = await get_partner(m.from_user.id)
    if p:
        text += (f"{E('pair')} <b>Juftingiz:</b> {link(p['pid'], p['pname'])}\n"
                 f"{E('money')} Mafia puli: <b>{p['money']}</b>\n"
                 f"{E('diamond')} Olmos: <b>{p['diamonds']}</b>\n"
                 f"Birga: <b>{p['days']}</b> kun")
    else:
        text += f"{E('pair')} Juftingiz yo'q. Guruhda kimgadir reply qilib /para yozing."
    await m.reply(text)


# ---------------------------------------------------- pul / olmos yuborish
@router.message(Command("pul", "olmos"), F.chat.type.in_(GROUPS))
async def transfer(m: Message, command: CommandObject):
    col, icon, nom = (("money", "money", "mafia puli") if command.command == "pul"
                      else ("diamonds", "diamond", "olmos"))
    parts = (command.args or "").split(maxsplit=1)
    if not parts or not parts[0].isdigit() or int(parts[0]) <= 0:
        return await m.reply(f"Format: /{command.command} 50 izoh (kimgadir reply qilib)")
    r = m.reply_to_message
    if not r or not r.from_user or r.from_user.is_bot or r.from_user.id == m.from_user.id:
        return await m.reply("Yubormoqchi bo'lgan odamning xabariga reply qiling.")
    amount = int(parts[0])
    await touch(m.from_user)
    await touch(r.from_user)
    if not await move(m.from_user.id, r.from_user.id, col, amount):
        have = (await bal(m.from_user.id))[0 if col == "money" else 1]
        return await m.reply(f"Mablag' yetarli emas. Sizda: {have}")
    # izoh HTML ko'rinishida olinadi - premium emoji/stikerlar saqlanib qoladi
    comment = re.sub(r"^/\w+(?:@\w+)?\s+\d+\s*", "", m.html_text or "").strip()
    text = (f"{E('send')} {link(m.from_user.id, m.from_user.full_name)} → "
            f"{link(r.from_user.id, r.from_user.full_name)}ga "
            f"<b>{amount}</b> ta {E(icon)} {nom} yubordi.")
    if comment:
        text += f"\n<b>Izoh:</b> {comment}"
    await m.answer(text, reply_to_message_id=r.message_id)


# ---------------------------------------------------------- PARA (juftlik)
@router.message(Command("para"), F.chat.type.in_(GROUPS))
async def cmd_para(m: Message):
    r = m.reply_to_message
    if not r or not r.from_user or r.from_user.is_bot or r.from_user.id == m.from_user.id:
        return await m.answer("Taklif yubormoqchi bo'lgan odamning xabariga reply qilib /para yozing.")
    a, b = m.from_user, r.from_user
    await touch(a)
    await touch(b)
    if await has_partner(a.id):
        return await m.answer("Siz allaqachon juftlikdasiz. Avval /unpara qiling.")
    if await has_partner(b.id):
        return await m.answer(f"{link(b.id, b.full_name)} allaqachon juftlikda.")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        btn("HA", "btn_yes", callback_data=f"pr:y:{a.id}:{b.id}"),
        btn("YO'Q", "btn_no", callback_data=f"pr:n:{a.id}:{b.id}"),
    ]])
    await m.answer(f"{E('heart')} Hurmatli {link(b.id, b.full_name)}, "
                   f"{link(a.id, a.full_name)} siz bilan juft bo'lish taklifini bermoqda. "
                   f"Qabul qilasizmi?", reply_markup=kb, reply_to_message_id=r.message_id)


@router.callback_query(F.data.startswith("pr:"))
async def on_pair(c: CallbackQuery):
    _, ans, a, b = c.data.split(":")
    a, b = int(a), int(b)
    if c.from_user.id != b:
        return await c.answer("Bu taklif sizga yuborilmagan.", show_alert=True)
    na, nb = await uname(a), await uname(b)
    if ans == "y":
        if await make_pair(a, b):
            await c.message.edit_text(f"{E('pair')} {link(a, na)} va {link(b, nb)} endi juft!")
        else:
            await c.message.edit_text("Taklif eskirdi: kimdir allaqachon juftlikda.")
    else:
        await c.message.edit_text(f"{link(b, nb)} {link(a, na)} ning taklifini rad etdi.")
    await c.answer()


@router.message(Command("mypara"))
async def cmd_mypara(m: Message):
    await touch(m.from_user)
    p = await get_partner(m.from_user.id)
    if not p:
        return await m.reply("Sizda juft yo'q. Guruhda kimgadir reply qilib /para yozing.")
    await m.reply(f"{link(m.from_user.id, m.from_user.full_name)} va {link(p['pid'], p['pname'])} "
                  f"juft {E('pair')}\nBirga: <b>{p['days']}</b> kun")


@router.message(Command("unpara"))
async def cmd_unpara(m: Message):
    await touch(m.from_user)
    p = await get_partner(m.from_user.id)
    if not p or not await break_pair(m.from_user.id):
        return await m.reply("Sizda juft yo'q.")
    await m.answer(f"{E('unpair')} {link(m.from_user.id, m.from_user.full_name)} va "
                   f"{link(p['pid'], p['pname'])} ajralishdi.")


# ------------------------------------------------------- SIRLI XABAR (inline)
# Ishlatish: istalgan chatda  @botnomi Nima gap @username
# (@username yozilmasa - xabar juftingizga ketadi)
SECRET_MAX = 200  # Telegram alert oynasi 200 belgigacha ko'rsatadi


async def find_user(token):
    """@username yoki raqamli id bo'yicha foydalanuvchini bazadan topadi."""
    if token.startswith("@"):
        return await pool.fetchrow("SELECT id, name FROM users WHERE lower(username)=lower($1)", token[1:])
    if token.isdigit():
        return await pool.fetchrow("SELECT id, name FROM users WHERE id=$1", int(token))
    return None


@router.inline_query()
async def on_inline(q: InlineQuery):
    a = q.from_user
    raw = (q.query or "").strip()

    async def hint(t):
        await q.answer([], cache_time=0, is_personal=True,
                       button=InlineQueryResultsButton(text=t[:64], start_parameter="secret"))

    if not raw:
        return await hint("Yozing: xabar @username")
    await touch(a)
    parts = raw.rsplit(None, 1)
    rcv = None
    text = raw
    if len(parts) == 2 and (parts[1].startswith("@") or (parts[1].isdigit() and len(parts[1]) >= 6)):
        rcv, text = await find_user(parts[1]), parts[0].strip()
        if not rcv:
            return await hint("Topilmadi: u botga /start bosishi kerak")
    elif raw.startswith("@") and len(parts) == 1:
        return await hint("Avval xabarni yozing, keyin @username")
    else:
        p = await get_partner(a.id)
        if not p:
            return await hint("Oxirida @username yozing yoki /para qiling")
        rcv = {"id": p["pid"], "name": p["pname"]}
    if rcv["id"] == a.id:
        return await hint("O'zingizga yubora olmaysiz")
    if len(text) > SECRET_MAX:
        return await hint(f"Xabar {SECRET_MAX} belgidan oshmasin")
    sid = await pool.fetchval(
        'INSERT INTO secrets(frm,"to",text) VALUES($1,$2,$3) '
        'ON CONFLICT (frm,"to",text) DO UPDATE SET created=NOW() RETURNING id',
        a.id, rcv["id"], text)
    pr = await get_partner(a.id)
    if pr and pr["pid"] == rcv["id"]:
        msg = (f"{E('secret_pair')} {link(rcv['id'], rcv['name'])}, sizning juftingiz "
               f"{link(a.id, a.full_name)} sizga <b>sirli xabar</b> yubordi!\n"
               f"Pastdagi tugmani bosib ko'ring.")
    else:
        msg = (f"{E('secret')} {link(rcv['id'], rcv['name'])}, sizga {link(a.id, a.full_name)} "
               f"tomonidan <b>sirli xabar</b> keldi!\nPastdagi tugmani bosib ko'ring.")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        btn("Xabarni ko'rish", "btn_secret", callback_data=f"sc:{sid}")]])
    res = InlineQueryResultArticle(
        id=str(sid), title=f"🔐 Sirli xabar → {rcv['name']}",
        description="Faqat ikkalangiz ko'ra olasiz. Yuborish uchun bosing.",
        input_message_content=InputTextMessageContent(message_text=msg, parse_mode=ParseMode.HTML),
        reply_markup=kb)
    await q.answer([res], cache_time=0, is_personal=True)


@router.callback_query(F.data.startswith("sc:"))
async def on_secret(c: CallbackQuery):
    try:
        sid = int(c.data[3:])
    except ValueError:
        return await c.answer()
    row = await pool.fetchrow('SELECT frm, "to" AS rcv, text FROM secrets WHERE id=$1', sid)
    if not row:
        return await c.answer("Xabar topilmadi.", show_alert=True)
    if c.from_user.id not in (row["frm"], row["rcv"]):
        return await c.answer("Bu sirli xabar sizga mo'ljallanmagan.", show_alert=True)
    await c.answer(row["text"], show_alert=True)


# ---------------------------------------------------------- o'yin sikli
async def run(g: Game):
    try:
        roles = assign(len(g.players))
        for p, r in zip(g.players.values(), roles):
            p.role = r
            p.left = LIMIT.get(r[0], 99)
        comp = Counter(p.role[1] for p in g.players.values())
        plist = "\n".join(f"{i}. {link(p.uid, p.name)}" for i, p in enumerate(g.players.values(), 1))
        try:  # ro'yxat xabaridagi tugma olib tashlanadi
            await bot.edit_message_text(reg_text(g, True), chat_id=g.chat_id,
                                        message_id=g.reg_msg, reply_markup=None)
        except Exception as e:
            log.info("edit reg: %s", e)
        await say(g.chat_id, f"{E('reg')} <b>O'yin boshlandi!</b>\n\n"
                  f"<b>O'yinchilar ({len(g.players)}):</b>\n{plist}\n\n"
                  f"Tinch: {comp['civil']} | Mafiya: {comp['mafia']} | "
                  f"Yolg'iz: {comp['solo']} | Neytral: {comp['neytral']}\n"
                  f"Rollar shaxsiy chatga yuborildi.")
        for p in g.players.values():
            name, team, act, pas = p.role
            text = f"Sizning rolingiz: <b>{name}</b>\n{TEAM_TXT[team]}\n"
            if act != "none":
                lim = LIMIT.get(name)
                text += f"\n<b>Qobiliyat:</b> {ACT_DESC[act]}" + (f" ({lim} marta)" if lim else "")
            if pas:
                text += f"\n<b>Xususiyat:</b> {PASS_TXT[pas]}"
            if team == "mafia":
                if act != "kill":
                    text += "\nAgar jamoadagi barcha qotillar o'lsa, siz ham o'ldirish huquqini olasiz."
                text += "\n\nJamoa: " + ", ".join(esc(x.name) + f" ({x.role[0]})"
                                                  for x in g.players.values() if x.role[1] == "mafia")
            await dm(p.uid, text)
        while True:
            g.round += 1
            if await night(g):
                break
            if await day(g):
                break
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("game crashed")
        await say(g.chat_id, "O'yinda xatolik yuz berdi, o'yin to'xtatildi.")
    finally:
        GAMES.pop(g.chat_id, None)


def targets_kb(g, p, prefix, self_ok, skip=False):
    rows = [[InlineKeyboardButton(text=t.name, callback_data=f"{prefix}:{g.chat_id}:{t.uid}")]
            for t in alive(g) if self_ok or t.uid != p.uid]
    if skip:
        rows.append([InlineKeyboardButton(text="Hech kim", callback_data=f"{prefix}:{g.chat_id}:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def night(g: Game):
    g.phase = "night"
    g.night, g.mvotes, g.done = {}, {}, set()
    g.event.clear()
    # haqiqiy harakatlar: qotil mafiyalar qolmasa, qolgan mafiyalar qotil bo'ladi
    has_killer = any(p.role[2] == "kill" for p in alive(g) if p.role[1] == "mafia")
    g.act = {}
    for p in alive(g):
        a = p.role[2]
        if p.role[1] == "mafia" and not has_killer:
            a = "kill"
        g.act[p.uid] = a
    actors = [p for p in alive(g) if g.act[p.uid] != "none" and p.left > 0]
    g.expected = {p.uid for p in actors}
    await say(g.chat_id, f"{E('night')} <b>{g.round}-tun</b>\nShahar uxlaydi... "
              f"Maxsus rollar harakat qilmoqda ({NIGHT_T} soniya).", "night")
    for p in actors:
        a = g.act[p.uid]
        await dm(p.uid, f"{E('night')} <b>{p.role[0]}</b>: {ACT_TXT[a]}",
                 reply_markup=targets_kb(g, p, "na", a in ("heal", "protect")))
    if actors:
        try:
            await asyncio.wait_for(g.event.wait(), NIGHT_T)
        except asyncio.TimeoutError:
            pass
    else:
        await asyncio.sleep(10)
    g.phase = "resolve"
    await resolve(g)
    return await check_win(g)


@router.callback_query(F.data.startswith("na:"))
async def on_night(c: CallbackQuery):
    _, cid, tid = c.data.split(":")
    g = GAMES.get(int(cid))
    uid, tid = c.from_user.id, int(tid)
    if not g or g.phase != "night" or uid not in g.expected or uid in g.done:
        return await c.answer("Hozir mumkin emas.", show_alert=True)
    p, t = g.players[uid], g.players.get(tid)
    if not p.alive or not t or not t.alive:
        return await c.answer("Noto'g'ri tanlov.", show_alert=True)
    a = g.act[uid]
    if tid == uid and a not in ("heal", "protect"):
        return await c.answer("O'zingizni tanlay olmaysiz.", show_alert=True)
    if p.role[1] == "mafia" and a == "kill":
        g.mvotes[uid] = tid
    else:
        g.night[uid] = tid
    p.left -= 1
    g.done.add(uid)
    await c.message.edit_text(f"Tanlovingiz: {link(t.uid, t.name)}")
    await c.answer()
    if g.done >= g.expected:
        g.event.set()


async def resolve(g: Game):
    P, A = g.players, g.act
    blocked = {t for u, t in g.night.items() if A[u] == "block"}

    # mafiyaning umumiy qurboni
    mafia_kill = None  # (qotil, qurbon)
    votes = [t for u, t in g.mvotes.items() if u not in blocked]
    if votes:
        cnt = Counter(votes)
        top = max(cnt.values())
        tgt = random.choice([k for k, v in cnt.items() if v == top])
        killers = [u for u, x in g.mvotes.items() if x == tgt and u not in blocked]
        mafia_kill = (random.choice(killers), tgt)

    # kim kimning oldiga bordi
    visited = {u: t for u, t in g.night.items() if u not in blocked}
    if mafia_kill:
        visited[mafia_kill[0]] = mafia_kill[1]
    visits = {}
    for u, t in visited.items():
        visits.setdefault(t, []).append(u)

    heal, guard, frame, cover, poison_new = set(), {}, set(), set(), []
    for u, t in visited.items():
        a = A[u]
        if a == "heal":
            heal.add(t)
        elif a == "protect":
            guard[t] = u
        elif a == "frame":
            frame.add(t)
        elif a == "cover":
            cover.add(t)
        elif a == "silence":
            g.silenced.add(t)
        elif a == "poison":
            poison_new.append(t)

    kills = [mafia_kill] if mafia_kill else []
    kills += [(u, t) for u, t in visited.items() if A[u] == "kill" and not (
        P[u].role[1] == "mafia" and u in g.mvotes)]

    dead = set()
    # kechagi zahar: davolanmagan bo'lsa o'ladi
    for u in list(g.poisoned):
        if P[u].alive:
            if u in heal:
                await dm(u, "Sizni davolashdi - zahar ta'sir qilmadi!")
            else:
                dead.add(u)
    g.poisoned.clear()

    for k, t in kills:
        if t in heal:
            continue
        if t in guard:
            dead.add(guard[t])
        elif P[t].role[3] == "lucky" and random.random() < 0.35:
            await dm(t, "Sizga hujum bo'ldi, lekin omadingiz keldi!")
        elif P[t].role[3] == "tough" and not P[t].tough_used:
            P[t].tough_used = True
            await dm(t, "Sizga hujum bo'ldi, lekin omon qoldingiz (bir martalik himoya).")
        else:
            dead.add(t)
            if P[t].role[3] == "revenge":
                dead.add(k)

    # yangi zaharlar
    for t in poison_new:
        if t not in dead and P[t].alive and t not in g.poisoned:
            g.poisoned.add(t)
            await dm(t, "Siz zaharlandingiz! Davolanmasangiz, keyingi tunda o'lasiz.")

    # tekshiruvchilar natijasi
    def appear(t):
        if t in frame:
            return "MAFIYA"
        if t in cover or P[t].role[3] == "hidden":
            return "begunoh"
        return {"mafia": "MAFIYA", "solo": "XAVFLI (yolg'iz)"}.get(P[t].role[1], "begunoh")

    for u, t in visited.items():
        a = A[u]
        if a == "check":
            await dm(u, f"Tekshiruv: {link(t, P[t].name)} - <b>{appear(t)}</b>")
        elif a == "seer":
            await dm(u, f"Aniqlandi: {link(t, P[t].name)} - <b>{P[t].role[0]}</b>")
        elif a == "watch":
            vs = [link(x, P[x].name) for x in visits.get(t, []) if x != u]
            await dm(u, f"{link(t, P[t].name)} uyiga kechasi: "
                     + (", ".join(vs) if vs else "hech kim kelmadi."))
        elif a == "track":
            v = visited.get(t)
            await dm(u, f"{link(t, P[t].name)} kechasi "
                     + (f"{link(v, P[v].name)} ning oldiga bordi." if v else "hech qayerga bormadi."))

    for u in dead:
        P[u].alive = False
    if dead:
        txt = "\n".join(f"{E('dead')} {link(u, P[u].name)} - <b>{P[u].role[0]}</b>" for u in dead)
        await say(g.chat_id, f"Tun o'tdi. Bu tunda o'ldirilganlar:\n{txt}")
    else:
        await say(g.chat_id, "Tun o'tdi. Bu tunda hech kim o'lmadi.")

    n_maf = sum(1 for p in alive(g) if p.role[1] == "mafia")
    for p in alive(g):
        if p.role[3] == "count":
            await dm(p.uid, f"Sezgingiz: shaharda <b>{n_maf}</b> ta mafiya tirik.")


async def day(g: Game):
    g.phase = "day"
    lst = "\n".join(f"• {link(p.uid, p.name)}" for p in alive(g))
    sil = [p for p in alive(g) if p.uid in g.silenced]
    sil_txt = ""
    if sil:
        sil_txt = ("\n\nJim qilingan (ovoz bera olmaydi): "
                   + ", ".join(link(p.uid, p.name) for p in sil))
    await say(g.chat_id, f"{E('day')} <b>{g.round}-kun</b>\nTirik o'yinchilar:\n{lst}{sil_txt}\n\n"
              f"Muhokama: {DAY_T} soniya.", "day")
    await asyncio.sleep(DAY_T)

    g.phase, g.votes = "vote", {}
    voters = [p for p in alive(g) if p.uid not in g.silenced]
    g.expected, g.done = {p.uid for p in voters}, set()
    g.event.clear()
    await say(g.chat_id, f"{E('vote')} <b>Ovoz berish boshlandi!</b> Botga o'ting ({VOTE_T} soniya).",
              reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                  btn("Ovoz berish", "btn_vote", url=f"https://t.me/{BOT_USERNAME}")]]))
    for p in voters:
        await dm(p.uid, f"{E('vote')} Kimni osamiz?", reply_markup=targets_kb(g, p, "vt", False, True))
    for p in sil:
        await dm(p.uid, "Siz jim qilingansiz - bugun ovoz bera olmaysiz.")
    try:
        await asyncio.wait_for(g.event.wait(), VOTE_T)
    except asyncio.TimeoutError:
        pass
    g.phase = "resolve"
    g.silenced = set()

    cnt = Counter()
    for u, t in g.votes.items():
        cnt[t] += 2 if g.players[u].role[3] == "vote2" else 1
    shown = "\n".join(f"{link(t, g.players[t].name) if t else 'Hech kim'}: <b>{n}</b>"
                      for t, n in cnt.most_common())
    if shown:
        await say(g.chat_id, f"<b>Ovozlar soni:</b>\n{shown}")
    if cnt:
        top = max(cnt.values())
        leaders = [k for k, v in cnt.items() if v == top]
        if len(leaders) == 1 and leaders[0] != 0:
            v = g.players[leaders[0]]
            v.alive = False
            await say(g.chat_id, f"{E('dead')} {link(v.uid, v.name)} osildi. U - <b>{v.role[0]}</b>.")
            if v.role[3] == "jester":
                g.jester = v
            elif v.role[3] == "kamikaze":
                vs = [u for u, t in g.votes.items() if t == v.uid and g.players[u].alive]
                if vs:
                    w = g.players[random.choice(vs)]
                    w.alive = False
                    await say(g.chat_id, f"{E('dead')} Kamikadze {link(w.uid, w.name)} ni o'zi bilan "
                              f"olib ketdi. U - <b>{w.role[0]}</b>.")
        else:
            await say(g.chat_id, "Ovozlar bo'linib ketdi - hech kim osilmadi.")
    else:
        await say(g.chat_id, "Hech kim ovoz bermadi - hech kim osilmadi.")
    return await check_win(g)


@router.callback_query(F.data.startswith("vt:"))
async def on_vote(c: CallbackQuery):
    _, cid, tid = c.data.split(":")
    g = GAMES.get(int(cid))
    uid, tid = c.from_user.id, int(tid)
    if not g or g.phase != "vote" or uid not in g.expected or uid in g.done:
        return await c.answer("Hozir mumkin emas.", show_alert=True)
    if tid and (tid not in g.players or not g.players[tid].alive):
        return await c.answer("Noto'g'ri tanlov.", show_alert=True)
    g.votes[uid] = tid
    g.done.add(uid)
    name = link(tid, g.players[tid].name) if tid else "hech kim"
    await c.message.edit_text(f"Ovozingiz: {name}")
    await c.answer()
    voter = g.players[uid]
    w = " (2 ovoz)" if voter.role[3] == "vote2" else ""
    await say(g.chat_id, f"{E('vote')} {link(uid, voter.name)} → {name}{w}")
    if g.done >= g.expected:
        g.event.set()


async def check_win(g: Game):
    al = alive(g)
    maf = [p for p in al if p.role[1] == "mafia"]
    solo = [p for p in al if p.role[1] == "solo"]
    oth = [p for p in al if p.role[1] not in ("mafia", "solo")]
    win = None
    if g.jester:
        win = "jester"
    elif not maf and not solo:
        win = "civil"
    elif solo and len(al) <= 2:
        win = "solo" if not maf else "mafia"
    elif not solo and len(maf) >= len(oth):
        win = "mafia"
    if not win:
        return False
    if win == "jester":
        winners, title = [g.jester], "Hazilkash g'alaba qozondi!"
    elif win == "civil":
        winners = [p for p in al if p.role[1] in ("civil", "neytral")]
        title = "Tinch aholi g'alaba qozondi!"
    elif win == "mafia":
        winners, title = maf, "Mafiya g'alaba qozondi!"
    else:
        winners, title = solo, "Yolg'iz qotil g'alaba qozondi!"
    wid = {p.uid for p in winners}
    roles = "\n".join(f"{'🏆' if p.uid in wid else '▫️'} {link(p.uid, p.name)} - {p.role[0]}"
                      f"{'' if p.alive else ' ' + '💀'}" for p in g.players.values())
    await say(g.chat_id, f"{E('win')} <b>{title}</b>\n\n{roles}\n\n"
              f"G'oliblarga +100 {E('money')}, qatnashganlarga +20 {E('money')}.")
    for p in g.players.values():
        await ensure_user(p.uid, p.name)
        prize = 100 if p.uid in wid else 20
        if p.uid in wid and p.role[3] == "rich":
            prize += 50
        await add_bal(p.uid, "money", prize)
    return True


# ------------------------------------------------------------ ADMIN PANEL
class Adm(StatesGroup):
    emoji = State()
    media = State()


def is_admin(m):
    return m.from_user and m.from_user.id in ADMIN_IDS


def panel_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💎 Premium emoji / stiker", callback_data="adm:emo")],
        [InlineKeyboardButton(text="🌙 Tun rasmi/GIF", callback_data="adm:mk:night"),
         InlineKeyboardButton(text="☀️ Kun rasmi/GIF", callback_data="adm:mk:day")],
        [InlineKeyboardButton(text="📊 Statistika", callback_data="adm:stat")],
    ])


@router.message(Command("admin"), F.chat.type == ChatType.PRIVATE)
async def adm_open(m: Message, state: FSMContext):
    if not is_admin(m):
        return
    await state.clear()
    await m.answer("<b>Admin panel</b>\n\nPul/olmos berish:\n"
                   "/addpul user_id miqdor\n/addolmos user_id miqdor", reply_markup=panel_kb())


@router.message(Command("addpul", "addolmos"), F.chat.type == ChatType.PRIVATE)
async def adm_add(m: Message, command: CommandObject):
    if not is_admin(m):
        return
    try:
        uid, n = (int(x) for x in (command.args or "").split())
    except ValueError:
        return await m.answer(f"Format: /{command.command} user_id miqdor")
    col = "money" if command.command == "addpul" else "diamonds"
    await ensure_user(uid, str(uid))
    await add_bal(uid, col, n)
    await m.answer("Bajarildi.")


@router.callback_query(F.data.startswith("adm:"))
async def adm_cb(c: CallbackQuery, state: FSMContext):
    if c.from_user.id not in ADMIN_IDS:
        return await c.answer("Ruxsat yo'q", show_alert=True)
    parts = c.data.split(":")
    act = parts[1]
    if act == "emo":
        rows = [[InlineKeyboardButton(text=f"{v[0]} {v[1]}", callback_data=f"adm:ek:{k}")]
                for k, v in EMO.items()]
        await c.message.edit_text("Qaysi joyga premium emoji qo'yamiz?",
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    elif act == "ek":
        await state.set_state(Adm.emoji)
        await state.update_data(key=parts[2])
        await c.message.edit_text(f"<b>{EMO[parts[2]][1]}</b>\nPremium emoji yoki premium stiker yuboring.\n"
                                  f"Tozalash uchun: 0")
    elif act == "mk":
        await state.set_state(Adm.media)
        await state.update_data(kind=parts[2])
        await c.message.edit_text("Rasm yoki GIF yuboring. Tozalash uchun: 0")
    elif act == "stat":
        n = await pool.fetchval("SELECT COUNT(*) FROM users")
        pairs = await pool.fetchval("SELECT COUNT(*) FROM users WHERE partner IS NOT NULL") // 2
        await c.message.edit_text(f"Foydalanuvchilar: {n}\nJuftliklar: {pairs}\nFaol o'yinlar: {len(GAMES)}",
                                  reply_markup=panel_kb())
    await c.answer()


@router.message(Adm.emoji)
async def adm_emoji(m: Message, state: FSMContext):
    if not is_admin(m):
        return
    key = (await state.get_data())["key"]
    if m.text and m.text.strip() == "0":
        await put("emo_" + key, None)
        await state.clear()
        return await m.answer("Tozalandi.", reply_markup=panel_kb())
    cid = None
    if m.sticker and m.sticker.custom_emoji_id:
        cid = m.sticker.custom_emoji_id
    for e in (m.entities or []):
        if e.type == "custom_emoji":
            cid = e.custom_emoji_id
            break
    if not cid:
        return await m.answer("Premium emoji topilmadi. Premium emoji yuboring.")
    await put("emo_" + key, cid)
    await state.clear()
    await m.answer(f"Saqlandi: <tg-emoji emoji-id=\"{cid}\">⭐</tg-emoji>", reply_markup=panel_kb())


@router.message(Adm.media)
async def adm_media(m: Message, state: FSMContext):
    if not is_admin(m):
        return
    kind = (await state.get_data())["kind"]
    if m.text and m.text.strip() == "0":
        await put("media_" + kind, None)
    elif m.animation:
        await put("media_" + kind, "animation:" + m.animation.file_id)
    elif m.photo:
        await put("media_" + kind, "photo:" + m.photo[-1].file_id)
    else:
        return await m.answer("Rasm yoki GIF yuboring.")
    await state.clear()
    await m.answer("Saqlandi.", reply_markup=panel_kb())


# ------------------------------------------------------------------ main
async def start_web():
    """Render Web Service port ochiq bo'lishini talab qiladi."""
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Master Mafia ishlayapti"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()


async def self_ping():
    """Render bepul tarifida bot uxlab qolmasligi uchun o'ziga so'rov yuboradi."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    async with ClientSession() as s:
        while True:
            await asyncio.sleep(600)
            try:
                await s.get(url)
            except Exception:
                pass


async def main():
    global bot, BOT_USERNAME
    if not TOKEN:
        raise SystemExit("BOT_TOKEN o'rnatilmagan")
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await init_db()
    BOT_USERNAME = (await bot.get_me()).username
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await start_web()
    asyncio.create_task(self_ping())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
