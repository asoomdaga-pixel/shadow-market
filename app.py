import os
import json
import time
import random
import secrets
import threading
from functools import wraps
from flask import Flask, jsonify, request, render_template
from werkzeug.security import generate_password_hash, check_password_hash
import database as dbm

app = Flask(__name__)
app.teardown_appcontext(dbm.close_db)

DEMO = os.environ.get("DEMO_MODE", "0") == "1"          # وضع التجربة: دورة كل 60 ثانية
CYCLE = 60 if DEMO else int(os.environ.get("CYCLE_SECONDS", "3600"))  # الافتراضي: 60 دقيقة
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
FEE = 0.03
START_CASH = 100.0
BM_CAP = 5  # أقصى عدد وحدات لكل لاعب في حدث السوق السوداء

ITEMS = {
    "energy": {"name": "طاقة", "emoji": "⚡", "base": 10.0},
    "chips": {"name": "شرائح إلكترونية", "emoji": "🔲", "base": 25.0},
    "data": {"name": "بيانات", "emoji": "💾", "base": 15.0},
    "gold": {"name": "ذهب رقمي", "emoji": "🪙", "base": 50.0},
}
RUMORS = {
    "energy": {1: "أزمة طاقة قادمة ترفع الطلب", -1: "اكتشاف حقل طاقة ضخم يُغرق السوق"},
    "chips": {1: "توقف مصنع كبير ينذر بنقص حاد في الشرائح", -1: "مصانع جديدة تضاعف إنتاج الشرائح"},
    "data": {1: "تسريب ضخم يرفع الطلب على البيانات الموثوقة", -1: "قانون جديد يقيّد تجارة البيانات"},
    "gold": {1: "المستثمرون يهربون إلى الملاذ الآمن", -1: "عملة منافسة تسحب السيولة من الذهب الرقمي"},
}

lock = threading.RLock()
_c = dbm.init_db({k: v["base"] for k, v in ITEMS.items()}, CYCLE)


def new_rumor():
    item = random.choice(list(ITEMS))
    d = random.choice([1, -1])
    return {"item": item, "dir": d, "text": RUMORS[item][d],
            "strength": round(random.uniform(0.06, 0.15), 3), "true": random.random() < 0.75}


if dbm.get_state(_c, "rumor") is None:
    dbm.set_state(_c, "rumor", json.dumps(new_rumor()))
_c.close()

_hits = {}


def limited(key, gap):
    now = time.time()
    if now - _hits.get(key, 0) < gap:
        return True
    _hits[key] = now
    if len(_hits) > 5000:
        _hits.clear()
    return False


def auth(f):
    @wraps(f)
    def w(*a, **k):
        t = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
        p = dbm.get_db().execute("SELECT * FROM players WHERE token=?", (t,)).fetchone() if t else None
        if not p:
            return jsonify(error="سجّل الدخول أولاً"), 401
        return f(p, *a, **k)
    return w


def do_tick(db):
    cyc = int(dbm.get_state(db, "cycle", "0")) + 1
    rumor = json.loads(dbm.get_state(db, "rumor", "null") or "null")
    now = time.time()
    moves = []
    for k, info in ITEMS.items():
        old = db.execute("SELECT price FROM prices WHERE item=?", (k,)).fetchone()["price"]
        net = db.execute("SELECT net FROM volume WHERE item=?", (k,)).fetchone()["net"]
        ch = random.gauss(0, 0.03) + max(-0.1, min(0.1, net / 50 * 0.05))
        if rumor and rumor["item"] == k and rumor["true"]:
            ch += rumor["dir"] * rumor["strength"]
        new = round(max(info["base"] * 0.2, min(info["base"] * 5, old * (1 + ch))), 2)
        db.execute("UPDATE prices SET price=? WHERE item=?", (new, k))
        db.execute("INSERT INTO price_history(item,price,ts) VALUES(?,?,?)", (k, new, now))
        db.execute("DELETE FROM price_history WHERE item=? AND id NOT IN "
                   "(SELECT id FROM price_history WHERE item=? ORDER BY id DESC LIMIT 200)", (k, k))
        db.execute("UPDATE volume SET net=0 WHERE item=?", (k,))
        moves.append(f"{info['emoji']} {(new - old) / old * 100:+.1f}%")
    if rumor:
        head = "تحققت الإشاعة: " if rumor["true"] else "كانت الإشاعة كاذبة: "
        news = head + rumor["text"]
    else:
        news = ""
    dbm.set_state(db, "news", news + " | " + "  ".join(moves))
    dbm.set_state(db, "rumor", json.dumps(new_rumor()))
    if random.random() < 0.35:
        item = random.choice(list(ITEMS))
        bm = {"id": cyc, "item": item, "until": now + max(20, CYCLE * 0.25)}
        dbm.set_state(db, "bm", json.dumps(bm))
    else:
        dbm.set_state(db, "bm", "null")
    dbm.set_state(db, "cycle", cyc)


