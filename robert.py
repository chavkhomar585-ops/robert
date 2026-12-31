# -*- coding: utf-8 -*-
"""رابرت: ربات بازی‌های گروه روبیکا (فعال/غیرفعال با دستور ادمین)"""
import os, re, zlib, time, json, hmac, secrets, hashlib, base64, sqlite3, threading, logging
from concurrent.futures import ThreadPoolExecutor
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

E = os.environ.get
TOKEN = os.environ["RUBIKA_TOKEN"]
API = f"https://botapi.rubika.ir/v3/{TOKEN}/"
OWNER_CODE = E("OWNER_CODE", "")
NAME = E("BOT_NAME", "رابرت")
PUBLIC = E("PUBLIC_URL", "").rstrip("/")
ORDER = [x.strip() for x in E("AI_ORDER", "groq,gemini,openai").split(",")]
KEYS = {"gemini": E("GEMINI_API_KEY"), "openai": E("OPENAI_API_KEY"), "groq": E("GROQ_API_KEY")}
MODELS = {"gemini": E("GEMINI_MODEL", "gemini-3.8-flash"), "openai": E("OPENAI_MODEL", "gpt-6-luna"),
          "groq": E("GROQ_MODEL", "openai/gpt-oss-120b")}
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("robert")

# ---------- دیتابیس ----------
con = sqlite3.connect(E("DB_PATH", "robert.db"), check_same_thread=False)
lock = threading.RLock()
con.executescript("""
CREATE TABLE IF NOT EXISTS users(uid TEXT PRIMARY KEY,name TEXT);
CREATE TABLE IF NOT EXISTS msgs(chat TEXT,mid TEXT,uid TEXT,PRIMARY KEY(chat,mid));
CREATE TABLE IF NOT EXISTS roles(chat TEXT,uid TEXT,role TEXT,PRIMARY KEY(chat,uid,role));
CREATE TABLE IF NOT EXISTS gamecfg(chat TEXT,kind TEXT,enabled INT,PRIMARY KEY(chat,kind));
CREATE TABLE IF NOT EXISTS games(id INTEGER PRIMARY KEY AUTOINCREMENT,chat TEXT,start INT,end INT,active INT,admin TEXT,kind TEXT);
CREATE TABLE IF NOT EXISTS scores(gid INT,uid TEXT,name TEXT,best INT DEFAULT 0,plays INT DEFAULT 0,at INT,flags INT DEFAULT 0,PRIMARY KEY(gid,uid));
CREATE TABLE IF NOT EXISTS plays_log(gid INT,uid TEXT,at INT,el REAL,g INT,o INT,score INT,ok INT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v TEXT);
""")

def db(q, *a):
    with lock:
        rows = con.execute(q, a).fetchall()
        con.commit()
        return rows

def kv_get(k):
    r = db("SELECT v FROM kv WHERE k=?", k)
    return r[0][0] if r else None

def kv_put(k, v):
    db("INSERT OR REPLACE INTO kv VALUES(?,?)", k, v)

# ---------- روبیکا ----------
def api(method, **data):
    try:
        j = requests.post(API + method, json=data, timeout=(8, 40)).json()
        if j.get("status", "OK") != "OK":
            log.warning("%s: %s", method, j)
            return None
        return j.get("data", j)
    except Exception as e:
        log.warning("%s failed: %s", method, type(e).__name__)  # بدون چاپ توکن
        return None

def send(chat, text, reply=None):
    d = {"chat_id": chat, "text": text[:4000]}
    if reply:
        d["reply_to_message_id"] = reply
    result = api("sendMessage", **d)
    if result is None:
        log.error("ارسال پیام ناموفق بود. chat=%s", chat)
    else:
        log.info("پاسخ با موفقیت ارسال شد. chat=%s", chat)
    return result

TR = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩يكأ", "01234567890123456789یکا")

def norm(t):
    return re.sub(r"\s+", " ", (t or "").translate(TR).replace("\u200c", " ")).strip()

