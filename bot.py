"""HR-агент: бот для рекрутеров курьеров Яндекс Еды.

Запуск:  python3 bot.py   (настройки в файле .env рядом)
"""
import asyncio, csv, io, json, logging, os, sqlite3, time
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton as IB, InlineKeyboardMarkup as IK,
                           KeyboardButton as KB, Message, ReplyKeyboardMarkup as RK, ReplyKeyboardRemove)

import texts as T

# ---------- настройки ----------
BASE = os.path.dirname(os.path.abspath(__file__))
def load_env():
    p = os.path.join(BASE, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
load_env()
TOKEN = next((os.environ[k] for k in ("BOT_TOKEN", "TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TG_TOKEN")
              if os.environ.get(k)), None)
if not TOKEN:
    raise SystemExit("Нет токена бота: задай переменную BOT_TOKEN")
ADMIN_CODE = os.environ.get("ADMIN_CODE", "")
SHARE = float(os.environ.get("SHARE", "70"))
MIN_PAYOUT = int(os.environ.get("MIN_PAYOUT", "1000"))
FIRST_SHARE = float(os.environ.get("FIRST_SHARE", "80"))   # доля рекрутера с его первого курьера
REF_BONUS = int(os.environ.get("REF_BONUS", "5000"))      # бонус пригласившему за друга
REF_ORDERS = int(os.environ.get("REF_ORDERS", "50"))      # когда любой курьер друга сделает столько заказов
REMIND_AT = os.environ.get("REMIND_AT", "12:00")            # напоминание админу залить CSV (МСК)
SUPPORT = os.environ.get("SUPPORT", "")
CHANNEL = os.environ.get("CHANNEL", "@DelineHR")             # обязательная подписка на канал
GROUP_URL = os.environ.get("GROUP_URL", "https://t.me/+NU3PivxeXUs4NGIy")      # ссылка-приглашение в группу агентства          # @username для связи, необязательно
DATA_DIR = os.environ.get("DATA_DIR", BASE)                 # папка с постоянным диском на хостинге
os.makedirs(DATA_DIR, exist_ok=True)
DB = os.path.join(DATA_DIR, "hrbot.db")

# ---------- база ----------
# ---------- автобэкап базы в Telegram ----------
# бот держит копию hrbot.db закреплённым файлом в личке админа (BACKUP_CHAT)
# и при запуске с пустой базой сам её восстанавливает — переезды и перезапуски хостинга не страшны
BACKUP_CHAT = os.environ.get("BACKUP_CHAT", "").strip()

def _tg(method, **params):
    import urllib.request, urllib.parse
    url = f"https://api.telegram.org/bot{TOKEN}/{method}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode())

def restore_db():
    try:
        if os.path.exists(DB) and os.path.getsize(DB) > 0:
            c = sqlite3.connect(DB)
            try:
                n = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            except Exception:
                n = 0
            c.close()
            if n > 0:
                return
        if not BACKUP_CHAT:
            return
        pin = _tg("getChat", chat_id=BACKUP_CHAT).get("result", {}).get("pinned_message") or {}
        doc = pin.get("document") or {}
        if not doc.get("file_name", "").startswith("hrbot"):
            return
        path = _tg("getFile", file_id=doc["file_id"])["result"]["file_path"]
        import urllib.request
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60) as r:
            data = r.read()
        with open(DB, "wb") as f:
            f.write(data)
        print("База восстановлена из бэкапа в Telegram")
    except Exception as e:
        print("Не удалось восстановить базу:", e)

restore_db()
db = sqlite3.connect(DB)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, joined INTEGER,
  rules INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, warns INTEGER DEFAULT 0,
  is_admin INTEGER DEFAULT 0, utm TEXT);
CREATE TABLE IF NOT EXISTS links(
  utm TEXT PRIMARY KEY, url TEXT, short TEXT, user_id INTEGER, assigned INTEGER);
CREATE TABLE IF NOT EXISTS leads(
  key TEXT PRIMARY KEY, utm TEXT, status TEXT, reg TEXT, city TEXT, name TEXT,
  orders INTEGER, reward REAL, days_left TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS payouts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount REAL, details TEXT,
  status TEXT, created INTEGER, done INTEGER);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS adjust(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount REAL, note TEXT, created INTEGER);