def tick_if_due():
    with lock:
        db = dbm.get_db()
        nt = float(dbm.get_state(db, "next_tick", "0"))
        now = time.time()
        n = 0
        while now >= nt and n < 48:
            db.execute("BEGIN")
            do_tick(db)
            db.execute("COMMIT")
            nt += CYCLE
            n += 1
        if n:
            if now >= nt:
                nt = now + CYCLE
            dbm.set_state(db, "next_tick", nt)


@app.before_request
def _before():
    if request.path.startswith("/api/"):
        tick_if_due()


def net_worth(db, pid, cash):
    r = db.execute("SELECT COALESCE(SUM(h.qty*p.price),0) v FROM holdings h JOIN prices p ON p.item=h.item "
                   "WHERE h.player_id=?", (pid,)).fetchone()
    return round(cash + r["v"], 2)


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/auth")
def auth_route():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    if limited("a" + ip, 1.5):
        return jsonify(error="محاولات كثيرة، انتظر قليلاً"), 429
    d = request.get_json(silent=True) or {}
    name = str(d.get("name", "")).strip()
    pw = str(d.get("password", ""))
    if not (2 <= len(name) <= 16) or len(pw) < 4:
        return jsonify(error="الاسم من 2 إلى 16 حرفاً وكلمة المرور 4 أحرف على الأقل"), 400
    with lock:
        db = dbm.get_db()
        p = db.execute("SELECT * FROM players WHERE name=?", (name,)).fetchone()
        if p:
            if not check_password_hash(p["pw"], pw):
                return jsonify(error="كلمة المرور غير صحيحة"), 403
            return jsonify(token=p["token"], name=name)
        token = secrets.token_hex(24)
        db.execute("INSERT INTO players(name,pw,token,cash,created) VALUES(?,?,?,?,?)",
                   (name, generate_password_hash(pw), token, START_CASH, time.time()))
    return jsonify(token=token, name=name)


@app.get("/api/market")
def market():
    db = dbm.get_db()
    items = []
    for k, info in ITEMS.items():
        hist = [r["price"] for r in db.execute(
            "SELECT price FROM price_history WHERE item=? ORDER BY id DESC LIMIT 30", (k,))][::-1]
        prev = hist[-2] if len(hist) > 1 else hist[-1]
        items.append({"key": k, "name": info["name"], "emoji": info["emoji"], "price": hist[-1],
                      "change": round((hist[-1] - prev) / prev * 100, 2), "history": hist})
    rumor = json.loads(dbm.get_state(db, "rumor", "null") or "null")
    bm = json.loads(dbm.get_state(db, "bm", "null") or "null")
    if bm and bm["until"] <= time.time():
        bm = None
    news = dbm.get_state(db, "news", "")
    return jsonify(items=items, now=time.time(), next_tick=float(dbm.get_state(db, "next_tick")),
                   rumor=rumor["text"] if rumor else "", bm=bm, bm_cap=BM_CAP, demo=DEMO, news=news,
                   cycle=int(dbm.get_state(db, "cycle", "0")), fee=FEE)


@app.get("/api/me")
@auth
def me(p):
    db = dbm.get_db()
    hold = {r["item"]: r["qty"] for r in db.execute("SELECT item,qty FROM holdings WHERE player_id=?", (p["id"],))}
    trades = [dict(r) for r in db.execute(
        "SELECT item,side,qty,price,fee,ts FROM trades WHERE player_id=? ORDER BY id DESC LIMIT 10", (p["id"],))]
    return jsonify(name=p["name"], cash=round(p["cash"], 2), holdings=hold,
                   net=net_worth(db, p["id"], p["cash"]), trades=trades)