# ---------- هوش مصنوعی (فقط برای ناظر امتیازها) ----------
down = {}

def ai(system, text):
    for p in ORDER:
        if not KEYS.get(p) or down.get(p, 0) > time.time():
            continue
        try:
            if p == "gemini":
                j = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{MODELS[p]}:generateContent",
                                  headers={"x-goog-api-key": KEYS[p]}, timeout=(5, 45), json={
                                      "system_instruction": {"parts": [{"text": system}]},
                                      "contents": [{"role": "user", "parts": [{"text": text}]}]}).json()
                out = "".join(x.get("text", "") for x in j["candidates"][0]["content"]["parts"] if not x.get("thought"))
            elif p == "openai":
                j = requests.post("https://api.openai.com/v1/responses", headers={"Authorization": "Bearer " + KEYS[p]},
                                  timeout=(5, 45), json={"model": MODELS[p], "instructions": system, "input": text}).json()
                out = "".join(c.get("text", "") for i in j["output"] if i["type"] == "message"
                              for c in i["content"] if c["type"] == "output_text")
            else:
                j = requests.post("https://api.groq.com/openai/v1/chat/completions",
                                  headers={"Authorization": "Bearer " + KEYS[p]}, timeout=(5, 45), json={
                                      "model": MODELS[p], "reasoning_effort": "low",
                                      "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]}).json()
                out = j["choices"][0]["message"]["content"]
            if out:
                return re.sub(r"[*#`_~|>]+", "", out).strip()
        except Exception as e:
            down[p] = time.time() + 120
            log.warning("AI %s: %s", p, str(e)[:150])
    return None

# ---------- کاربر و نقش ----------
def pname(uid):
    r = db("SELECT name FROM users WHERE uid=?", uid)
    return r[0][0] if r and r[0][0] else "بازیکن " + uid[-4:]

def learn_user(uid):
    """اسم کاربر را یک بار از روبیکا می‌گیرد (اگر نشد، با «ثبت نام» خودش می‌گذارد)."""
    if db("SELECT 1 FROM users WHERE uid=?", uid):
        return
    name = "بازیکن " + uid[-4:]
    db("INSERT OR IGNORE INTO users VALUES(?,?)", uid, name)

def is_owner(uid):
    return uid == kv_get("owner")

def is_admin(chat, uid):
    return is_owner(uid) or bool(db("SELECT 1 FROM roles WHERE chat=? AND uid=? AND role='admin'", chat, uid))

# ---------- بازی‌ها ----------
PLAY_SEC = 30
GSECRET = hashlib.sha256(("game" + TOKEN).encode()).digest()
PLAYS = {}
ANNOUNCED = {}
KINDS = {"نئون": ("neon", "دوئل نئون", 20)}  # اسم فارسی: (کد، عنوان، حداقل ثانیه‌ی باقی‌مانده برای شروع)
TITLE = {v[0]: v[1] for v in KINDS.values()}
MINLEFT = {v[0]: v[2] for v in KINDS.values()}

GAMES_B64 = {
    "neon": (
        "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"
        "DGsXSkEZevOF7h/suPs2UzYUx7mHE3e4j4f2FZvT/EAmwF+oHRUMeJDTnu07ttgmi6jgzTbqUZHM7WX8eRt0zwNKgwAPchazHW+0"
        "aOM1QrPR1bE7GTWiynltBs5EkU1AfSlg3Itz5AyvetOpPeP4VmksQhJJYV75TPOUax8h0TGKfsQjQe7yMDuBCmt5F9U5vl+WvvLT"
        "5VdR5F5EZDwPSK1ZlH8yjVG2fuZiNLVOFC3ZI3ZTWCldysk8hb4q69irNZ81toCKJkyNfdPh98AqOWU4HZVm4mS2BJRU5+GMG8Ld"
        "w7i9l+KmGeXjFYcYqQCLNfKb9zqGll7Faw4V9gQ1hnbxms+gr2PEd/xU+RCIEqmOTqF8AiRzUm8+o5qfHgAqWfUV8urJFlh1a6E6"
        "kaxiK4l8pU4E+5hFwWK0JWNwIZEcaXCoEatazuTkrWhzqUGigN57GO9O6zc7tAyLtVAkIguN3SFHR54pSRAt0Se1Km6QCuRexokZ"
        "JqvC6RluUnSw7yzKcvQ4bSjEKP9VdG0AtSt4flUpp0i6+72BV0QmKei4DZLtd+LZo5x1f6URRfyckzi4+LZIlp4UWhFNnrp4MeLO"
        "nn44dkNn7W2M2rup7Xj+yPH5B39lGkwUOSPdOppoc72j8fsULbxPcdfD+y29yUi8WdGimxU/JxX3Htk88QDIJvruw//2T2hFcbsg"
        "x5QiD20/qR6ZVFgTqpzyLCXaN5/jhYpixYvaN6fysySN2QNKI312l93kWE/PbenUsnyFlJsnSVwoVMzLZ1iY7T2bR37wTESW3FfF"
        "L6QoaP8YTWoPHvbJ3xVj4fJaMPTdebh94fIaaif4OQ6nk+3/C/ux2i0="
    ),
}

def page_html(kind):
    return zlib.decompress(base64.b64decode(GAMES_B64[kind])).decode("utf-8")

def enabled(chat, kind):
    r = db("SELECT enabled FROM gamecfg WHERE chat=? AND kind=?", chat, kind)
    return bool(r and r[0][0])

def gsig(gid, uid):
    return hmac.new(GSECRET, f"{gid}|{uid}".encode(), hashlib.sha256).hexdigest()[:20]

def active_game(chat):
    r = db("SELECT id,end,kind FROM games WHERE chat=? AND active=1 AND end>?", chat, time.time())
    return r[0] if r else None

def board(gid):
    rows = db("SELECT name,best FROM scores WHERE gid=? AND best>0 AND flags<3 ORDER BY best DESC, at ASC LIMIT 10", gid)
    medal = ["🥇", "🥈", "🥉"]
    return "\n".join(f"{medal[i] if i < 3 else str(i + 1) + '.'} {r[0]} — {r[1]} امتیاز" for i, r in enumerate(rows)) \
        or "کسی امتیازی نگرفت."

def suspects(gid):
    out = {}
    for (uid,) in db("SELECT DISTINCT uid FROM plays_log WHERE gid=?", gid):
        rows = db("SELECT el,g,o,ok FROM plays_log WHERE gid=? AND uid=? ORDER BY at", gid, uid)
        why, bad = [], sum(1 for r in rows if not r[3])
        fast = sum(1 for r in rows if r[3] and r[1] == 5 and r[0] < 25)
        els = [r[0] for r in rows if r[3]]
        if bad:
            why.append(f"{bad} امتیاز نامعتبر")
        if fast >= 2:
            why.append(f"{fast} برد ۵ گله خیلی سریع (زیر ۲۵ ثانیه)")
        if len(els) >= 4 and max(els) - min(els) < 2:
            why.append(f"{len(els)} دور با زمان تقریباً یکسان")
        if why:
            out[uid] = (pname(uid), "، ".join(why), len(rows))
    return out

def supervise(gid, final=False):
    sus = suspects(gid)
    seen = ANNOUNCED.setdefault(gid, set())
    new = {u: v for u, v in sus.items() if final or u not in seen}
    if not new:
        return ""
    seen.update(new)
    lines = "\n".join(f"- {v[0]}: {v[1]} (از {v[2]} دور)" for v in new.values())
    note = ai("تو «رابرت» ناظر بازی گروه هستی. فارسی خودمانی، کوتاه (حداکثر ۳ جمله). بدون اتهام قطعی؛ بگو «مشکوک به» و ادمین تصمیم می‌گیره.",
              "این بازیکن‌ها در بازی دوئل نئون مشکوک شدن. یه اعلام کوتاه برای گروه بنویس:\n" + lines)
    return "🕵️ نظارت رابرت (هوش مصنوعی)\n" + (note or "این بازیکن‌ها مشکوک به امتیاز غیرعادی هستن:\n" + lines) \
        + "\n\nادمین با ریپلای روی پیام شخص می‌تونه بنویسه «رد صلاحیت»."

def finish(chat, gid):
    db("UPDATE games SET active=0 WHERE id=?", gid)
    for u in suspects(gid):  # چند امتیاز جعلی = حذف خودکار
        if db("SELECT COUNT(*) FROM plays_log WHERE gid=? AND uid=? AND ok=0", gid, u)[0][0] >= 3:
            db("UPDATE scores SET flags=99 WHERE gid=? AND uid=?", gid, u)
    n = db("SELECT COUNT(*) FROM scores WHERE gid=? AND best>0", gid)[0][0]
    kind = (db("SELECT kind FROM games WHERE id=?", gid) or [("neon",)])[0][0]
    note = ""
    try:
        note = supervise(gid, final=True)
    except Exception:
        log.exception("final supervise")
    send(chat, f"🏁 بازی {TITLE.get(kind, '')} تموم شد!\n\n🏆 ۱۰ نفر برتر:\n{board(gid)}\n\n👥 تعداد بازیکن‌ها: {n}\nمرسی از همه 🎉"
         + (f"\n\n{note}" if note else ""))

def game_timer():
    while True:
        try:
            for gid, chat in db("SELECT id,chat FROM games WHERE active=1 AND end<=?", time.time() - 10):
                finish(chat, gid)
        except Exception:
            log.exception("game timer")
        time.sleep(4)

def watch_loop():
    while True:
        try:
            for gid, chat in db("SELECT id,chat FROM games WHERE active=1"):
                m = supervise(gid)
                if m:
                    send(chat, m)
        except Exception:
            log.exception("supervise")
        time.sleep(150)

def check(kind, el, body):
    try:
        a, b = int(body["g"]), int(body["o"])
        ok = el >= 10 and 0 <= a <= 5 and 0 <= b <= 5 and not (a == 5 and b == 5)
        return a * 10 + (30 if a > b else 0) if ok else None
    except (KeyError, TypeError, ValueError):
        return None

def game_api(gid, uid, sig, action, body):
    if not (gid.isdigit() and hmac.compare_digest(sig, gsig(gid, uid))):
        return {"ok": False, "msg": "لینک نامعتبره."}
    gid, now = int(gid), time.time()
    g = db("SELECT end,active,kind,chat FROM games WHERE id=?", gid)
    if not g or not g[0][1] or not enabled(g[0][3], g[0][2]):
        return {"ok": False, "msg": "بازی تموم شده یا غیرفعاله."}
    end, kind = g[0][0], g[0][2]
    if action == "begin":
        if end - now < MINLEFT.get(kind, 31):
            return {"ok": False, "msg": "زمان باقی‌مونده برای یه دور کافی نیست."}
        for k in [k for k, v in PLAYS.items() if now - v[2] > 900]:
            PLAYS.pop(k, None)
        pid = secrets.token_hex(8)
        PLAYS[pid] = (gid, uid, now)
        return {"ok": True, "pid": pid}
    pl = PLAYS.pop(str(body.get("pid")), None)
    if not pl or pl[:2] != (gid, uid):
        return {"ok": False, "msg": "این دور نامعتبره."}
    if now > end + 8:
        return {"ok": False, "msg": "زمان بازی تموم شده بود، امتیاز ثبت نشد."}
    sc = check(kind, now - pl[2], body)
    try:
        db("INSERT INTO plays_log VALUES(?,?,?,?,?,?,?,?)", gid, uid, int(now), now - pl[2],
           int(body.get("g") or 0), int(body.get("o") or 0), sc or 0, 1 if sc is not None else 0)
    except (TypeError, ValueError):
        pass
    if sc is None:
        db("INSERT INTO scores(gid,uid,name,at,flags) VALUES(?,?,?,?,1) ON CONFLICT(gid,uid) DO UPDATE SET flags=flags+1",
           gid, uid, pname(uid), int(now))
        return {"ok": False, "msg": "امتیاز نامعتبر بود و ثبت نشد."}
    db("INSERT INTO scores(gid,uid,name,best,plays,at) VALUES(?,?,?,?,1,?) ON CONFLICT(gid,uid) DO UPDATE SET "
       "plays=plays+1,name=?,at=CASE WHEN ?>best THEN ? ELSE at END,best=MAX(best,?)",
       gid, uid, pname(uid), sc, int(now), pname(uid), sc, int(now), sc)
    best, at = db("SELECT best,at FROM scores WHERE gid=? AND uid=?", gid, uid)[0]
    rank = db("SELECT COUNT(*)+1 FROM scores WHERE gid=? AND flags<3 AND (best>? OR (best=? AND at<?))", gid, best, best, at)[0][0]
    return {"ok": True, "score": sc, "best": best, "rank": rank}

def game_page(gid, uid, sig):
    if not (gid.isdigit() and hmac.compare_digest(sig, gsig(gid, uid))):
        return "لینک نامعتبره."
    g = db("SELECT end,active,kind,chat FROM games WHERE id=?", int(gid))
    if not g or not g[0][1] or g[0][0] <= time.time() or not enabled(g[0][3], g[0][2]):
        return "این بازی تموم شده یا غیرفعاله. منتظر بازی بعدی باش 🎮"
    b = db("SELECT best FROM scores WHERE gid=? AND uid=?", int(gid), uid)
    best = b[0][0] if b else 0
    coco = json.dumps({"name": pname(uid), "best": best, "left": int(g[0][0] - time.time())}, ensure_ascii=False).replace("</", "<\\/")
    return page_html(g[0][2]).replace("__COCO__", coco).replace("__NAME__", html_escape(pname(uid))).replace("__BEST__", str(best))

# ---------- دستورات ----------
HELP = """🤖 رابرت، ربات بازی گروه
🎮 همه
۱. بازی (گرفتن لینک مخصوص خودت)
۲. جدول
۳. وضعیت بازی ها
۴. ثبت نام اسمت (اسم نمایشی در جدول)

👮 ادمین
۱. فعال کردن بازی نئون  |  غیرفعال کردن بازی نئون
۲. فعال کردن بازی ها  |  غیرفعال کردن بازی ها (همه)
۳. رابرت بازی نئون 10 دقیقه
۴. پایان بازی
۵. رد صلاحیت  |  لغو رد صلاحیت (ریپلای)

👑 سازنده
۱. من سازنده ام کد (در پی‌وی ربات)
۲. ادمین کن  |  حذف ادمین (ریپلای)"""

def command(chat, uid, mid, t, target, private):
    say = lambda s: send(chat, s, mid) or True
    t = re.sub(rf"^{re.escape(NAME)} ", "", t)
    if private and OWNER_CODE and t == f"من سازنده ام {OWNER_CODE}":
        if kv_get("owner") in (None, uid):
            kv_put("owner", uid)
            return say("👑 شما به عنوان سازنده ثبت شدید.")
        return True
    if t in ("/start", "شروع", "راهنما", "/help"):
        return say(HELP)
    if private:
        return False
    adm, g = is_admin(chat, uid), active_game(chat)

    if target and t in ("ادمین کن", "حذف ادمین"):
        if not is_owner(uid):
            return say("فقط سازنده می‌تونه ادمین تعیین کنه.")
        if t == "ادمین کن":
            db("INSERT OR IGNORE INTO roles VALUES(?,?,'admin')", chat, target)
        else:
            db("DELETE FROM roles WHERE chat=? AND uid=? AND role='admin'", chat, target)
        return say("✅ انجام شد.")
    m = re.match(r"^(فعال|غیرفعال) کردن بازی (نئون|ها)$", t)
    if m:
        if not adm:
            return say("فقط ادمین می‌تونه بازی‌ها رو فعال یا غیرفعال کنه.")
        on = 1 if m[1] == "فعال" else 0
        kinds = list(KINDS.values()) if m[2] == "ها" else [KINDS[m[2]]]
        for k in kinds:
            db("INSERT OR REPLACE INTO gamecfg VALUES(?,?,?)", chat, k[0], on)
            if not on and g and g[2] == k[0]:
                finish(chat, g[0])
        return say(("✅ فعال شد: " if on else "⛔ غیرفعال شد: ") + "، ".join(k[1] for k in kinds))
    if t in ("وضعیت بازی ها", "بازی ها", "لیست بازی ها"):
        return say("🎮 بازی‌ها:\n" + "\n".join(f"{i + 1}. {k[1]} — {'✅ فعال' if enabled(chat, k[0]) else '⛔ غیرفعال'}"
                                               for i, k in enumerate(KINDS.values())))
    m = re.match(r"^ثبت نام (.{2,20})$", t)
    if m:
        if re.search(r"https?://|www\.|@|\.(ir|com|net|me)\b", m[1], re.I):
            return say("اسم نباید لینک یا آیدی داشته باشه.")
        db("INSERT OR REPLACE INTO users VALUES(?,?)", uid, m[1])
        return say(f"✅ از این به بعد با اسم «{m[1]}» توی جدول می‌آی.")

    link = lambda gid: f"{PUBLIC}/g/{gid}/{uid}/{gsig(gid, uid)}"
    if t in ("رد صلاحیت", "لغو رد صلاحیت") and target and g:
        if not adm:
            return say("فقط ادمین می‌تونه این کار رو بکنه.")
        v = 99 if t == "رد صلاحیت" else 0
        db("INSERT INTO scores(gid,uid,name,at,flags) VALUES(?,?,?,?,?) ON CONFLICT(gid,uid) DO UPDATE SET flags=?",
           g[0], target, pname(target), int(time.time()), v, v)
        return say(f"✅ {pname(target)} " + ("از این بازی رد صلاحیت شد." if v else "دوباره وارد جدول شد."))
    m = re.match(r"^بازی(?: (نئون))?(?: (\d{1,3}) ?(دقیقه|ساعت)?)?$", t)
    if m:
        if not PUBLIC:
            return say("آدرس عمومی بازی تنظیم نشده (متغیر PUBLIC_URL).")
        if m[2]:
            if not adm:
                return say("فقط ادمین می‌تونه بازی شروع کنه.")
            if g:
                return say("یه بازی در جریانه. اگه می‌خوای تموم شه بنویس: پایان بازی")
            if not enabled(chat, "neon"):
                return say("بازی نئون غیرفعاله. ادمین اول بنویسه: فعال کردن بازی نئون")
            mins = min(int(m[2]) * (60 if m[3] == "ساعت" else 1), 360)
            now = int(time.time())
            db("INSERT INTO games(chat,start,end,active,admin,kind) VALUES(?,?,?,1,?,'neon')", chat, now, now + mins * 60, uid)
            gid = db("SELECT MAX(id) FROM games WHERE chat=?", chat)[0][0]
            return say(f"🎮 بازی «دوئل نئون» شروع شد! مدت: {mins} دقیقه\n"
                       "هر کسی بنویسه «بازی» لینک مخصوص خودش رو می‌گیره. اسم توی جدول همون اسم روبیکاته؛ با «ثبت نام اسمت» عوضش کن.\n"
                       f"🔗 لینک تو (ادمین):\n{link(gid)}\n"
                       "جدول: «جدول» | پایان زودهنگام: «پایان بازی»\nآخر وقت ۱۰ نفر برتر اعلام می‌شن 🏆")
        if g:
            left = int(g[1] - time.time())
            return say(f"🎮 {pname(uid)}، لینک «{TITLE.get(g[2], '')}» مخصوص تو:\n{link(g[0])}\n⏱ {left // 60} دقیقه و {left % 60} ثانیه مونده")
        return say("مدت بازی چند دقیقه باشه؟ مثلاً بنویس: رابرت بازی نئون 10 دقیقه" if adm else "الان بازی فعالی نیست.")
    if t in ("پایان بازی", "اتمام بازی"):
        if not adm:
            return say("فقط ادمین می‌تونه بازی رو تموم کنه.")
        if not g:
            return say("بازی فعالی نیست.")
        finish(chat, g[0])
        return True
    if t in ("جدول", "امتیاز", "امتیازات"):
        if not g:
            return say("بازی فعالی نیست.")
        left = int(g[1] - time.time())
        s = f"🎮 جدول «{TITLE.get(g[2], '')}» (⏱ {left // 60}:{left % 60:02d} مونده)\n{board(g[0])}"
        if adm:
            n, f = db("SELECT COUNT(*),COALESCE(SUM(flags),0) FROM scores WHERE gid=?", g[0])[0]
            s += f"\n\n👥 بازیکن‌ها: {n} | ⚠️ امتیاز ردشده: {f}"
        return say(s)
    return False

def handle(chat, msg):
    uid, mid = msg.get("sender_id"), str(msg.get("message_id"))
    if not uid or msg.get("sender_type") == "Bot":
        return
    learn_user(uid)
    db("INSERT OR REPLACE INTO msgs VALUES(?,?,?)", chat, mid, uid)
    target = None
    rid = msg.get("reply_to_message_id")
    if rid:
        r = db("SELECT uid FROM msgs WHERE chat=? AND mid=?", chat, str(rid))
        target = r[0][0] if r else None
    command(chat, uid, mid, norm(msg.get("text")), target, chat.startswith("b"))

# ---------- اجرا ----------
pool = ThreadPoolExecutor(max_workers=8)

def run(chat, msg):
    try:
        handle(chat, msg)
    except Exception:
        log.exception("handle")


def github_connection_test():
    url = "https://chavkhomar585-ops.github.io/robert-game/"
    try:
        r = requests.get(url, timeout=20)
        m = re.search(r"<title>(.*?)</title>", r.text, re.I | re.S)
        log.info("GITHUB_TEST status=%s title=%s", r.status_code,
                 m.group(1).strip() if m else "NO_TITLE")
    except Exception as e:
        log.warning("GITHUB_TEST ERROR: %r", e)

class Web(BaseHTTPRequestHandler):
    def out(self, body, ctype="text/plain; charset=utf-8"):
        data = body.encode()
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def parts(self):
        return self.path.split("?")[0].strip("/").split("/")
    def do_POST(self):
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            p = self.parts()
            if p[0] == "g" and len(p) == 5 and p[4] in ("begin", "end"):
                res = game_api(p[1], p[2], p[3], p[4], json.loads(body or b"{}"))
                return self.out(json.dumps(res, ensure_ascii=False), "application/json; charset=utf-8")
        except Exception:
            log.exception("post")
        self.out("ok")
    def do_GET(self):
        p = self.parts()
        if p[0] == "g" and len(p) == 4:
            return self.out(game_page(p[1], p[2], p[3]), "text/html; charset=utf-8")
        self.out("ok")
    def log_message(self, *a):
        pass

def main():
    threading.Thread(target=github_connection_test, daemon=True).start()
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", int(E("PORT", "8080"))), Web).serve_forever, daemon=True).start()
    threading.Thread(target=game_timer, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    start, offset, seen = time.time(), kv_get("offset"), set()
    log.info("رابرت روشن شد")
    while True:
        data = api("getUpdates", limit=50, **({"offset_id": offset} if offset else {}))
        if data is None:
            time.sleep(5)
            continue
        for u in data.get("updates", []):
            msg, chat = u.get("new_message"), u.get("chat_id")
            if not msg or not chat or float(msg.get("time") or time.time()) < start - 120:
                continue
            key = (chat, msg.get("message_id"))
            if key in seen:
                continue
            seen.add(key)
            if len(seen) > 5000:
                seen.clear()
            pool.submit(run, chat, msg)
        if data.get("next_offset_id"):
            offset = data["next_offset_id"]
            kv_put("offset", offset)
        time.sleep(0.2 if data.get("updates") else 0.6)

if __name__ == "__main__":
    main()