""")
db.commit()
for _sql in ("ALTER TABLE users ADD COLUMN in_group INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN ref_by INTEGER",
             "ALTER TABLE leads ADD COLUMN activated INTEGER",
             "ALTER TABLE leads ADD COLUMN nudged INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN city TEXT",
             "ALTER TABLE users ADD COLUMN reg INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN learned INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN lesson_at INTEGER",
             "ALTER TABLE users ADD COLUMN sub INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN quiz INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN quiz_err INTEGER DEFAULT 0",
             "ALTER TABLE users ADD COLUMN src TEXT",
             "ALTER TABLE users ADD COLUMN last_act INTEGER",
             "ALTER TABLE users ADD COLUMN nudge_n INTEGER DEFAULT 0",
             "CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ev TEXT, at INTEGER, info TEXT)"):
    try:
        db.execute(_sql); db.commit()
    except sqlite3.OperationalError:
        pass

db.execute("UPDATE users SET last_act=? WHERE last_act IS NULL", (int(time.time()),)); db.commit()

def _migrate_onboarding():
    # те, кто уже был в команде до новой воронки, проходят её не заново
    if not db.execute("SELECT v FROM settings WHERE k='mig_onb'").fetchone():
        db.execute("UPDATE users SET reg=1, learned=1 WHERE rules=1")
        db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('mig_onb','1')"); db.commit()

def setting(k, v=None):
    if v is None:
        r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return r[0] if r else None
    db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, str(v))); db.commit()

def load_links_file():
    p = os.path.join(BASE, "links.txt")
    if not os.path.exists(p):
        return
    for line in open(p, encoding="utf-8"):
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("http"):
            db.execute("INSERT OR IGNORE INTO links(utm,url,short) VALUES(?,?,?)",
                       (parts[0], parts[1], parts[2] if len(parts) > 2 else None))
    db.commit()
def _reset_once():
    # v11: чистый старт — все пользователи (и админ) проходят новую воронку заново.
    # Группа, видео-урок и сами ссылки остаются; ссылки освобождаются.
    if not db.execute("SELECT v FROM settings WHERE k='reset_v15'").fetchone():
        for t in ("users", "payouts", "adjust", "leads"):
            db.execute(f"DELETE FROM {t}")
        db.execute("UPDATE links SET user_id=NULL, assigned=NULL")
        db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('reset_v11','1')")
        db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('reset_v15','1')")
        db.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('mig_onb','1')")
        db.commit()
load_links_file()
_reset_once()
_migrate_onboarding()

def q(sql, *a):
    return db.execute(sql, a).fetchall()
def q1(sql, *a):
    return db.execute(sql, a).fetchone()
def ex(sql, *a):
    db.execute(sql, a); db.commit()

def money(x):
    return f"{int(round(x)):,}".replace(",", " ")

def first_key(leads):
    """первый курьер рекрутера — тот, кто раньше всех сделал 5 заказов"""
    act = [l for l in leads if (l["reward"] or 0) > 0]
    if not act:
        return None
    return min(act, key=lambda l: (l["activated"] or 0, l["reg"] or "", l["key"]))["key"]

def lead_share(l, fk):
    return FIRST_SHARE if l["key"] == fk else SHARE

def own_earned(uid):
    u = q1("SELECT utm FROM users WHERE id=?", uid)
    leads = q("SELECT * FROM leads WHERE utm=?", u["utm"]) if u and u["utm"] else []
    fk = first_key(leads)
    return sum((l["reward"] or 0) * lead_share(l, fk) / 100 for l in leads), leads, fk

def friend_first(fid):
    """первый курьер друга (строка лида) или None"""
    _, leads, fk = own_earned(fid)
    return next((l for l in leads if l["key"] == fk), None)

def ref_earned(uid):
    tot = 0
    friends = q("SELECT id FROM users WHERE ref_by=?", uid)
    for f in friends:
        _, leads, _ = own_earned(f["id"])
        if any((l["orders"] or 0) >= REF_ORDERS for l in leads):
            tot += REF_BONUS          # один бонус за друга
    return tot, len(friends)

def stats_for(uid):
    own, leads, fk = own_earned(uid)
    ref, nref = ref_earned(uid)
    adj = q1("SELECT COALESCE(SUM(amount),0) s FROM adjust WHERE user_id=?", uid)["s"]
    paid = q1("SELECT COALESCE(SUM(amount),0) s FROM payouts WHERE user_id=? AND status='paid'", uid)["s"]
    pending = q1("SELECT COALESCE(SUM(amount),0) s FROM payouts WHERE user_id=? AND status='pending'", uid)["s"]
    active = sum(1 for l in leads if (l["orders"] or 0) >= 5 or (l["reward"] or 0) > 0)
    earned = own + ref + adj
    return dict(leads=len(leads), active=active, orders=sum(l["orders"] or 0 for l in leads),
                earned=earned, own=own, ref=ref, refs=nref, first_done=fk is not None, fk=fk,
                paid=paid, pending=pending, balance=earned - paid - pending, rows=leads)

# ---------- клавиатуры ----------
B_LINK, B_CAB, B_LEARN, B_TEXTS, B_RATES, B_OUT, B_HELP, B_GIFT = "Ссылка", "Кабинет", "Обучение", "Тексты", "Ставки", "Вывод", "Поддержка", "Подарок"
# ---------- премиум-эмодзи ----------
# ключи: brand, link, cab, learn, texts, rates, out, help, rules, ok
EMOJI_KEYS = {"brand": "логотип/заголовок", "link": "Ссылка", "cab": "Кабинет", "learn": "Обучение",
              "texts": "Тексты", "rates": "Ставки", "out": "Вывод", "help": "Поддержка",
              "rules": "Правила", "ok": "Принимаю / успех", "money": "начисления",
              "gift": "Подарок", "new": "новый кандидат", "fire": "курьер на заказах", "warn": "напоминание"}
EMOJI_FILE = os.path.join(BASE, "emoji.json")
def load_emoji():
    try:
        return json.load(open(EMOJI_FILE, encoding="utf-8"))
    except Exception:
        return {}
EMO = load_emoji()
def E(key):
    """премиум-эмодзи перед заголовком (пусто, если не задано)"""
    v = EMO.get(key)
    return f'<tg-emoji emoji-id="{v[0]}">{v[1]}</tg-emoji> ' if v else ""
def EID(key):
    v = EMO.get(key)
    return v[0] if v else None

def menu_kb():
    b = lambda text, key: KB(text=text, icon_custom_emoji_id=EID(key))
    return RK(resize_keyboard=True, input_field_placeholder="DELINE | HR-агентство", keyboard=[
        [b(B_LINK, "link"), b(B_CAB, "cab")],
        [b(B_TEXTS, "texts"), b(B_OUT, "out")],
        [b(B_GIFT, "gift"), b(B_HELP, "help")],
    ])
RULES_BTN = lambda: IB(text="Правила агентства", url=T.RULES_URL, icon_custom_emoji_id=EID("rules"))
ADMIN_KB = IK(inline_keyboard=[
    [IB(text="Статистика", callback_data="a:stats"), IB(text="Рекрутеры", callback_data="a:users")],
    [IB(text="Заявки на вывод", callback_data="a:payouts"), IB(text="Ссылки", callback_data="a:links")],
    [IB(text="Воронка", callback_data="a:funnel"), IB(text="Кто застрял", callback_data="a:stuck")],
    [IB(text="Слежка: вкл/выкл", callback_data="a:watch"), IB(text="Команды", callback_data="a:help")],
])

class S(StatesGroup):
    amount = State()
    details = State()
    addlinks = State()
    broadcast = State()
    reg_name = State()
    reg_city = State()

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
dp = Dispatcher()

def is_admin(uid):
    r = q1("SELECT is_admin FROM users WHERE id=?", uid)
    return bool(r and r["is_admin"])

def admins():
    return [r["id"] for r in q("SELECT id FROM users WHERE is_admin=1")]

async def notify_admins(text, kb=None):
    for a in admins():
        try:
            await bot.send_message(a, text, reply_markup=kb)
        except Exception as e:
            logging.warning("admin notify failed: %s", e)

K = SHARE / 100
# ---------- слежка за воронкой ----------
EV_TEXT = {
    "start": "🆕 нажал /start", "rules": "📜 принял правила", "sub": "📢 подписался на канал",
    "lesson": "📺 открыл обучение", "lesson_txt": "📄 выбрал текстовое обучение", "learned": "✅ прошёл обучение",
    "quiz_err": "❌ ошибся в тесте", "quiz_ok": "🧠 сдал тест", "group": "👥 вступил в группу",
    "done": "🎉 получил ссылку — готов работать", "nudge": "🔔 получил напоминание", "blocked": "⛔ заблокировал бота",
    "back": "↩️ вернулся по напоминанию",
}
PROGRESS_EV = {"start", "rules", "sub", "lesson", "lesson_txt", "learned", "quiz_ok", "group", "done", "back"}

def who(uid):
    u = q1("SELECT name, username, src FROM users WHERE id=?", uid)
    if not u: return f"<code>{uid}</code>"
    return (f"{u['name'] or '—'} @{u['username'] or '—'} · <code>{uid}</code>"
            + (f" · из <b>{u['src']}</b>" if u["src"] else ""))

async def track(uid, ev, info=""):
    try:
        now = int(time.time())
        ex("INSERT INTO events(user_id,ev,at,info) VALUES(?,?,?,?)", uid, ev, now, info)
        if ev in PROGRESS_EV:
            ex("UPDATE users SET last_act=?, nudge_n=0 WHERE id=?", now, uid)
        if setting("watch") != "0" and not is_admin(uid):
            await notify_admins(f"{EV_TEXT.get(ev, ev)}{(' — ' + info) if info else ''}\n{who(uid)}")
    except Exception as e:
        logging.warning("track: %s", e)

def max_pay():
    return money(70000 * K)

def row(label, value, w=30):
    """строка таблицы: метка слева, значение справа"""
    value = str(value)
    return label + " " * max(1, w - len(label) - len(value)) + value

# ---------- рекрутер ----------
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext, command: CommandObject = None):
    await state.clear()
    u = m.from_user
    if not q1("SELECT 1 FROM users WHERE id=?", u.id):
        ref = None
        arg = (command.args if command else "") or ""
        if arg.startswith("ref_") and arg[4:].isdigit():
            ref = int(arg[4:])
            if ref == u.id or not q1("SELECT 1 FROM users WHERE id=? AND rules=1", ref):
                ref = None
        src = "ref" if ref else (arg[:32] if arg and all(ch.isalnum() or ch in "_-" for ch in arg) else "")
        ex("INSERT INTO users(id,username,name,joined,ref_by,src,last_act) VALUES(?,?,?,?,?,?,?)",
           u.id, u.username, u.full_name, int(time.time()), ref, src or None, int(time.time()))
        await track(u.id, "start", f"пригласил {ref}" if ref else "")
        if ref:
            try:
                await bot.send_message(ref, f"{E('gift')}По твоему приглашению пришёл <b>{u.first_name}</b>. "
                                            f"Когда его курьер сделает {REF_ORDERS} заказов, тебе придёт {money(REF_BONUS)} ₽.")
            except Exception:
                pass
    else:
        ex("UPDATE users SET username=?, name=? WHERE id=?", u.username, u.full_name, u.id)
    r = q1("SELECT * FROM users WHERE id=?", u.id)
    if r["banned"]:
        return await m.answer("Доступ закрыт.")
    if r["rules"]:
        return await home(m) if guard(m) else await need(m, state)
    await m.answer(E("brand") + T.WELCOME.format(max_pay=max_pay(), E_money=E("money") or "— "),
                   reply_markup=IK(inline_keyboard=[[RULES_BTN()],
                                                    [IB(text="Принимаю правила — начать", callback_data="agree", icon_custom_emoji_id=EID("brand"))]]))

async def home(m: Message):
    """главный экран для тех, кто уже в команде"""
    uid = m.from_user.id
    s = stats_for(uid)
    utm = assign_link(uid)
    l = q1("SELECT * FROM links WHERE utm=?", utm) if utm else None
    name = (m.from_user.first_name or "").strip()
    txt = (f"{E('brand')}<b>DELINE</b> | HR-агентство\n\n"
           f"С возвращением{', ' + name if name else ''}.\n\n"
           f"{E('money')}К выводу: <b>{money(s['balance'])} ₽</b>\n\n"
           f"Кандидатов: <b>{s['leads']}</b> · на заказах: <b>{s['active']}</b>\n")
    if l:
        txt += f"\n{E('link')}Твоя ссылка\n<code>{l['url']}</code>\n"
    await m.answer(txt, reply_markup=menu_kb())

def assign_link(uid):
    r = q1("SELECT utm FROM users WHERE id=?", uid)
    if r and r["utm"]:
        return r["utm"]
    l = q1("SELECT utm FROM links WHERE user_id IS NULL ORDER BY rowid LIMIT 1")
    if not l:
        return None
    ex("UPDATE links SET user_id=?, assigned=? WHERE utm=?", uid, int(time.time()), l["utm"])
    ex("UPDATE users SET utm=? WHERE id=?", l["utm"], uid)
    return l["utm"]

async def check_pool():
    free = q1("SELECT COUNT(*) n FROM links WHERE user_id IS NULL")["n"]
    if free <= 3:
        await notify_admins(f"Свободных ссылок осталось: {free}. Создай новые кампании и добавь через /admin → Ссылки.")

@dp.callback_query(F.data == "agree")
async def cb_agree(c: CallbackQuery, state: FSMContext):
    ex("UPDATE users SET rules=1 WHERE id=?", c.from_user.id)
    await track(c.from_user.id, "rules")
    await c.answer()
    try:
        await c.message.edit_reply_markup(reply_markup=IK(inline_keyboard=[[RULES_BTN()]]))
    except Exception:
        pass
    await state.clear()
    await need(c.message, state, user=c.from_user)

# ---------- онбординг: регистрация → обучение → группа → ссылка ----------
def step_of(uid):
    r = q1("SELECT * FROM users WHERE id=?", uid)
    if not r or not r["rules"]: return "start"
    if r["is_admin"]: return "done"
    if CHANNEL and not r["sub"]: return "sub"
    if not r["learned"]: return "learn"
    if (r["quiz"] or 0) < len(T.QUIZ): return "quiz"
    if GROUP_URL and not r["in_group"]: return "group"
    return "done"

def progress(n):
    return "".join("●" if i < n else "○" for i in range(3)) + f"  шаг {n} из 3"

def chan_url():
    return "https://t.me/" + CHANNEL.lstrip("@")

def sub_kb():
    return IK(inline_keyboard=[
        [IB(text="Подписаться на канал", url=chan_url(), icon_custom_emoji_id=EID("brand"))],
        [IB(text="Я подписался", callback_data="subbed", icon_custom_emoji_id=EID("link"))]])

SUB_TEXT = ("<b>Подпишись на канал</b>\n<i>●○○  шаг 1 из 3</i>\n\n"
            "В канале DELINE — новости агентства, ставки, свежие связки и разборы. "
            "Подпишись, и сразу откроется обучение.")

async def chan_member(uid):
    try:
        cm = await bot.get_chat_member(CHANNEL, uid)
        return cm.status in ("member", "administrator", "creator", "restricted")
    except Exception as e:
        logging.warning("channel check failed: %s", e)
        if setting("chan_warned") != "1":
            setting("chan_warned", "1")
            await notify_admins(f"Не могу проверить подписку на {CHANNEL}: добавь бота в канал администратором. "
                                "Пока проверка не работает, бот пропускает всех.")
        return True

@dp.callback_query(F.data == "subbed")
async def cb_subbed(c: CallbackQuery):
    if not await chan_member(c.from_user.id):
        return await c.answer("Сначала подпишись на канал — кнопка выше.", show_alert=True)
    ex("UPDATE users SET sub=1 WHERE id=?", c.from_user.id)
    await track(c.from_user.id, "sub")
    await c.answer()
    try: await c.message.edit_reply_markup(reply_markup=None)
    except Exception: pass
    await need(c.message, user=c.from_user)

async def ask_name(m: Message, u, state: FSMContext):
    await state.set_state(S.reg_name)
    nm = (u.first_name or "").strip()[:30]
    kb = IK(inline_keyboard=[[IB(text=nm, callback_data="rn:me", icon_custom_emoji_id=EID("brand"))]]) if nm else None
    await m.answer(f"{E('cab')}<b>Знакомство</b>\n<i>{progress(1)}</i>\n\n"
                   "Как к тебе обращаться? Напиши имя или нажми кнопку.", reply_markup=kb)

@dp.callback_query(F.data == "rn:me")
async def cb_name_me(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await save_name(c.message, c.from_user.id, (c.from_user.first_name or "").strip()[:30], state)

@dp.message(S.reg_name)
async def reg_name(m: Message, state: FSMContext):
    nm = (m.text or "").strip()
    if not nm or nm.startswith("/") or len(nm) > 30:
        return await m.answer("Напиши имя одним словом.")
    await save_name(m, m.from_user.id, nm, state)

CITIES = ["Москва", "Санкт-Петербург", "Казань", "Екатеринбург", "Новосибирск", "Краснодар"]
async def save_name(m: Message, uid, nm, state: FSMContext):
    ex("UPDATE users SET name=? WHERE id=?", nm, uid)
    await state.set_state(S.reg_city)
    kb = RK(resize_keyboard=True, one_time_keyboard=True, input_field_placeholder="Твой город",
            keyboard=[[KB(text=CITIES[i]), KB(text=CITIES[i+1])] for i in range(0, len(CITIES), 2)])
    await m.answer(f"Приятно познакомиться, <b>{nm}</b>.\n\nИз какого ты города? Выбери или напиши свой.", reply_markup=kb)

@dp.message(S.reg_city)
async def reg_city(m: Message, state: FSMContext):
    city = (m.text or "").strip()
    if not city or city.startswith("/") or len(city) > 40:
        return await m.answer("Напиши название города.")
    await state.clear()
    ex("UPDATE users SET city=?, reg=1 WHERE id=?", city, m.from_user.id)
    await notify_admins(f"Регистрация: {q1('SELECT name FROM users WHERE id=?', m.from_user.id)['name']}, {city} · <code>{m.from_user.id}</code>")
    await send_lesson(m, m.from_user.id, gate=True)

LESSON_FILE = os.path.join(BASE, "lesson.mp4")
LESSON_MIN = int(os.environ.get("LESSON_MIN", "150"))   # раньше скольких секунд «Посмотрел» не засчитывается

def lesson_kb():
    return IK(inline_keyboard=[
        [IB(text="Посмотрел", callback_data="ls:ok", icon_custom_emoji_id=EID("learn"))],
        [IB(text="Не могу посмотреть", callback_data="ls:txt", icon_custom_emoji_id=EID("help"))]])

async def send_lesson(m: Message, uid, gate=False):
    cap = (f"{E('learn')}<b>Обучение</b>\n<i>{progress(2)}</i>\n\n" if gate else f"{E('learn')}<b>Обучение</b>\n\n")
    cap += T.LESSON_CAPTION if gate else T.LESSON_CAPTION_AGAIN
    kb = lesson_kb() if gate else IK(inline_keyboard=[[RULES_BTN()],
            [IB(text="Сколько платят", callback_data="rt:0", icon_custom_emoji_id=EID("rates"))]])
    if gate:
        ex("UPDATE users SET lesson_at=? WHERE id=?", int(time.time()), uid)
        await track(uid, "lesson")
    fid = setting("lesson_file_id")
    try:
        if fid:
            return await m.answer_video(fid, caption=cap, reply_markup=kb, supports_streaming=True)
        if os.path.exists(LESSON_FILE):
            from aiogram.types import FSInputFile
            wait = await m.answer("Загружаю видео…", reply_markup=ReplyKeyboardRemove())
            msg = await m.answer_video(FSInputFile(LESSON_FILE), caption=cap, reply_markup=kb,
                                       supports_streaming=True, width=1920, height=1080)
            setting("lesson_file_id", msg.video.file_id)
            try: await wait.delete()
            except Exception: pass
            return
    except Exception as e:
        logging.warning("lesson video failed: %s", e)
    # видео нет — сразу текстовая версия
    await m.answer(cap, reply_markup=kb)

@dp.callback_query(F.data.startswith("ls:"))
async def cb_lesson(c: CallbackQuery):
    uid = c.from_user.id
    r = q1("SELECT lesson_at, learned FROM users WHERE id=?", uid)
    if not r: return await c.answer()
    if c.data == "ls:txt":
        await c.answer()
        await track(uid, "lesson_txt")
        for part in T.LESSON_TEXT[:-1]:
            await c.message.answer(part)
        return await c.message.answer(T.LESSON_TEXT[-1], reply_markup=IK(inline_keyboard=[
            [IB(text="Прочитал", callback_data="ls:read", icon_custom_emoji_id=EID("learn"))]]))
    if c.data == "ls:ok" and not r["learned"] and r["lesson_at"] and time.time() - r["lesson_at"] < LESSON_MIN:
        return await c.answer("Видео идёт 5 минут — досмотри до конца, там всё самое важное.", show_alert=True)
    await c.answer()
    try: await c.message.edit_reply_markup(reply_markup=None)
    except Exception: pass
    if r["learned"]:
        return
    ex("UPDATE users SET learned=1 WHERE id=?", uid)
    await track(uid, "learned", "текстом" if c.data == "ls:read" else "видео")
    await send_quiz(c.message, uid)

def quiz_card(i):
    qn, opts, ok, why, where = T.QUIZ[i]
    txt = (f"{E('learn')}<b>Проверка</b>\n<i>●●○  шаг 2 из 3 · вопрос {i+1} из {len(T.QUIZ)}</i>\n\n<b>{qn}</b>")
    kb = IK(inline_keyboard=[[IB(text=o, callback_data=f"qz:{i}:{j}")] for j, o in enumerate(opts)]
            + [[IB(text="Пересмотреть обучение", callback_data="relearn", icon_custom_emoji_id=EID("learn"))]])
    return txt, kb

async def send_quiz(m: Message, uid):
    i = q1("SELECT quiz FROM users WHERE id=?", uid)["quiz"] or 0
    if i >= len(T.QUIZ):
        return await after_learn(m, uid)
    txt, kb = quiz_card(i)
    await m.answer(txt, reply_markup=kb)

@dp.callback_query(F.data.startswith("qz:"))
async def cb_quiz(c: CallbackQuery):
    uid = c.from_user.id
    _, i, j = c.data.split(":"); i, j = int(i), int(j)
    cur = q1("SELECT quiz, quiz_err FROM users WHERE id=?", uid)
    if not cur or (cur["quiz"] or 0) != i:
        return await c.answer()
    qn, opts, ok, why, where = T.QUIZ[i]
    if j != ok:
        err = (cur["quiz_err"] or 0) + 1
        ex("UPDATE users SET quiz_err=? WHERE id=?", err, uid)
        await track(uid, "quiz_err", f"вопрос {i+1}: «{opts[j]}»")
        if err == 1:
            return await c.answer(f"Неправильно. Пересмотри в обучении {where} и попробуй ещё раз.", show_alert=True)
        return await c.answer(f"Снова мимо. Правильный ответ: «{opts[ok]}». {why}", show_alert=True)
    ex("UPDATE users SET quiz=?, quiz_err=0 WHERE id=?", i + 1, uid)
    await c.answer("Верно!")
    try: await c.message.edit_text(c.message.html_text.split("\n\n")[0] + f"\n\n<b>{qn}</b>\n✓ {opts[ok]}")
    except Exception: pass
    if i + 1 < len(T.QUIZ):
        txt, kb = quiz_card(i + 1)
        return await c.message.answer(txt, reply_markup=kb)
    await track(uid, "quiz_ok")
    await c.message.answer(f"{E('ok') or E('brand')}<b>Тест пройден</b> — ты готов к работе.")
    await after_learn(c.message, uid)

async def after_learn(m: Message, uid):
    if GROUP_URL and not q1("SELECT in_group FROM users WHERE id=?", uid)["in_group"]:
        return await m.answer(E("brand") + GATE_TEXT, reply_markup=gate_kb())
    await finish(m, uid)

async def finish(m: Message, uid):
    if not q1("SELECT 1 FROM events WHERE user_id=? AND ev='done'", uid):
        await track(uid, "done")
    await m.answer(E("brand") + T.JOINED, reply_markup=menu_kb())
    await send_link(m, uid)

async def send_link(m: Message, uid):
    utm = assign_link(uid)
    await check_pool()
    if not utm:
        await notify_admins("Ссылки закончились, рекрутер ждёт.")
        return await m.answer(T.NO_LINKS)
    l = q1("SELECT * FROM links WHERE utm=?", utm)
    txt = (f"{E('link')}<b>Твоя ссылка</b>\n\n<code>{l['url']}</code>\n\n")
    if l["short"] and l["short"] != l["url"]:
        txt += f"Короткая\n<code>{l['short']}</code>\n\n"
    txt += (f"ID  {utm.upper()}\n\n"
            "Все, кто зарегистрируется по ней, закрепляются за тобой. "
            "Нажми на ссылку, чтобы скопировать. Не сокращай её сторонними сервисами.")
    await m.answer(txt)

def guard(m):
    r = q1("SELECT banned FROM users WHERE id=?", m.from_user.id)
    return bool(r and not r["banned"] and step_of(m.from_user.id) == "done")

def gate_kb():
    return IK(inline_keyboard=[
        [IB(text="Вступить в группу", url=GROUP_URL, icon_custom_emoji_id=EID("brand"))],
        [IB(text="Я вступил", callback_data="joined", icon_custom_emoji_id=EID("ok"))]])

GATE_TEXT = ("<b>Последний шаг</b>\n<i>●●●  шаг 3 из 3</i>\n\n"
             "Вступи в группу агентства DELINE — там новости, разборы и ответы на вопросы. "
             "Сразу после этого откроется твоя личная ссылка.")

async def need(m: Message, state: FSMContext = None, user=None):
    """вернуть человека на тот шаг, где он остановился"""
    user = user or m.from_user
    uid = user.id
    r = q1("SELECT banned FROM users WHERE id=?", uid)
    if r and r["banned"]:
        return await m.answer("Доступ закрыт.")
    st = step_of(uid)
    if st == "sub":
        return await m.answer(E("brand") + SUB_TEXT, reply_markup=sub_kb())
    if st == "learn":
        return await send_lesson(m, uid, gate=True)
    if st == "quiz":
        return await send_quiz(m, uid)
    if st == "group":
        return await m.answer(E("brand") + GATE_TEXT, reply_markup=gate_kb())
    return await m.answer(NEED_START, reply_markup=ReplyKeyboardRemove())

async def is_member(uid):
    gid = setting("group_id") or os.environ.get("GROUP_ID")
    if not gid:
        return True          # группа ещё не привязана — проверить нельзя, пропускаем
    try:
        cm = await bot.get_chat_member(int(gid), uid)
        return cm.status in ("member", "administrator", "creator", "restricted")
    except Exception as e:
        logging.warning("membership check failed: %s", e)
        return True

@dp.callback_query(F.data == "joined")
async def cb_joined(c: CallbackQuery):
    if not await is_member(c.from_user.id):
        return await c.answer("Сначала вступи в группу — кнопка выше.", show_alert=True)
    ex("UPDATE users SET in_group=1 WHERE id=?", c.from_user.id)
    await track(c.from_user.id, "group")
    await c.answer()
    try: await c.message.edit_reply_markup(reply_markup=None)
    except Exception: pass
    if step_of(c.from_user.id) != "done":
        return await need(c.message, user=c.from_user)
    await finish(c.message, c.from_user.id)

@dp.message(Command("bind"), F.chat.type.in_({"group", "supergroup"}))
async def bind_group(m: Message):
    """админ пишет /bind в группе — бот запоминает её для проверки участников"""
    if not is_admin(m.from_user.id): return
    setting("group_id", m.chat.id)
    await m.reply("Группа привязана. Теперь бот проверяет, вступил ли рекрутер.")

@dp.my_chat_member()
async def bot_added(ev):
    """бота добавили в группу — запоминаем её id для проверки участников"""
    if ev.chat.type in ("group", "supergroup") and ev.new_chat_member.status in ("administrator", "member"):
        setting("group_id", ev.chat.id)
        await notify_admins(f"Группа привязана: {ev.chat.title}. Теперь бот проверяет, вступил ли рекрутер. "
                            "Важно: бот должен быть в группе администратором.")

NEED_START = "Бот обновился. Нажми /start, чтобы начать."

@dp.message(F.text == B_LINK)
async def my_link(m: Message):
    if not guard(m): return await need(m)
    await send_link(m, m.from_user.id)

@dp.message(F.text == B_CAB)
async def my_stats(m: Message):
    if not guard(m): return await need(m)
    s = stats_for(m.from_user.id)
    tbl = "\n".join([
        row("Регистрации", f"{s['leads']}  "),
        row("Вышли на заказы", f"{s['active']}  "),
        row("Заказов у курьеров", f"{s['orders']}  "),
        "",
        row("За курьеров", money(s["own"]) + " ₽"),
        row("С друзей", money(s["ref"]) + " ₽"),
        row("Заработано", money(s["earned"]) + " ₽"),
        row("В обработке", money(s["pending"]) + " ₽"),
        row("Выплачено", money(s["paid"]) + " ₽"),
    ])
    txt = (f"{E('cab')}<b>Кабинет</b>\n\nК выводу\n{E('money')}<b>{money(s['balance'])} ₽</b>\n\n<pre>{tbl}</pre>")
    if not s["first_done"]:
        txt += f"\n{E('gift')}Бонус за первого курьера ещё ждёт тебя: за него получишь <b>+{fmt_pct(FIRST_SHARE - SHARE)}</b> сверху.\n"
    rows = sorted(s["rows"], key=lambda r: r["reg"] or "", reverse=True)[:15]
    if rows:
        lines = []
        for r in rows:
            nm = (r["name"] or "—").split()[0][:10]
            o = r["orders"] or 0
            dot = "●" if o >= 5 else ("◐" if o > 0 else "○")
            lines.append(row(f"{dot} {nm}, {(r['city'] or '—')[:10]}", f"{o} · {money((r['reward'] or 0)*lead_share(r, s['fk'])/100)} ₽"))
        txt += "\n<b>Кандидаты</b>\n<pre>" + "\n".join(lines) + "</pre>\n○ зарегистрирован   ◐ начал   ● 5+ заказов"
    else:
        txt += "\nКандидатов пока нет. Отправь ссылку первому человеку."
    upd = q1("SELECT MAX(updated) t FROM leads")["t"]
    if upd:
        txt += f"\n\n<i>Обновлено {datetime.fromtimestamp(upd).strftime('%d.%m, %H:%M')}</i>"
    await m.answer(txt, reply_markup=IK(inline_keyboard=[[IB(text="Пересмотреть обучение", callback_data="relearn", icon_custom_emoji_id=EID("learn"))]]))

@dp.message(F.text == B_LEARN)
@dp.message(Command("lesson"))
async def learn(m: Message):
    if not guard(m): return await need(m)
    await send_lesson(m, m.from_user.id, gate=False)

@dp.message(F.video)
async def set_lesson_video(m: Message):
    """админ присылает новое видео-урок — бот начинает выдавать его"""
    if not is_admin(m.from_user.id): return
    setting("lesson_file_id", m.video.file_id)
    await m.answer("Видео-урок обновлён. Новые рекрутеры будут получать его на шаге обучения.")

def text_card(uid, i):
    n = len(T.TEMPLATES)
    i %= n
    utm = assign_link(uid)
    l = q1("SELECT * FROM links WHERE utm=?", utm) if utm else None
    link = (l["short"] or l["url"]) if l else "[ссылка]"
    name, body = T.TEMPLATES[i]
    txt = (f"{E('texts')}<b>Тексты</b>   {i+1} / {n}\n<i>{name}</i>\n\n"
           f"{body.replace('[ссылка]', link)}\n\n"
           "<i>Зажми сообщение → «Копировать». Можно чуть переделать под себя.</i>")
    kb = IK(inline_keyboard=[[IB(text="←", callback_data=f"tx:{(i-1)%n}"),
                              IB(text=name, callback_data="noop"),
                              IB(text="→", callback_data=f"tx:{(i+1)%n}")]])
    return txt, kb

async def send_templates(m: Message, uid):
    txt, kb = text_card(uid, 0)
    await m.answer(txt, reply_markup=kb)

@dp.callback_query(F.data.startswith("tx:"))
async def cb_texts(c: CallbackQuery):
    txt, kb = text_card(c.from_user.id, int(c.data[3:]))
    await c.answer()
    try:
        await c.message.edit_text(txt, reply_markup=kb)
    except Exception:
        pass

@dp.message(F.text == B_TEXTS)
async def tpl(m: Message):
    if not guard(m): return await need(m)
    await send_templates(m, m.from_user.id)

def fmt_pct(x):
    return f"{x:g}%"

BOT_USERNAME = None
async def bot_username():
    global BOT_USERNAME
    if not BOT_USERNAME:
        BOT_USERNAME = (await bot.get_me()).username
    return BOT_USERNAME

@dp.message(F.text == B_GIFT)
async def invite(m: Message):
    if not guard(m): return await need(m)
    s = stats_for(m.from_user.id)
    link = f"https://t.me/{await bot_username()}?start=ref_{m.from_user.id}"
    txt = (f"{E('gift')}<b>Подарок</b>\n\n"
           f"Зови друзей в команду DELINE. Когда курьер твоего друга сделает {REF_ORDERS} заказов, "
           f"ты получаешь <b>{money(REF_BONUS)} ₽</b>.\n\n"
           f"Друзей можно звать сколько угодно: пять друзей — до {money(REF_BONUS*5)} ₽ сверху.\n\n"
           f"Твоя ссылка-приглашение\n<code>{link}</code>\n\n"
           f"Приглашено: <b>{s['refs']}</b>\n"
           f"Заработано с друзей: <b>{money(s['ref'])} ₽</b>")
    share = ("https://t.me/share/url?url=" + link.replace(":", "%3A").replace("/", "%2F").replace("?", "%3F").replace("=", "%3D")
             + "&text=" + "Зарабатываю на подборе курьеров в Яндекс Еду — без вложений, с регулярными выплатами. Заходи в команду".replace(" ", "%20"))
    await m.answer(txt, reply_markup=IK(inline_keyboard=[[IB(text="Отправить другу", url=share, icon_custom_emoji_id=EID("gift"))]]))

def payout(base, per, mx, n):
    if n < 5:
        return 0
    return min(base + (n - 5) * per, mx)

def rate_card(i):
    n = len(T.RATES_ROWS)
    i %= n
    city, base, per, mx = T.RATES_ROWS[i]
    b, p, x = base * K, per * K, mx * K
    txt = (f"{E('rates')}<b>Ставки</b>   {i+1} / {n}\n\n"
           f"<b>{city}</b>\n\n"
           f"Старт — <b>{money(b)} ₽</b>\n"
           f"За каждый следующий заказ — <b>+{money(p)} ₽</b>\n"
           f"Максимум за курьера — <b>{money(x)} ₽</b>\n\n"
           f"{E('money')}<b>Сколько получишь ты</b>, если курьер сделал\n"
           f"10 заказов — <b>{money(payout(b, p, x, 10))} ₽</b>\n"
           f"30 заказов — <b>{money(payout(b, p, x, 30))} ₽</b>\n"
           f"60 заказов — <b>{money(payout(b, p, x, 60))} ₽</b>\n\n"
           f"{E('gift')}<b>Первый курьер</b> — бонус: за него ты получаешь на {fmt_pct(FIRST_SHARE - SHARE)} больше. "
           f"В этом городе за 30 заказов это <b>{money(payout(base, per, mx, 30) * FIRST_SHARE / 100)} ₽</b> вместо {money(payout(b, p, x, 30))} ₽.\n\n"
           "<i>Старт начисляется, когда курьер сделал 5 заказов за 20 дней после регистрации. "
           "Дальше — за каждый его заказ до 100-го. Суммы уже твои.</i>")
    kb = IK(inline_keyboard=[[IB(text="←", callback_data=f"rt:{(i-1)%n}"),
                              IB(text=city, callback_data="noop"),
                              IB(text="→", callback_data=f"rt:{(i+1)%n}")]])
    return txt, kb

@dp.message(F.text == B_RATES)
async def rates(m: Message):
    if not guard(m): return await need(m)
    txt, kb = rate_card(0)
    await m.answer(txt, reply_markup=kb)

@dp.callback_query(F.data.startswith("rt:"))
async def cb_rates(c: CallbackQuery):
    txt, kb = rate_card(int(c.data[3:]))
    await c.answer()
    if "Ставки" not in (c.message.text or ""):
        return await c.message.answer(txt, reply_markup=kb)
    try:
        await c.message.edit_text(txt, reply_markup=kb)
    except Exception:
        pass

@dp.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery):
    await c.answer()

HELP_KB = lambda: IK(inline_keyboard=[[RULES_BTN()]])

@dp.message(F.text == B_HELP)
async def support(m: Message):
    if SUPPORT:
        await m.answer(f"{E('help')}<b>Поддержка</b>\n\nПиши: {SUPPORT}", reply_markup=HELP_KB())
    else:
        await m.answer(E("help") + "<b>Поддержка</b>\n\nНапиши вопрос одним сообщением после /q\n\n<code>/q кандидат не видит анкету</code>",
                       reply_markup=HELP_KB())

@dp.callback_query(F.data == "relearn")
async def cb_relearn(c: CallbackQuery):
    await c.answer()
    if step_of(c.from_user.id) in ("done", "quiz"):
        await send_lesson(c.message, c.from_user.id, gate=False)

@dp.message(Command("q"))
async def question(m: Message, command: CommandObject):
    if not command.args:
        return await m.answer("Напиши вопрос после /q")
    await notify_admins(f"Вопрос от {m.from_user.full_name} @{m.from_user.username or '—'} · <code>{m.from_user.id}</code>\n\n{command.args}\n\nОтветить: <code>/say {m.from_user.id} текст</code>")
    await m.answer("Вопрос отправлен. Ответ придёт сюда.")

# ---------- вывод ----------
@dp.message(F.text == B_OUT)
async def withdraw(m: Message, state: FSMContext):
    if not guard(m): return await need(m)
    await state.clear()
    s = stats_for(m.from_user.id)
    await m.answer(f"{E('out')}<b>Вывод</b>\n\nК выводу: <b>{money(s['balance'])} ₽</b>\n"
                   f"Минимальная сумма — {money(MIN_PAYOUT)} ₽. Выплаты регулярные, по СБП.",
                   reply_markup=IK(inline_keyboard=[[IB(text="Вывести", callback_data="wd", icon_custom_emoji_id=EID("money"))]]))

@dp.callback_query(F.data == "wd")
async def cb_withdraw(c: CallbackQuery, state: FSMContext):
    if not guard(c):
        return await c.answer()
    s = stats_for(c.from_user.id)
    if s["balance"] < MIN_PAYOUT:
        return await c.answer(f"Недостаточно средств на балансе. Минимум для вывода — {money(MIN_PAYOUT)} ₽.", show_alert=True)
    await c.answer()
    await state.set_state(S.amount)
    await c.message.answer(f"К выводу: <b>{money(s['balance'])} ₽</b>\n\nНапиши сумму или «всё».")

@dp.message(S.amount)
async def wd_amount(m: Message, state: FSMContext):
    s = stats_for(m.from_user.id)
    t = (m.text or "").lower().replace(" ", "").replace("₽", "")
    amt = s["balance"] if t in ("всё", "все", "all") else (float(t) if t.replace(".", "", 1).isdigit() else 0)
    if amt < MIN_PAYOUT or amt > s["balance"] + 0.01:
        return await m.answer(f"Сумма от {money(MIN_PAYOUT)} до {money(s['balance'])} ₽. Отмена — /start")
    await state.update_data(amount=amt)
    await state.set_state(S.details)
    await m.answer("Куда перевести? Банк и номер телефона для СБП.\n\n<i>Например: Т-Банк, +7 900 000-00-00</i>")

@dp.message(S.details)
async def wd_details(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    ex("INSERT INTO payouts(user_id,amount,details,status,created) VALUES(?,?,?,?,?)",
       m.from_user.id, d["amount"], (m.text or "")[:200], "pending", int(time.time()))
    pid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    await m.answer(f"Заявка №{pid} на {money(d['amount'])} ₽ принята.\nВыплатим в ближайшую выплату — придёт уведомление.", reply_markup=menu_kb())
    await notify_admins(
        f"<b>Заявка №{pid}</b>\n{m.from_user.full_name} @{m.from_user.username or '—'}\n"
        f"Сумма: <b>{money(d['amount'])} ₽</b>\nРеквизиты: {m.text}",
        IK(inline_keyboard=[[IB(text="Оплачено", callback_data=f"p:ok:{pid}"),
                             IB(text="Отклонить", callback_data=f"p:no:{pid}")]]))

@dp.callback_query(F.data.startswith("p:"))
async def cb_payout(c: CallbackQuery):
    if not is_admin(c.from_user.id): return await c.answer()
    _, act, pid = c.data.split(":")
    p = q1("SELECT * FROM payouts WHERE id=?", int(pid))
    if not p or p["status"] != "pending":
        return await c.answer("Уже обработано")
    st = "paid" if act == "ok" else "rejected"
    ex("UPDATE payouts SET status=?, done=? WHERE id=?", st, int(time.time()), p["id"])
    await c.message.edit_text(c.message.html_text + ("\n\n— оплачено" if st == "paid" else "\n\n— отклонено"))
    try:
        await bot.send_message(p["user_id"], f"Выплата №{p['id']} на {money(p['amount'])} ₽ отправлена." if st == "paid"
                               else f"Заявка №{p['id']} отклонена, сумма вернулась на баланс. Вопросы — в «Поддержке».")
    except Exception:
        pass
    await c.answer()

# ---------- админ ----------
@dp.message(Command("admin"))
async def admin(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        if ADMIN_CODE and command.args == ADMIN_CODE:
            if not q1("SELECT 1 FROM users WHERE id=?", m.from_user.id):
                ex("INSERT INTO users(id,username,name,joined,rules) VALUES(?,?,?,?,1)",
                   m.from_user.id, m.from_user.username, m.from_user.full_name, int(time.time()))
            ex("UPDATE users SET is_admin=1, rules=1 WHERE id=?", m.from_user.id)
        else:
            return
    extra = "" if BACKUP_CHAT else (f"\n\n⚠️ Автобэкап базы выключен. Добавь в настройках хостинга переменную "
                                    f"<code>BACKUP_CHAT={m.from_user.id}</code> и перезапусти бота — "
                                    "тогда база не пропадёт при перезапусках.")
    await m.answer("<b>Админка</b>\n\nЧтобы обновить статистику — пришли сюда CSV из кабинета Яндекса (Лиды → Скачать CSV)." + extra,
                   reply_markup=ADMIN_KB)

@dp.callback_query(F.data.startswith("a:"))
async def cb_admin(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id): return await c.answer()
    a = c.data[2:]
    await c.answer()
    if a == "stats":
        n = q1("SELECT COUNT(*) n FROM users WHERE rules=1 AND is_admin=0")["n"]
        leads = q("SELECT * FROM leads")
        tot = sum(l["reward"] or 0 for l in leads)
        to_rec = 0
        for u in q("SELECT id FROM users WHERE rules=1"):
            st = stats_for(u["id"])
            to_rec += st["own"] + st["ref"]
        paid = q1("SELECT COALESCE(SUM(amount),0) s FROM payouts WHERE status='paid'")["s"]
        pend = q1("SELECT COALESCE(SUM(amount),0) s FROM payouts WHERE status='pending'")["s"]
        act = sum(1 for l in leads if (l["reward"] or 0) > 0)
        mine = tot * 0.94 - to_rec
        await c.message.answer(
            f"<b>Статистика</b>\n\nРекрутеров: {n}\nЛидов всего: {len(leads)}\nАктивных курьеров: {act}\n\n"
            f"Начислено Яндексом: <b>{money(tot)} ₽</b>\n"
            f"Налог 6%: {money(tot*0.06)} ₽\n"
            f"Рекрутерам (с бонусами и рефералкой): {money(to_rec)} ₽\n"
            f"Твоя часть после налога: <b>{money(mine)} ₽</b>\n\n"
            f"Выплачено рекрутерам: {money(paid)} ₽\nЖдут вывода: {money(pend)} ₽")
    elif a == "users":
        rows = q("SELECT * FROM users WHERE rules=1 AND is_admin=0 ORDER BY joined DESC LIMIT 40")
        if not rows:
            return await c.message.answer("Пока никого.")
        out = []
        for u in rows:
            s = stats_for(u["id"])
            out.append(f"{'×' if u['banned'] else '·'} {u['name']} @{u['username'] or '—'} <code>{u['id']}</code> "
                       f"[{u['utm'] or '—'}] — лидов {s['leads']}, акт. {s['active']}, баланс {money(s['balance'])} ₽")
        await c.message.answer("<b>Рекрутеры</b>\n\n" + "\n".join(out))
    elif a == "payouts":
        rows = q("SELECT p.*, u.name, u.username FROM payouts p JOIN users u ON u.id=p.user_id WHERE status='pending'")
        if not rows:
            return await c.message.answer("Заявок нет.")
        for p in rows:
            await c.message.answer(
                f"<b>Заявка №{p['id']}</b>\n{p['name']} @{p['username'] or '—'}\nСумма: <b>{money(p['amount'])} ₽</b>\nРеквизиты: {p['details']}",
                reply_markup=IK(inline_keyboard=[[IB(text="Оплачено", callback_data=f"p:ok:{p['id']}"),
                                                  IB(text="Отклонить", callback_data=f"p:no:{p['id']}")]]))
    elif a == "links":
        free = q1("SELECT COUNT(*) n FROM links WHERE user_id IS NULL")["n"]
        used = q1("SELECT COUNT(*) n FROM links WHERE user_id IS NOT NULL")["n"]
        await state.set_state(S.addlinks)
        await c.message.answer(
            f"Ссылок: свободно {free}, выдано {used}.\n\n"
            "Чтобы добавить — пришли строки в формате:\n<code>utm-метка ссылка короткая_ссылка</code>\n"
            "(короткую можно не писать), по одной кампании на строку. Или /start для отмены.")
    elif a == "funnel":
        await c.message.answer(funnel_text())
    elif a == "stuck":
        await c.message.answer(stuck_text())
    elif a == "watch":
        on = setting("watch") == "0"
        setting("watch", "1" if on else "0")
        await c.message.answer("Слежка включена: буду присылать каждый шаг каждого человека." if on
                               else "Слежка выключена. Воронка и «Кто застрял» работают как раньше.")
    elif a == "help":
        await c.message.answer(
            "<b>Команды</b>\n\n"
            "• Прислать CSV лидов — обновить статистику и балансы\n"
            "• <code>/say ID текст</code> — ответить рекрутеру\n"
            "• <code>/all</code> — рассылка всем рекрутерам\n"
            "• <code>/warn ID</code> — предупреждение\n"
            "• <code>/ban ID</code> / <code>/unban ID</code>\n"
            "• <code>/bonus ID сумма комментарий</code> — ручная корректировка баланса (можно минус)\n"
            "• <code>/user ID</code> или <code>/user @ник</code> — карточка человека: шаг, источник, история\n"
            "• Ссылка с меткой источника: <code>t.me/БОТ?start=pvz</code> — метка видна в воронке\n\n"
            "Новые кампании: кабинет Яндекса → Кампании → «+» → название и UTM-метка (например r001), "
            "«Саморегистрация курьера» → Сохранить → скопировать ссылку и короткую.")

@dp.message(S.addlinks)
async def add_links(m: Message, state: FSMContext):
    await state.clear()
    added = 0
    for line in (m.text or "").splitlines():
        p = line.split()
        if len(p) >= 2 and p[1].startswith("http"):
            ex("INSERT OR IGNORE INTO links(utm,url,short) VALUES(?,?,?)", p[0], p[1], p[2] if len(p) > 2 else None)
            added += 1
    await m.answer(f"Добавлено ссылок: {added}")

def _find(headers, *keys):
    for i, h in enumerate(headers):
        hl = h.lower()
        if any(k in hl for k in keys):
            return i
    return None

def parse_csv(raw: bytes):
    for enc in ("utf-8-sig", "cp1251"):
        try:
            text = raw.decode(enc); break
        except UnicodeDecodeError:
            continue
    dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
    rows = list(csv.reader(io.StringIO(text), dialect))
    h = rows[0]
    ix = dict(utm=_find(h, "utm"), status=_find(h, "статус"), reg=_find(h, "регистр"),
              city=_find(h, "город"), first=_find(h, "имя"), last=_find(h, "фамил"),
              orders=_find(h, "кол-во заказ", "заказ"), reward=_find(h, "вознагр"),
              days=_find(h, "дней"), lid=_find(h, "id лида", "lead", "id курьера", "courier"))
    if ix["utm"] is None or ix["reward"] is None:
        raise ValueError("Не нашёл колонки «UTM campaign» и «Вознаграждение». Колонки: " + ", ".join(h))
    def g(r, k):
        i = ix[k]
        return r[i].strip() if i is not None and i < len(r) else ""
    def num(s):
        s = s.replace("\xa0", "").replace(" ", "").replace("₽", "").replace(",", ".")
        try: return float(s)
        except ValueError: return 0.0
    out = []
    for r in rows[1:]:
        if not any(r): continue
        name = f"{g(r,'first')} {g(r,'last')}".strip()
        key = g(r, "lid") or "|".join([g(r, "reg"), name, g(r, "city"), g(r, "utm")])
        out.append(dict(key=key, utm=g(r, "utm"), status=g(r, "status"), reg=g(r, "reg"), city=g(r, "city"),
                        name=name, orders=int(num(g(r, "orders"))), reward=num(g(r, "reward")), days=g(r, "days")))
    return out

@dp.message(F.document)
async def got_csv(m: Message):
    if not is_admin(m.from_user.id): return
    f = await bot.download(m.document)
    try:
        rows = parse_csv(f.read())
    except Exception as e:
        return await m.answer(f"Не смог прочитать файл: {e}")
    now = int(time.time())
    owner = {u["utm"]: u for u in q("SELECT * FROM users WHERE utm IS NOT NULL")}
    before = {}
    for u in q("SELECT id FROM users WHERE rules=1"):
        st = stats_for(u["id"])
        before[u["id"]] = (st["own"], st["ref"], st["first_done"])
    first_before_any = {uid: v[2] for uid, v in before.items()}
    ref_told = set()
    events = {}          # uid -> [строки]
    def ev(uid, line):
        events.setdefault(uid, []).append(line)
    for r in rows:
        old = q1("SELECT * FROM leads WHERE key=?", r["key"])
        activated = old["activated"] if old else None
        if r["reward"] > 0 and not activated:
            activated = now
        ex("""INSERT INTO leads(key,utm,status,reg,city,name,orders,reward,days_left,updated,activated) VALUES(?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(key) DO UPDATE SET utm=excluded.utm,status=excluded.status,orders=excluded.orders,
              reward=excluded.reward,days_left=excluded.days_left,updated=excluded.updated,activated=excluded.activated""",
           r["key"], r["utm"], r["status"], r["reg"], r["city"], r["name"], r["orders"], r["reward"], r["days"], now, activated)
        u = owner.get(r["utm"])
        if not u:
            continue
        nm = (r["name"] or "Кандидат").split()[0]
        city = r["city"] or ""
        o_old = (old["orders"] or 0) if old else 0
        rw_old = (old["reward"] or 0) if old else 0
        where = f" ({city})" if city else ""
        if not old:
            if r["reward"] > 0:
                ev(u["id"], f"{E('ok')}<b>{nm}</b>{where} зарегистрировался по твоей ссылке и уже сделал 5 заказов — курьер засчитан.")
            elif r["orders"] > 0:
                ev(u["id"], f"{E('fire')}<b>{nm}</b>{where} зарегистрировался по твоей ссылке и вышел на заказы — уже {r['orders']}.")
            else:
                ev(u["id"], f"{E('new')}Новая регистрация по твоей ссылке: <b>{nm}</b>{where}. "
                            f"Теперь кандидату нужно сделать 5 заказов за 20 дней.")
        elif rw_old == 0 and r["reward"] > 0:
            ev(u["id"], f"{E('ok')}<b>{nm}</b> сделал 5 заказов — курьер засчитан. Дальше ты получаешь за каждый его заказ.")
        elif o_old == 0 and r["orders"] > 0:
            ev(u["id"], f"{E('fire')}<b>{nm}</b> вышел на первые заказы — уже {r['orders']}.")
        if (rw_old == 0 and r["reward"] > 0 and u["ref_by"] and r["orders"] < REF_ORDERS
                and not first_before_any.get(u["id"]) and u["id"] not in ref_told):
            ref_told.add(u["id"])
            fname = (u["name"] or "друга").split()[0]
            ev(u["ref_by"], f"{E('fire')}У твоего друга <b>{fname}</b> засчитан первый курьер. "
                            f"Когда его курьер сделает {REF_ORDERS} заказов, тебе придёт {money(REF_BONUS)} ₽.")
        try:
            days = int(float(str(r["days"]).replace(",", ".")))
        except ValueError:
            days = None
        nudged = old["nudged"] if old else 0
        if days is not None and 0 < days <= 3 and r["orders"] < 5 and not nudged:
            ev(u["id"], f"{E('warn')}<b>{nm}</b>: осталось {days} дн., заказов {r['orders']} из 5. "
                        f"Напиши ему сейчас — иначе курьер не засчитается.")
            ex("UPDATE leads SET nudged=1 WHERE key=?", r["key"])
    # деньги
    notified = 0
    for uid, (own0, ref0, first0) in before.items():
        st = stats_for(uid)
        d_own, d_ref = st["own"] - own0, st["ref"] - ref0
        if d_own >= 1:
            line = f"{E('money')}Начислено <b>+{money(d_own)} ₽</b> за твоих курьеров."
            if st["first_done"] and not first0:
                line += f"\n{E('gift')}Это твой первый курьер — за него ты получаешь <b>+{fmt_pct(FIRST_SHARE - SHARE)}</b> сверху."
            ev(uid, line)
        if d_ref >= 1:
            ev(uid, f"{E('gift')}Бонус за друга: <b>+{money(d_ref)} ₽</b> — курьер твоего друга сделал {REF_ORDERS} заказов.")
        if d_own >= 1 or d_ref >= 1:
            ev(uid, f"К выводу: <b>{money(st['balance'])} ₽</b>")
    for uid, lines in events.items():
        notified += 1
        try:
            await bot.send_message(uid, "\n\n".join(lines))
            await asyncio.sleep(0.05)
        except Exception:
            pass
    with_utm = sum(1 for r in rows if r["utm"])
    setting("last_csv", now)
    setting("reminded", "")
    await m.answer(f"Загружено лидов: {len(rows)} (с UTM-меткой: {with_utm}).\nРекрутеров с уведомлениями: {notified}.")

@dp.message(Command("emoji"))
async def emoji_list(m: Message):
    if not is_admin(m.from_user.id): return
    lines = [f"<code>{k}</code> — {v} {E(k) or '(нет)'}" for k, v in EMOJI_KEYS.items()]
    await m.answer("<b>Премиум-эмодзи</b>\n\n" + "\n".join(lines) +
                   "\n\nЧтобы поставить: отправь <code>/setemoji ключ</code> и сразу за ним нужный премиум-эмодзи.\n"
                   "Пример: <code>/setemoji cab</code> 💼\nУбрать: <code>/setemoji cab -</code>")

@dp.message(Command("setemoji"))
async def emoji_set(m: Message, command: CommandObject):
    global EMO
    if not is_admin(m.from_user.id): return
    parts = (command.args or "").split()
    key = parts[0] if parts else ""
    if key not in EMOJI_KEYS:
        return await m.answer("Ключи: " + ", ".join(EMOJI_KEYS))
    if len(parts) > 1 and parts[1] == "-":
        EMO.pop(key, None)
    else:
        ent = [e for e in (m.entities or []) if e.type == "custom_emoji"]
        if not ent:
            return await m.answer("Не вижу премиум-эмодзи в сообщении.")
        e = ent[0]
        alt = m.text.encode("utf-16-le")[e.offset*2:(e.offset+e.length)*2].decode("utf-16-le")
        EMO[key] = [e.custom_emoji_id, alt]
    json.dump(EMO, open(EMOJI_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    await m.answer(f"Готово: {key} {E(key)}", reply_markup=menu_kb())

@dp.message(F.entities.func(lambda es: any(e.type == "custom_emoji" for e in es)))
async def emoji_ids(m: Message):
    if not is_admin(m.from_user.id): return
    out = []
    for e in m.entities:
        if e.type == "custom_emoji":
            out.append(f'<tg-emoji emoji-id="{e.custom_emoji_id}">⭐</tg-emoji>  <code>{e.custom_emoji_id}</code>')
    await m.answer("\n".join(out))

def _uid_old(args):
    try: return int((args or "").split()[0])
    except (ValueError, IndexError): return None

def _uid(args):
    a = (args or "").strip().split()
    if not a: return None
    if a[0].lstrip("-").isdigit(): return int(a[0])
    r = q1("SELECT id FROM users WHERE lower(username)=?", a[0].lstrip("@").lower())
    return r["id"] if r else None

@dp.message(Command("say"))
async def say(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id): return
    uid = _uid(command.args)
    if not uid: return await m.answer("/say ID текст")
    txt = command.args.split(maxsplit=1)[1] if len(command.args.split(maxsplit=1)) > 1 else ""
    await bot.send_message(uid, f"<b>Поддержка</b>\n{txt}")
    await m.answer("Отправлено.")

@dp.message(Command("warn", "ban", "unban"))
async def moderation(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id): return
    uid = _uid(command.args)
    if not uid: return await m.answer(f"/{command.command} ID")
    if command.command == "warn":
        ex("UPDATE users SET warns=warns+1 WHERE id=?", uid)
        await bot.send_message(uid, "<b>Предупреждение</b> за нарушение правил. Следующее нарушение — блокировка без выплаты начислений. Перечитай правила: " + T.RULES_URL)
    elif command.command == "ban":
        ex("UPDATE users SET banned=1 WHERE id=?", uid)
        await bot.send_message(uid, "Доступ закрыт за нарушение правил.")
    else:
        ex("UPDATE users SET banned=0 WHERE id=?", uid)
    await m.answer("Готово.")

@dp.message(Command("bonus"))
async def bonus(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id): return
    p = (command.args or "").split(maxsplit=2)
    try:
        uid, amt = int(p[0]), float(p[1])
    except (ValueError, IndexError):
        return await m.answer("/bonus ID сумма комментарий")
    ex("INSERT INTO adjust(user_id,amount,note,created) VALUES(?,?,?,?)", uid, amt, p[2] if len(p) > 2 else "", int(time.time()))
    await m.answer("Готово.")

@dp.message(Command("user"))
async def user_info(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id): return
    uid = _uid(command.args)
    u = q1("SELECT * FROM users WHERE id=?", uid) if uid else None
    if not u: return await m.answer("Не нашёл")
    s = stats_for(uid)
    ev = q("SELECT * FROM events WHERE user_id=? ORDER BY id DESC LIMIT 12", uid)
    hist = "\n".join(f"{fmt_t(e['at'])}  {EV_TEXT.get(e['ev'], e['ev'])}{(' — ' + e['info']) if e['info'] else ''}"
                     for e in reversed(ev)) or "—"
    await m.answer(f"<b>{u['name']}</b> @{u['username'] or '—'} · <code>{uid}</code>\n"
                   f"Источник: {u['src'] or '—'} · пришёл {fmt_t(u['joined'])}\n"
                   f"Шаг: <b>{STEP_NAME.get(step_of(uid), step_of(uid))}</b> · последняя активность {ago(u['last_act'] or u['joined'])}\n"
                   f"Тест: {min(u['quiz'] or 0, len(T.QUIZ))}/{len(T.QUIZ)}, ошибок сейчас {u['quiz_err'] or 0} · напоминаний {u['nudge_n'] or 0}\n"
                   f"UTM: {u['utm'] or '—'} · предупреждений: {u['warns']}\n"
                   f"Лидов: {s['leads']}, активных: {s['active']}, заказов: {s['orders']}\n"
                   f"Заработано: {money(s['earned'])} ₽, выплачено: {money(s['paid'])} ₽, баланс: {money(s['balance'])} ₽\n\n"
                   f"<b>История</b>\n{hist}")

@dp.message(Command("all"))
async def all_start(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id): return
    await state.set_state(S.broadcast)
    await m.answer("Пришли сообщение для рассылки всем рекрутерам (или /start для отмены).")

@dp.message(S.broadcast)
async def all_send(m: Message, state: FSMContext):
    await state.clear()
    ok = 0
    for u in q("SELECT id FROM users WHERE rules=1 AND banned=0 AND is_admin=0"):
        try:
            await m.copy_to(u["id"]); ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await m.answer(f"Разослано: {ok}")

async def reminder_loop():
    """раз в день напоминает админу залить свежий CSV"""
    while True:
        try:
            msk = datetime.utcfromtimestamp(time.time() + 3 * 3600)
            today = msk.strftime("%Y-%m-%d")
            if msk.strftime("%H:%M") >= REMIND_AT and setting("reminded") != today:
                last = setting("last_csv")
                fresh = last and time.time() - float(last) < 12 * 3600
                if not fresh:
                    await notify_admins("Пора обновить статистику: кабинет Яндекса → Лиды → период «за всё время» → "
                                        "Скачать CSV → пришли файл сюда. Рекрутеры получат уведомления сами.")
                setting("reminded", today)
        except Exception as e:
            logging.warning("reminder: %s", e)
        await asyncio.sleep(60)

async def make_backup(force=False):
    if not BACKUP_CHAT:
        return False
    from aiogram.types import BufferedInputFile
    db.commit()
    snap = sqlite3.connect(":memory:")
    db.backup(snap)
    data = snap.serialize() if hasattr(snap, "serialize") else open(DB, "rb").read()
    snap.close()
    import hashlib
    hs = hashlib.md5()
    for line in db.iterdump():
        if "backup_msg" in line or "backup_hash" in line:
            continue
        hs.update(line.encode())
    h = hs.hexdigest()
    if not force and setting("backup_hash") == h:
        return False
    msg = await bot.send_document(int(BACKUP_CHAT), BufferedInputFile(data, filename="hrbot.db"),
                                  caption=f"Бэкап базы · {datetime.now().strftime('%d.%m %H:%M')}",
                                  disable_notification=True)
    try:
        await bot.pin_chat_message(int(BACKUP_CHAT), msg.message_id, disable_notification=True)
    except Exception as e:
        logging.warning("pin backup: %s", e)
    old = setting("backup_msg")
    if old:
        try: await bot.delete_message(int(BACKUP_CHAT), int(old))
        except Exception: pass
    setting("backup_msg", msg.message_id)
    setting("backup_hash", h)
    return True

async def backup_loop():
    while True:
        try:
            await make_backup()
        except Exception as e:
            logging.warning("backup: %s", e)
        await asyncio.sleep(600)   # каждые 10 минут, если что-то изменилось

@dp.message(Command("backup"))
async def cmd_backup(m: Message):
    if not is_admin(m.from_user.id): return
    if not BACKUP_CHAT:
        return await m.answer(f"Автобэкап выключен. В настройках хостинга добавь переменную\n"
                              f"<code>BACKUP_CHAT={m.from_user.id}</code>\nи перезапусти бота.")
    await make_backup(force=True)
    await m.answer("Бэкап сохранён и закреплён в чате.")

STEP_NAME = {"start": "не принял правила", "sub": "подписка на канал", "learn": "обучение",
             "quiz": "тест", "group": "вступление в группу", "done": "работает"}

def fmt_t(ts):
    return datetime.utcfromtimestamp((ts or 0) + 3 * 3600).strftime("%d.%m %H:%M") if ts else "—"

def ago(ts):
    if not ts: return "—"
    d = int(time.time() - ts)
    if d < 3600: return f"{d // 60} мин назад"
    if d < 86400: return f"{d // 3600} ч назад"
    return f"{d // 86400} дн назад"

def funnel_text():
    us = q("SELECT * FROM users WHERE is_admin=0")
    if not us: return "Пока никого."
    def block(rows):
        n = len(rows)
        st = [step_of(u["id"]) for u in rows]
        order = ["start", "sub", "learn", "quiz", "group", "done"]
        idx = {k: i for i, k in enumerate(order)}
        reached = lambda k: sum(1 for x in st if idx[x] > idx[k] or (k == "done" and x == "done"))
        leads = sum(1 for u in rows if stats_for(u["id"])["leads"] > 0)
        lines = [("Нажали /start", n), ("Приняли правила", reached("start")), ("Подписались", reached("sub")),
                 ("Прошли обучение", reached("learn")), ("Сдали тест", reached("quiz")),
                 ("Вступили в группу и получили ссылку", reached("group")), ("Привели хотя бы 1 кандидата", leads)]
        out = []; prev = None
        for name, v in lines:
            pct = f" ({round(v / prev * 100)}% от прошлого)" if prev else ""
            out.append(f"{name}: <b>{v}</b>{pct}"); prev = v or None
        return "\n".join(out)
    txt = "<b>Воронка</b>\n\n" + block(us)
    srcs = {}
    for u in us: srcs.setdefault(u["src"] or "без метки", []).append(u)
    if len(srcs) > 1 or "без метки" not in srcs:
        txt += "\n\n<b>По источникам</b>"
        for k, rows in sorted(srcs.items(), key=lambda x: -len(x[1])):
            done = sum(1 for u in rows if step_of(u["id"]) == "done")
            txt += f"\n{k}: пришло {len(rows)}, дошли до ссылки {done}"
    return txt

def stuck_text():
    rows = [u for u in q("SELECT * FROM users WHERE is_admin=0 AND banned=0 ORDER BY joined DESC")
            if step_of(u["id"]) != "done"][:30]
    if not rows: return "Никто не застрял — все дошли до ссылки."
    out = [f"• {u['name'] or '—'} @{u['username'] or '—'} <code>{u['id']}</code> — <b>{STEP_NAME[step_of(u['id'])]}</b>, "
           f"{ago(u['last_act'] or u['joined'])}, напоминаний {u['nudge_n'] or 0}" for u in rows]
    return "<b>Кто застрял</b> (последние 30)\n\n" + "\n".join(out) + "\n\nПодробно: /user ID"

# ---------- напоминания тем, кто не дошёл до конца ----------
NUDGE_HOURS = [float(x) for x in os.environ.get("NUDGE_HOURS", "1,6,24,72").split(",") if x.strip()]
WORK_NUDGE_HOURS = [float(x) for x in os.environ.get("WORK_NUDGE_HOURS", "24,72").split(",") if x.strip()]

def nudge_text(st, n, uid):
    left = len(T.QUIZ) - min(q1("SELECT quiz FROM users WHERE id=?", uid)["quiz"] or 0, len(T.QUIZ))
    mp = max_pay()
    variants = {
        "start": [f"Ты остановился в одном шаге от старта 👀\n\nПрими правила — и уже через 10 минут у тебя будет своя ссылка, "
                  f"по которой можно зарабатывать до <b>{mp} ₽</b> за одного курьера.",
                  "Твоё место в DELINE всё ещё свободно. Другие рекрутеры уже приводят людей и получают выплаты — а ты ещё даже не начал."],
        "sub":   ["Ты так и не подписался на канал DELINE — без этого обучение не откроется. Это один клик 👇",
                  "Обучение уже ждёт тебя, осталось только подписаться на канал. Не теряй время — другие уже зарабатывают."],
        "learn": [f"Ты ещё не прошёл обучение 📺\n\nВсего 5 минут — и ты будешь знать, как зарабатывать до <b>{mp} ₽</b> за одного курьера.",
                  "Ты ещё не начал зарабатывать — а всё, что для этого нужно, в 5-минутном видео. Посмотри его сегодня."],
        "quiz":  [f"Ты не дошёл до конца теста 🧠\n\nНичего страшного — можно пробовать сколько угодно раз. Осталось вопросов: <b>{left}</b>.",
                  f"Тест — последнее, что отделяет тебя от своей ссылки. Осталось <b>{left}</b> вопр. — давай добьём."],
        "group": ["Остался последний шаг — вступить в группу 👥\n\nСразу после этого получишь личную ссылку и сможешь начать зарабатывать.",
                  "Ты в шаге от своей ссылки. Вступи в группу — и начинай приводить людей."],
        "work":  ["У тебя уже есть ссылка, но пока ни одного кандидата 🤔\n\nОткрой «Тексты» — там готовые сообщения. "
                  "Скопируй и отправь в пару чатов с подработкой, этого хватит для первых откликов.",
                  "Ты ещё не начал зарабатывать. Первый курьер — это самое сложное, дальше проще. "
                  "Возьми готовый текст в «Тексты» и разошли в 3–5 чатов сегодня."],
    }
    return variants[st][n % 2]

def nudge_kb(st):
    if st == "work":
        return None
    return IK(inline_keyboard=[[IB(text="Продолжить", callback_data="resume", icon_custom_emoji_id=EID("brand"))]])

@dp.callback_query(F.data == "resume")
async def cb_resume(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await track(c.from_user.id, "back")
    st = step_of(c.from_user.id)
    if st == "start":
        return await c.message.answer(E("brand") + T.WELCOME.format(max_pay=max_pay(), E_money=E("money") or "— "),
                   reply_markup=IK(inline_keyboard=[[RULES_BTN()],
                                                    [IB(text="Принимаю правила — начать", callback_data="agree", icon_custom_emoji_id=EID("brand"))]]))
    if st == "done":
        return await home(c.message)
    await need(c.message, state, user=c.from_user)

async def nudge_loop():
    await asyncio.sleep(30)
    while True:
        try:
            now = time.time()
            for u in q("SELECT * FROM users WHERE is_admin=0 AND banned=0 AND COALESCE(nudge_n,0) < 90"):
                st = step_of(u["id"]); n = u["nudge_n"] or 0
                if st == "done":
                    if stats_for(u["id"])["leads"] > 0: continue
                    sched, kind = WORK_NUDGE_HOURS, "work"
                    d = q1("SELECT at FROM events WHERE user_id=? AND ev='done' ORDER BY id DESC LIMIT 1", u["id"])
                    base = d["at"] if d else (u["last_act"] or u["joined"])
                else:
                    sched, kind = NUDGE_HOURS, st
                    base = u["last_act"] or u["joined"]
                if n >= len(sched) or now - (base or now) < sched[n] * 3600:
                    continue
                ln = q1("SELECT at FROM events WHERE user_id=? AND ev='nudge' ORDER BY id DESC LIMIT 1", u["id"])
                gap = (sched[n] - (sched[n - 1] if n else 0)) * 3600 * 0.9
                if ln and now - ln["at"] < gap:
                    continue
                try:
                    await bot.send_message(u["id"], nudge_text(kind, n, u["id"]), reply_markup=nudge_kb(kind))
                    ex("UPDATE users SET nudge_n=? WHERE id=?", n + 1, u["id"])
                    await track(u["id"], "nudge", f"№{n + 1}, шаг: {STEP_NAME.get(st, st)}")
                except Exception as e:
                    if "blocked" in str(e).lower() or "deactivated" in str(e).lower():
                        ex("UPDATE users SET nudge_n=99 WHERE id=?", u["id"])
                        await track(u["id"], "blocked")
                    else:
                        logging.warning("nudge %s: %s", u["id"], e)
                await asyncio.sleep(0.1)
        except Exception as e:
            logging.warning("nudge loop: %s", e)
        await asyncio.sleep(300)

async def main():
    logging.basicConfig(level=logging.INFO)
    asyncio.create_task(reminder_loop())
    asyncio.create_task(backup_loop())
    asyncio.create_task(nudge_loop())
    await bot.set_my_commands([])
    print("Бот запущен. Остановить — Ctrl+C")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
