# -*- coding: utf-8 -*-
"""رابرت: ربات بازی‌های گروه روبیکا (فعال/غیرفعال با دستور ادمین)"""
import os, re, zlib, time, json, hmac, secrets, hashlib, base64, sqlite3, threading, logging, math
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
    api("sendMessage", **d)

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
    name = None
    d = api("getChat", chat_id=uid)
    if d:
        c = d.get("chat") or {}
        name = (" ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or "")[:25] or None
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
# وضعیت مسابقه‌های دونفره در حافظه همین پردازه Belmo
MP_LOCK = threading.RLock()
MP_QUEUE = {}       # gid -> waiting player records
MP_MATCHES = {}     # match_id -> match state
MP_USER_MATCH = {}  # (gid, uid) -> match_id
KINDS = {"نئون": ("neon", "دوئل نئون", 20)}  # اسم فارسی: (کد، عنوان، حداقل ثانیه‌ی باقی‌مانده برای شروع)
TITLE = {v[0]: v[1] for v in KINDS.values()}
MINLEFT = {v[0]: v[2] for v in KINDS.values()}

GAMES_B64 = {
    "neon": (
        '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'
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
    if action == "match":
        pid = str(body.get("pid") or "")
        pl = PLAYS.get(pid)
        if not pl or pl[:2] != (gid, uid):
            return {"ok": False, "msg": "شروع بازی معتبر نیست؛ دوباره تلاش کن."}
        with MP_LOCK:
            # اگر قبلاً جفت شده، همان مسابقه را برگردان.
            mid = MP_USER_MATCH.get((gid, uid))
            if mid and mid in MP_MATCHES:
                m = MP_MATCHES[mid]
                if now - max(m.get("last1", now), m.get("last2", now)) > 180:
                    MP_USER_MATCH.pop((gid, m["p1"]), None)
                    MP_USER_MATCH.pop((gid, m["p2"]), None)
                    MP_MATCHES.pop(mid, None)
                    mid = None
                else:
                    if uid in m.get("finished", set()):
                        return {"ok": True, "status": "waiting", "count": 1}
                    role = 1 if m["p1"] == uid else 2
                    return {"ok": True, "status": "matched", "match": mid, "role": role,
                            "p1": m["n1"], "p2": m["n2"]}
            q = MP_QUEUE.setdefault(gid, [])
            q[:] = [x for x in q if now - x["at"] < 180 and x["uid"] != uid]
            opponent = next((x for x in q if x["uid"] != uid), None)
            if opponent:
                q.remove(opponent)
                mid = secrets.token_hex(12)
                n1, n2 = opponent["name"], pname(uid)
                MP_MATCHES[mid] = {"gid": gid, "p1": opponent["uid"], "p2": uid,
                    "n1": n1, "n2": n2, "created": now, "last1": now, "last2": now,
                    "input2": None, "state": None}
                MP_USER_MATCH[(gid, opponent["uid"])] = mid
                MP_USER_MATCH[(gid, uid)] = mid
                # زمان معتبر بازی از لحظه جفت‌شدن محاسبه شود، نه از زمان انتظار.
                opid = opponent.get("pid")
                if opid in PLAYS:
                    PLAYS[opid] = (gid, opponent["uid"], now)
                PLAYS[pid] = (gid, uid, now)
                log.info("MULTIPLAYER_MATCH gid=%s match=%s", gid, mid)
                return {"ok": True, "status": "matched", "match": mid, "role": 2,
                        "p1": n1, "p2": n2}
            q.append({"uid": uid, "name": pname(uid), "pid": pid, "at": now})
            return {"ok": True, "status": "waiting", "count": len(q)}
    if action == "tick":
        mid = str(body.get("match") or "")
        with MP_LOCK:
            m = MP_MATCHES.get(mid)
            if not m or m["gid"] != gid or uid not in (m["p1"], m["p2"]):
                return {"ok": False, "msg": "اتصال مسابقه پیدا نشد."}
            role = 1 if uid == m["p1"] else 2
            m["last1" if role == 1 else "last2"] = now
            if role == 1:
                st = body.get("state")
                if isinstance(st, dict):
                    allowed = ("p1x", "p1y", "p2x", "p2y", "bx", "by", "bv_x", "bv_y", "s1", "s2", "left", "arena", "ended")
                    clean = {}
                    for key in allowed:
                        val = st.get(key)
                        if key == "ended":
                            clean[key] = bool(val)
                        elif isinstance(val, (int, float)) and math.isfinite(float(val)):
                            clean[key] = max(0.0, min(1.0, float(val))) if key not in ("s1", "s2", "left", "arena") else max(0, min(90, int(val)))
                    if len(clean) >= 10:
                        m["state"] = clean
                return {"ok": True, "role": 1, "input": m.get("input2"), "state": m.get("state"),
                        "connected": now - m["last2"] < 8}
            inp = body.get("input")
            if isinstance(inp, dict):
                try:
                    ix, iy = float(inp.get("x")), float(inp.get("y"))
                    if math.isfinite(ix) and math.isfinite(iy):
                        m["input2"] = {"x": max(0.0, min(1.0, ix)), "y": max(0.0, min(1.0, iy))}
                except (TypeError, ValueError):
                    pass
            return {"ok": True, "role": 2, "state": m.get("state"),
                    "connected": now - m["last1"] < 8}
    if action == "cancel":
        with MP_LOCK:
            q = MP_QUEUE.get(gid, [])
            q[:] = [x for x in q if x["uid"] != uid]
            mid = MP_USER_MATCH.pop((gid, uid), None)
            if mid and mid in MP_MATCHES:
                m = MP_MATCHES[mid]
                other = m["p2"] if m["p1"] == uid else m["p1"]
                MP_USER_MATCH.pop((gid, other), None)
                MP_MATCHES.pop(mid, None)
        return {"ok": True}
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
    if action == "end":
        with MP_LOCK:
            mid = MP_USER_MATCH.get((gid, uid))
            if mid and mid in MP_MATCHES:
                match_state = MP_MATCHES[mid]
                match_state.setdefault("finished", set()).add(uid)
                if len(match_state["finished"]) >= 2:
                    MP_USER_MATCH.pop((gid, match_state["p1"]), None)
                    MP_USER_MATCH.pop((gid, match_state["p2"]), None)
                    MP_MATCHES.pop(mid, None)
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
            if p[0] == "g" and len(p) == 5 and p[4] in ("begin", "end", "match", "tick", "cancel"):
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
