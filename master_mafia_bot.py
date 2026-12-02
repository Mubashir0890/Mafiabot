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

Buyruqlar:
    /game        - guruhda ro'yxatdan o'tishni ochadi
    /startgame   - o'yinni boshlaydi (kamida 4 o'yinchi)
    /stopgame    - o'yinni to'xtatadi (guruh admini)
    /pul x       - reply qilib pul yuborish   (izoh bilan: /pul 50 Nima gap)
    /olmos x     - reply qilib olmos yuborish
    /balans      - balansni ko'rish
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
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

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
        """)
        for r in await c.fetch("SELECT k, v FROM settings"):
            SETTINGS[r["k"]] = r["v"]


async def touch(u):
    await pool.execute(
        "INSERT INTO users(id,name) VALUES($1,$2) ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name",
        u.id, u.full_name)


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
    "btn_join": ("✅", "Tugma: Qo'shilish"), "btn_vote": ("🗳", "Tugma: Ovoz berish"),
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


# ------------------------------------------------------------ 60 ta rol
# (nom, jamoa, harakat, xususiyat)
# jamoa: civil / mafia / solo / neytral
# harakat: none / kill / heal / check / block / protect
# xususiyat: vote2 (2 ovoz) / tough (1 marta o'lmaydi) / jester / kamikaze
ROLES = [
    # --- Tinch aholi (30)
    ("Tinch aholi", "civil", "none", ""), ("Komissar", "civil", "check", ""),
    ("Shifokor", "civil", "heal", ""), ("Tansoqchi", "civil", "protect", ""),
    ("Hamshira", "civil", "heal", ""), ("Serjant", "civil", "check", ""),
    ("Detektiv", "civil", "check", ""), ("Jurnalist", "civil", "check", ""),
    ("Folbin", "civil", "check", ""), ("Mer", "civil", "none", "vote2"),
    ("Sudya", "civil", "none", "vote2"), ("Prokuror", "civil", "check", ""),
    ("Snayper", "civil", "kill", ""), ("Ovchi", "civil", "kill", ""),
    ("Politsiyachi", "civil", "block", ""), ("Qo'riqchi", "civil", "protect", ""),
    ("Duradgor", "civil", "none", ""), ("O'qituvchi", "civil", "none", ""),
    ("Haydovchi", "civil", "none", ""), ("Oshpaz", "civil", "heal", ""),
    ("Dehqon", "civil", "none", ""), ("Quruvchi", "civil", "protect", ""),
    ("Vrach", "civil", "heal", ""), ("Botir", "civil", "none", "tough"),
    ("Musiqachi", "civil", "none", ""), ("Kuzatuvchi", "civil", "check", ""),
    ("Ruhoniy", "civil", "heal", ""), ("Askar", "civil", "none", "tough"),
    ("Tilanchi", "civil", "none", ""), ("Bola", "civil", "none", ""),
    # --- Mafiya (14)
    ("Don", "mafia", "kill", ""), ("Mafiya", "mafia", "kill", ""),
    ("Advokat", "mafia", "kill", ""), ("Shantajchi", "mafia", "block", ""),
    ("Qaroqchi", "mafia", "kill", ""), ("Zaharlovchi", "mafia", "kill", ""),
    ("O'g'ri", "mafia", "block", ""), ("Josus", "mafia", "check", ""),
    ("Bombachi", "mafia", "kill", ""), ("O'ng qo'l", "mafia", "kill", ""),
    ("Firibgar", "mafia", "block", ""), ("Usta", "mafia", "kill", ""),
    ("Sotqin", "mafia", "kill", ""), ("Yollanma qotil", "mafia", "kill", ""),
    # --- Yolg'iz qotillar va neytrallar (16)
    ("Manyak", "solo", "kill", ""), ("Yolg'iz bo'ri", "solo", "kill", ""),
    ("Qasoskor", "solo", "kill", ""), ("Ilon", "solo", "kill", ""),
    ("Hazilkash", "neytral", "none", "jester"), ("Kamikadze", "neytral", "none", "kamikaze"),
    ("Sehrgar", "neytral", "block", ""), ("Sirli odam", "neytral", "none", ""),
    ("Daydi", "neytral", "none", ""), ("Voris", "neytral", "none", ""),
    ("Savdogar", "neytral", "none", ""), ("Kolleksioner", "neytral", "none", ""),
    ("Tentak", "neytral", "none", ""), ("Aldamchi", "neytral", "block", ""),
    ("Dori sotuvchi", "neytral", "heal", ""), ("Sayyoh", "neytral", "none", ""),
]
assert len(ROLES) == 60

TEAM_TXT = {
    "civil": "Tinch aholi - mafiyani toping va ovoz bilan haydang.",
    "mafia": "Mafiya - shaharni qo'lga oling, kechasi birga qurbon tanlang.",
    "solo": "Yolg'iz qotil - oxirigacha tirik qoling.",
    "neytral": "Neytral - tirik qolishga harakat qiling.",
}
ACT_TXT = {"kill": "Kimni o'ldirasiz?", "heal": "Kimni davolaysiz?", "check": "Kimni tekshirasiz?",
           "block": "Kimni to'sib qo'yasiz?", "protect": "Kimni himoya qilasiz?"}
EXTRA_TXT = {"vote2": "Sizning ovozingiz 2 ta hisoblanadi.", "tough": "Birinchi hujumdan omon qolasiz.",
             "jester": "Kunduzi osib qo'yilsangiz - g'alaba sizniki!",
             "kamikaze": "Osib qo'yilsangiz, o'zingiz bilan bir ovoz bergan odamni olib ketasiz."}


def pick(team, k, must=()):
    pool = [r for r in ROLES if r[1] == team]
    chosen = [r for r in pool if r[0] in must][:k]
    rest = [r for r in pool if r not in chosen]
    random.shuffle(rest)
    chosen += rest[:max(0, k - len(chosen))]
    while len(chosen) < k:
        chosen.append(random.choice(pool))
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


class Game:
    def __init__(s, chat_id):
        s.chat_id = chat_id
        s.players = {}
        s.state = "reg"
        s.phase = ""
        s.reg_msg = None
        s.night, s.mvotes, s.votes = {}, {}, {}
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
@router.message(Command("game"))
async def cmd_game(m: Message):
    if m.chat.type not in GROUPS:
        return await m.answer("Bu o'yin faqat guruhda o'ynaladi. Meni guruhga qo'shing.")
    try:  # buyruq xabari (/game) o'chiriladi
        await m.delete()
    except Exception as e:
        log.info("delete cmd: %s", e)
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
    await m.answer("<b>Master Mafia</b>\nMenga guruhda /game yozing va o'ynang.\n"
                   "Balans: /balans")


@router.message(Command("balans"))
async def cmd_bal(m: Message):
    await touch(m.from_user)
    mo, di = await bal(m.from_user.id)
    await m.reply(f"{E('money')} Mafia puli: <b>{mo}</b>\n{E('diamond')} Olmos: <b>{di}</b>")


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
    try:
        await m.delete()
    except Exception:
        pass


# ---------------------------------------------------------- o'yin sikli
async def run(g: Game):
    try:
        roles = assign(len(g.players))
        for p, r in zip(g.players.values(), roles):
            p.role = r
        comp = Counter(p.role[1] for p in g.players.values())
        await say(g.chat_id, f"{E('reg')} <b>O'yin boshlandi!</b>\n"
                  f"Tinch: {comp['civil']} | Mafiya: {comp['mafia']} | "
                  f"Yolg'iz: {comp['solo']} | Neytral: {comp['neytral']}\n"
                  f"Rollar shaxsiy chatga yuborildi.")
        for p in g.players.values():
            extra = EXTRA_TXT.get(p.role[3], "")
            mates = ""
            if p.role[1] == "mafia":
                mates = "\nJamoa: " + ", ".join(esc(x.name) + f" ({x.role[0]})"
                                                for x in g.players.values() if x.role[1] == "mafia")
            await dm(p.uid, f"Sizning rolingiz: <b>{p.role[0]}</b>\n{TEAM_TXT[p.role[1]]}\n{extra}{mates}")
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
    actors = [p for p in alive(g) if p.role[2] != "none"]
    g.expected = {p.uid for p in actors}
    await say(g.chat_id, f"{E('night')} <b>{g.round}-tun</b>\nShahar uxlaydi... "
              f"Maxsus rollar harakat qilmoqda ({NIGHT_T} soniya).", "night")
    for p in actors:
        await dm(p.uid, f"{E('night')} <b>{p.role[0]}</b>: {ACT_TXT[p.role[2]]}",
                 reply_markup=targets_kb(g, p, "na", p.role[2] in ("heal", "protect")))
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
    if p.role[1] == "mafia" and p.role[2] == "kill":
        g.mvotes[uid] = tid
    else:
        g.night[uid] = tid
    g.done.add(uid)
    await c.message.edit_text(f"Tanlovingiz: {link(t.uid, t.name)}")
    await c.answer()
    if g.done >= g.expected:
        g.event.set()


async def resolve(g: Game):
    P = g.players
    blocked = {t for u, t in g.night.items() if P[u].role[2] == "block"}
    heal, guard = set(), {}
    for u, t in g.night.items():
        if u in blocked:
            continue
        a = P[u].role[2]
        if a == "heal":
            heal.add(t)
        elif a == "protect":
            guard[t] = u
    kills = []
    votes = [t for u, t in g.mvotes.items() if u not in blocked]
    if votes:
        cnt = Counter(votes)
        top = max(cnt.values())
        tgt = random.choice([k for k, v in cnt.items() if v == top])
        killers = [u for u, x in g.mvotes.items() if x == tgt and u not in blocked]
        kills.append((random.choice(killers), tgt))
    for u, t in g.night.items():
        if P[u].role[2] == "kill" and u not in blocked:
            kills.append((u, t))
    dead = set()
    for k, t in kills:
        if t in heal:
            continue
        if t in guard and guard[t] not in blocked:
            dead.add(guard[t])
        elif P[t].role[3] == "tough" and not P[t].tough_used:
            P[t].tough_used = True
        else:
            dead.add(t)
    for u, t in g.night.items():  # tekshiruvchilar natijasi
        if P[u].role[2] == "check" and u not in blocked:
            res = {"mafia": "MAFIYA", "solo": "XAVFLI (yolg'iz)"}.get(P[t].role[1], "begunoh")
            await dm(u, f"Tekshiruv: {link(t, P[t].name)} - <b>{res}</b>")
    for u in dead:
        P[u].alive = False
    if dead:
        txt = "\n".join(f"{E('dead')} {link(u, P[u].name)} - <b>{P[u].role[0]}</b>" for u in dead)
        await say(g.chat_id, f"Tun o'tdi. Bu tunda o'ldirilganlar:\n{txt}")
    else:
        await say(g.chat_id, "Tun o'tdi. Bu tunda hech kim o'lmadi.")


async def day(g: Game):
    g.phase = "day"
    lst = "\n".join(f"• {link(p.uid, p.name)}" for p in alive(g))
    await say(g.chat_id, f"{E('day')} <b>{g.round}-kun</b>\nTirik o'yinchilar:\n{lst}\n\n"
              f"Muhokama: {DAY_T} soniya.", "day")
    await asyncio.sleep(DAY_T)

    g.phase, g.votes = "vote", {}
    g.expected, g.done = {p.uid for p in alive(g)}, set()
    g.event.clear()
    await say(g.chat_id, f"{E('vote')} <b>Ovoz berish boshlandi!</b> Botga o'ting ({VOTE_T} soniya).",
              reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                  btn("Ovoz berish", "btn_vote", url=f"https://t.me/{BOT_USERNAME}")]]))
    for p in alive(g):
        await dm(p.uid, f"{E('vote')} Kimni osamiz?", reply_markup=targets_kb(g, p, "vt", False, True))
    try:
        await asyncio.wait_for(g.event.wait(), VOTE_T)
    except asyncio.TimeoutError:
        pass
    g.phase = "resolve"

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
                voters = [u for u, t in g.votes.items() if t == v.uid and g.players[u].alive]
                if voters:
                    w = g.players[random.choice(voters)]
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
        await add_bal(p.uid, "money", 100 if p.uid in wid else 20)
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
        await c.message.edit_text(f"Foydalanuvchilar: {n}\nFaol o'yinlar: {len(GAMES)}",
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