@app.post("/api/trade")
@auth
def trade(p):
    if limited("t%d" % p["id"], 1.0):
        return jsonify(error="مهلاً! انتظر ثانية بين الصفقات"), 429
    d = request.get_json(silent=True) or {}
    item, side = d.get("item"), d.get("side")
    try:
        qty = int(d.get("qty", 1))
    except (TypeError, ValueError):
        qty = 0
    if item not in ITEMS or side not in ("buy", "sell") or not 1 <= qty <= 1000:
        return jsonify(error="طلب غير صالح"), 400
    with lock:
        db = dbm.get_db()
        db.execute("BEGIN IMMEDIATE")
        try:
            price = db.execute("SELECT price FROM prices WHERE item=?", (item,)).fetchone()["price"]
            cash = db.execute("SELECT cash FROM players WHERE id=?", (p["id"],)).fetchone()["cash"]
            row = db.execute("SELECT qty FROM holdings WHERE player_id=? AND item=?", (p["id"], item)).fetchone()
            held = row["qty"] if row else 0
            bm = json.loads(dbm.get_state(db, "bm", "null") or "null")
            bm_id = 0
            if side == "sell" and bm and bm["item"] == item and bm["until"] > time.time():
                used = db.execute("SELECT COALESCE(SUM(qty),0) s FROM trades WHERE player_id=? AND bm_id=?",
                                  (p["id"], bm["id"])).fetchone()["s"]
                if used + qty > BM_CAP:
                    raise ValueError("حد السوق السوداء %d وحدات لكل لاعب" % BM_CAP)
                bm_id, price = bm["id"], round(price * 2, 2)
            gross = round(price * qty, 2)
            fee = round(gross * FEE, 2)
            if side == "buy":
                if cash < gross + fee - 1e-9:
                    raise ValueError("رصيدك لا يكفي (السعر + عمولة 3%)")
                cash, delta = cash - gross - fee, qty
            else:
                if held < qty:
                    raise ValueError("لا تملك هذه الكمية")
                cash, delta = cash + gross - fee, -qty
            db.execute("UPDATE players SET cash=? WHERE id=?", (round(cash, 2), p["id"]))
            db.execute("INSERT INTO holdings(player_id,item,qty) VALUES(?,?,?) "
                       "ON CONFLICT(player_id,item) DO UPDATE SET qty=qty+?", (p["id"], item, delta, delta))
            db.execute("UPDATE volume SET net=net+? WHERE item=?", (delta, item))
            db.execute("INSERT INTO trades(player_id,item,side,qty,price,fee,bm_id,ts) VALUES(?,?,?,?,?,?,?,?)",
                       (p["id"], item, side, qty, price, fee, bm_id, time.time()))
            db.execute("COMMIT")
        except ValueError as e:
            db.execute("ROLLBACK")
            return jsonify(error=str(e)), 400
        except Exception:
            db.execute("ROLLBACK")
            raise
    return jsonify(ok=True, price=price, fee=fee)


@app.post("/api/secret")
@auth
def secret(p):
    """إشاعة سرية: مرة واحدة لكل لاعب في كل دورة. الواجهة تحاكي مشاهدة إعلان قبل الاستدعاء."""
    with lock:
        db = dbm.get_db()
        cyc = int(dbm.get_state(db, "cycle", "0"))
        if p["secret_cycle"] == cyc:
            return jsonify(error="استخدمت الإشاعة السرية في هذه الدورة، انتظر الدورة القادمة"), 400
        r = json.loads(dbm.get_state(db, "rumor", "null"))
        db.execute("UPDATE players SET secret_cycle=? WHERE id=?", (cyc, p["id"]))
    info = ITEMS[r["item"]]
    return jsonify(item=r["item"], name=info["name"], emoji=info["emoji"], dir=r["dir"], true=r["true"],
                   pct=round(r["strength"] * 100) if r["true"] else 0)


@app.get("/api/leaderboard")
def leaderboard():
    rows = dbm.get_db().execute(
        "SELECT p.name, p.cash + COALESCE(SUM(h.qty*pr.price),0) AS nw FROM players p "
        "LEFT JOIN holdings h ON h.player_id=p.id LEFT JOIN prices pr ON pr.item=h.item "
        "GROUP BY p.id ORDER BY nw DESC LIMIT 10").fetchall()
    return jsonify(top=[{"name": r["name"], "net": round(r["nw"], 2)} for r in rows])


@app.post("/api/admin/tick")
def admin_tick():
    if not ADMIN_KEY or request.headers.get("X-Admin-Key") != ADMIN_KEY:
        return jsonify(error="غير مصرّح"), 403
    with lock:
        db = dbm.get_db()
        db.execute("BEGIN")
        do_tick(db)
        db.execute("COMMIT")
        dbm.set_state(db, "next_tick", time.time() + CYCLE)
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
