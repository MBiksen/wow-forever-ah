"""SQLite 儲存與分析。價格單位一律為「每單位銅幣」。"""
import bisect
import math
import sqlite3
import time
from itertools import groupby

WINDOW_DAYS = 7      # 摘要與推薦使用的分析視窗
AH_CUT = 0.05        # 拍賣場成交手續費
SHARE = 0.2          # 估計日獲利時，假設你能吃下的成交量比例
KEEP_DAYS = 60       # 每小時明細保留天數

SUMMARY_COLS = ["item_id", "cur_min", "cur_market", "cur_qty", "avg_market", "med", "p10", "p90", "volat",
                "sold_day", "buy_hour", "sell_hour", "buy_price", "sell_price", "margin", "margin_pct",
                "profit_day", "vs_med", "n_snaps", "lo7", "hi7", "chg24"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY, ts INTEGER UNIQUE, auctions INTEGER, items INTEGER, gap INTEGER);
CREATE TABLE IF NOT EXISTS item_stats(
  item_id INTEGER, snap_id INTEGER, ts INTEGER, min_price INTEGER, market INTEGER,
  qty INTEGER, n INTEGER, sold INTEGER, PRIMARY KEY(item_id, snap_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS item_stats_ts ON item_stats(ts);
CREATE TABLE IF NOT EXISTS latest(auction_id INTEGER PRIMARY KEY, item_id INTEGER, qty INTEGER, unit INTEGER, time_left TEXT);
CREATE INDEX IF NOT EXISTS latest_item ON latest(item_id);
CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, name TEXT, quality TEXT, cls TEXT, subcls TEXT,
  sell_price INTEGER, level INTEGER, fetched INTEGER, failed INTEGER DEFAULT 0, icon TEXT, req_level INTEGER, tip TEXT);
CREATE TABLE IF NOT EXISTS watch(item_id INTEGER PRIMARY KEY, added INTEGER);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS summary(
  item_id INTEGER PRIMARY KEY, cur_min INTEGER, cur_market INTEGER, cur_qty INTEGER,
  avg_market REAL, med REAL, p10 REAL, p90 REAL, volat REAL, sold_day REAL,
  buy_hour INTEGER, sell_hour INTEGER, buy_price REAL, sell_price REAL,
  margin REAL, margin_pct REAL, profit_day REAL, vs_med REAL, n_snaps INTEGER,
  lo7 INTEGER, hi7 INTEGER, chg24 REAL);
"""


def connect(path):
    db = sqlite3.connect(path, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


def migrate(db):
    """舊版資料庫升級（啟動時呼叫一次）。回傳 True 表示摘要需要重建。"""
    rebuilt = False
    cols = {r[1] for r in db.execute("PRAGMA table_info(summary)")}
    if "chg24" not in cols:
        db.execute("DROP TABLE summary")
        rebuilt = True
    icols = {r[1] for r in db.execute("PRAGMA table_info(items)")}
    for col, typ in (("icon", "TEXT"), ("req_level", "INTEGER"), ("tip", "TEXT")):
        if col not in icols:
            db.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
            db.execute("UPDATE items SET fetched=0")     # 讓背景程序重新抓一次以補上圖示／提示框內容
    if kv_get(db, "names_v2") is None:      # 名稱查詢加了備援來源：之前查不到的物品重查一次
        db.execute("UPDATE items SET fetched=0 WHERE name IS NULL")
        db.execute("INSERT OR REPLACE INTO kv VALUES('names_v2','1')")
    if kv_get(db, "tips_v2") is None:       # 提示框多了「觸發任務」等欄位：已抓過的重抓一次
        db.execute("UPDATE items SET tip=NULL, fetched=0 WHERE tip IS NOT NULL")
        db.execute("INSERT OR REPLACE INTO kv VALUES('tips_v2','1')")
    db.commit()
    db.executescript(SCHEMA)
    return rebuilt


def kv_get(db, key, default=None):
    r = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def kv_set(db, key, value):
    db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, value))
    db.commit()


def last_snapshot(db):
    return db.execute("SELECT id, ts FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()


def pct(sorted_vals, p):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def market_price(listings):
    """最便宜的 30% 數量的加權平均：比單看最低價穩定，不會被高價亂掛的單影響。"""
    listings.sort()
    total = sum(q for _, q in listings)
    target = max(1, math.ceil(total * 0.3))
    left, acc = target, 0
    for unit, q in listings:
        take = min(q, left)
        acc += unit * take
        left -= take
        if left <= 0:
            break
    return listings[0][0], round(acc / target), total


def ingest(db, ts, auctions):
    """寫入一份拍賣場快照。回傳 True 表示有寫入。"""
    last = last_snapshot(db)
    if last and ts <= last["ts"]:
        return False
    gap = ts - last["ts"] if last else None

    cur, per_item = {}, {}
    for a in auctions:
        iid = (a.get("item") or {}).get("id")
        if not iid:
            continue
        q = int(a.get("quantity") or 1) or 1
        bo = int(a.get("buyout") or 0)
        up = int(a.get("unit_price") or 0)      # 永恆的 commodities 直接給單價
        unit = up if up > 0 else (max(1, bo // q) if bo > 0 else 0)
        cur[a["id"]] = (iid, q, unit, a.get("time_left") or "")
        if unit:
            per_item.setdefault(iid, []).append((unit, q))

    # 估計成交量：上次還在、這次消失，且剩餘時間還很長（不可能是過期）的掛單。
    # 價格遠高於市場價的消失掛單視為賣家取消，不計入。
    sold = {}
    if gap is not None and gap <= 8 * 3600:
        ok = ("LONG", "VERY_LONG") if gap <= 2 * 3600 else ("VERY_LONG",)
        prev_market = dict(db.execute("SELECT item_id, market FROM item_stats WHERE snap_id=?", (last["id"],)).fetchall())
        for aid, iid, q, unit, tl in db.execute("SELECT auction_id,item_id,qty,unit,time_left FROM latest"):
            if aid in cur or not unit or tl not in ok:
                continue
            pm = prev_market.get(iid)
            if pm and unit > pm * 1.5:
                continue
            sold[iid] = sold.get(iid, 0) + q

    c = db.cursor()
    c.execute("INSERT INTO snapshots(ts, auctions, items, gap) VALUES(?,?,?,?)", (ts, len(cur), len(per_item), gap))
    sid = c.lastrowid
    rows = []
    for iid, lst in per_item.items():
        mn, mk, total = market_price(lst)
        rows.append((iid, sid, ts, mn, mk, total, len(lst), sold.get(iid, 0)))
    for iid, s in sold.items():
        if iid not in per_item:
            rows.append((iid, sid, ts, None, None, 0, 0, s))
    c.executemany("INSERT INTO item_stats VALUES(?,?,?,?,?,?,?,?)", rows)
    c.execute("DELETE FROM latest")
    c.executemany("INSERT INTO latest VALUES(?,?,?,?,?)", [(aid, *v) for aid, v in cur.items()])
    c.execute("DELETE FROM item_stats WHERE ts < ?", (ts - KEEP_DAYS * 86400,))
    db.commit()
    return True


def hour_profile(points):
    """points: [(ts, price)] -> 24 個小時的 [平均價或 None, 樣本數]（本機時區）。"""
    s, n = [0.0] * 24, [0] * 24
    for ts, p in points:
        if p:
            h = time.localtime(ts).tm_hour
            s[h] += p
            n[h] += 1
    return [(s[h] / n[h] if n[h] else None, n[h]) for h in range(24)]


def best_hours(profile):
    """以前後各 1 小時平滑後，找出最便宜與最貴的時段。"""
    if sum(1 for v, _ in profile if v is not None) < 12:
        return None
    sm = []
    for h in range(24):
        vals = [profile[(h + d) % 24][0] for d in (-1, 0, 1)]
        vals = [v for v in vals if v is not None]
        sm.append(sum(vals) / len(vals) if vals else None)
    have = [(v, h) for h, v in enumerate(sm) if v is not None]
    buy, sell = min(have), max(have)
    return buy[1], sell[1], buy[0], sell[0]


def rebuild_summary(db, days=WINDOW_DAYS):
    last = last_snapshot(db)
    if not last:
        return
    since = last["ts"] - days * 86400
    first = db.execute("SELECT MIN(ts) FROM snapshots WHERE ts>=?", (since,)).fetchone()[0]
    span_days = max(last["ts"] - first, 3600) / 86400
    day_ago = last["ts"] - 86400
    q = db.execute("SELECT item_id, snap_id, ts, min_price, market, qty, sold FROM item_stats "
                   "WHERE ts>=? ORDER BY item_id, ts", (since,))
    out = []
    for iid, grp in groupby(q, key=lambda r: r[0]):
        g = list(grp)
        mk = sorted(r[4] for r in g if r[4])
        if not mk:
            continue
        mins = [r[3] for r in g if r[3]]
        med = pct(mk, 0.5)
        p10, p90 = pct(mk, 0.1), pct(mk, 0.9)
        sold_day = sum(r[6] or 0 for r in g) / span_days
        tail = g[-1]
        is_cur = tail[1] == last["id"] and tail[3]
        cur_min = tail[3] if is_cur else None
        # 24 小時漲跌：與最接近 24 小時前（±3 小時內）的最低價比較
        chg24 = None
        if cur_min:
            near = [(abs(r[2] - day_ago), r[3]) for r in g if r[3] and abs(r[2] - day_ago) <= 3 * 3600]
            if near:
                chg24 = cur_min / min(near)[1] - 1
        bh = best_hours(hour_profile([(r[2], r[4]) for r in g]))
        buy_h = sell_h = buy_p = sell_p = margin = margin_pct = profit = None
        if bh:
            buy_h, sell_h, buy_p, sell_p = bh
            margin = sell_p * (1 - AH_CUT) - buy_p
            margin_pct = margin / buy_p if buy_p else None
            profit = max(margin, 0) * sold_day * SHARE
        out.append((iid, cur_min, tail[4] if is_cur else None, tail[5] if is_cur else 0,
                    sum(mk) / len(mk), med, p10, p90, (p90 - p10) / med if med else None, sold_day,
                    buy_h, sell_h, buy_p, sell_p, margin, margin_pct, profit,
                    (cur_min / med - 1) if (cur_min and med) else None, len(mk),
                    min(mins) if mins else None, max(mins) if mins else None, chg24))
    db.execute("DELETE FROM summary")
    db.executemany("INSERT INTO summary VALUES(%s)" % ",".join("?" * len(SUMMARY_COLS)), out)
    db.commit()


# ---- 查詢 -----------------------------------------------------------------
SELECT_ROW = ("SELECT b.item_id AS item_id, " + ", ".join("s." + c for c in SUMMARY_COLS[1:]) +
              ", i.name, i.quality, i.cls, i.subcls, i.icon, i.sell_price AS vendor, i.req_level, "
              # 單價低於商店價的掛單總數量（買來直接賣 NPC 有賺的部分）
              "(SELECT SUM(l.qty) FROM latest l WHERE i.sell_price>0 AND l.item_id=b.item_id "
              "AND l.unit>0 AND l.unit<i.sell_price) AS vendor_qty, "
              "(w.item_id IS NOT NULL) AS watched ")
JOINS = {
    "all": "FROM summary b LEFT JOIN summary s ON s.item_id=b.item_id ",
    "watch": "FROM watch b LEFT JOIN summary s ON s.item_id=b.item_id ",
}
JOIN_TAIL = "LEFT JOIN items i ON i.id=b.item_id LEFT JOIN watch w ON w.item_id=b.item_id "
SORTABLE = set(SUMMARY_COLS[1:]) | {"name", "vendor"}


def list_items(db, view="all", q="", sort="cur_qty", desc=True, page=0, size=50,
               cls="", subcls="", quality="", in_stock=False):
    where, args = ["1=1"], []
    if q:
        if q.isdigit():
            where.append("(b.item_id=? OR i.name LIKE ?)")
            args += [int(q), f"%{q}%"]
        else:
            where.append("i.name LIKE ?")
            args.append(f"%{q}%")
    if cls == "?":
        where.append("i.name IS NULL")
    elif cls:
        where.append("i.cls=?")
        args.append(cls)
    if subcls:
        where.append("i.subcls=?")
        args.append(subcls)
    if quality:
        qs = [x for x in quality.split(",") if x]
        where.append("i.quality IN (%s)" % ",".join("?" * len(qs)))
        args += qs
    if in_stock:
        where.append("s.cur_min IS NOT NULL")
    base = JOINS.get(view, JOINS["all"]) + JOIN_TAIL + "WHERE " + " AND ".join(where)
    total = db.execute("SELECT COUNT(*) " + base, args).fetchone()[0]
    col = sort if sort in SORTABLE else "cur_qty"
    col = {"name": "i.name", "vendor": "i.sell_price"}.get(col, "s." + col)
    order = f" ORDER BY ({col} IS NULL), {col} {'DESC' if desc else 'ASC'}, b.item_id LIMIT ? OFFSET ?"
    rows = [dict(r) for r in db.execute(SELECT_ROW + base + order, args + [size, page * size])]
    attach_sparks(db, rows)
    if view == "watch":
        last = last_snapshot(db)
        for r in rows:
            r["plan"] = trade_plan(db, r["item_id"], last["ts"] if last else 0)
    return {"total": total, "rows": rows}


def attach_sparks(db, rows, points=36):
    """替每一列附上近 7 天最低價的縮略走勢。"""
    ids = [r["item_id"] for r in rows]
    if not ids:
        return
    last = last_snapshot(db)
    since = (last["ts"] if last else 0) - WINDOW_DAYS * 86400
    series = {}
    q = db.execute("SELECT item_id, ts, min_price FROM item_stats WHERE item_id IN (%s) AND ts>=? AND min_price IS NOT NULL "
                   "ORDER BY item_id, ts" % ",".join("?" * len(ids)), ids + [since])
    for iid, ts, p in q:
        series.setdefault(iid, []).append(p)
    for r in rows:
        s = series.get(r["item_id"], [])
        if len(s) > points:     # 等距取樣
            s = [s[round(i * (len(s) - 1) / (points - 1))] for i in range(points)]
        r["spark"] = s


def categories(db):
    out = {}
    for cls, sub, n in db.execute("SELECT i.cls, i.subcls, COUNT(*) FROM summary s JOIN items i ON i.id=s.item_id "
                                  "WHERE i.name IS NOT NULL GROUP BY i.cls, i.subcls"):
        c = out.setdefault(cls or "其他", {"name": cls or "其他", "n": 0, "subs": []})
        c["n"] += n
        c["subs"].append({"name": sub or "其他", "n": n})
    cats = sorted(out.values(), key=lambda c: -c["n"])
    for c in cats:
        c["subs"].sort(key=lambda s: -s["n"])
    unnamed = db.execute("SELECT COUNT(*) FROM summary s LEFT JOIN items i ON i.id=s.item_id WHERE i.name IS NULL").fetchone()[0]
    return {"cats": cats, "unnamed": unnamed, "total": db.execute("SELECT COUNT(*) FROM summary").fetchone()[0]}


def recommend(db, min_price=0, min_sold=1, limit=25):
    base = JOINS["all"] + JOIN_TAIL + "WHERE s.med>=? AND s.sold_day>=? "
    args = [min_price, min_sold]

    def run(cond, order, a=args, b=base):
        rows = [dict(r) for r in db.execute(SELECT_ROW + b + cond + f" ORDER BY {order} DESC LIMIT ?", a + [limit])]
        attach_sparks(db, rows)
        return rows

    return {
        "flip": run("AND s.n_snaps>=36 AND s.margin_pct>=0.05", "s.profit_day"),
        "cheap": run("AND s.n_snaps>=12 AND s.vs_med<=-0.15 AND s.med*0.95>s.cur_min",
                     "(s.med*0.95-s.cur_min)*MIN(s.sold_day, s.cur_qty)"),
        "hot": run("", "s.sold_day*s.avg_market"),
        # 不需要歷史資料：目前最低價低於賣給 NPC 的價格
        "vendor": run("AND i.sell_price>0 AND s.cur_min<i.sell_price", "(i.sell_price-s.cur_min)",
                      a=[], b=JOINS["all"] + JOIN_TAIL + "WHERE 1=1 "),
    }


def day_key(ts):
    lt = time.localtime(ts)
    return f"{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}"


def week_key(ts):
    lt = time.localtime(ts)
    monday = ts - lt.tm_wday * 86400
    return day_key(monday)


def hilo(rows, key):
    """rows: [ts, min, market, qty, sold] -> 依 key 分組的高低點表。"""
    out = []
    for k, grp in groupby(rows, key=lambda r: key(r[0])):
        g = [r for r in grp]
        priced = [r for r in g if r[1]]
        if not priced:
            continue
        lo = min(priced, key=lambda r: r[1])
        hi = max(priced, key=lambda r: r[1])
        out.append({
            "key": k, "lo": lo[1], "lo_ts": lo[0], "hi": hi[1], "hi_ts": hi[0],
            "avg": sum(r[1] for r in priced) / len(priced),
            "open": priced[0][1], "close": priced[-1][1],
            "swing": (hi[1] - lo[1]) / lo[1] if lo[1] else None,
            "qty": sum(r[3] or 0 for r in g) / len(g), "sold": sum(r[4] or 0 for r in g), "n": len(priced),
        })
    return out


PLAN_MIN_SNAPS = 12


def trade_plan(db, item_id, now, days=WINDOW_DAYS):
    """低買高賣計畫：用近 7 天「最低價」的分佈定出買入區（最便宜的 25% 時間）與賣出區（最貴的 25% 時間）。"""
    mins = sorted(r[0] for r in db.execute(
        "SELECT min_price FROM item_stats WHERE item_id=? AND ts>=? AND min_price IS NOT NULL", (item_id, now - days * 86400)))
    out = {"n": len(mins), "need": PLAN_MIN_SNAPS, "ready": len(mins) >= PLAN_MIN_SNAPS}
    if not out["ready"]:
        return out
    buy_at, sell_at = pct(mins, 0.25), pct(mins, 0.75)
    net = sell_at * (1 - AH_CUT) - buy_at
    cur = db.execute("SELECT MIN(unit) FROM latest WHERE item_id=? AND unit>0", (item_id,)).fetchone()[0]
    # 現在可以掃的低價貨：單價不高於買入區的所有掛單
    sq, sc = db.execute("SELECT COALESCE(SUM(qty),0), COALESCE(SUM(qty*unit),0) FROM latest "
                        "WHERE item_id=? AND unit>0 AND unit<=?", (item_id, buy_at)).fetchone()
    # 掃完之後的下一個價位（掃完低價貨後，市場最低價會變成這個）
    nxt = db.execute("SELECT MIN(unit) FROM latest WHERE item_id=? AND unit>?", (item_id, buy_at)).fetchone()[0]
    if cur is None:
        signal = "none"
    elif net <= 0:
        signal = "flat"
    elif cur <= buy_at:
        signal = "buy"
    elif cur >= sell_at:
        signal = "sell"
    else:
        signal = "wait"
    out.update({
        "buy_at": buy_at, "sell_at": sell_at, "net": net, "net_pct": net / buy_at if buy_at else None,
        "lo": mins[0], "hi": mins[-1], "cur": cur,
        "pos": bisect.bisect_right(mins, cur) / len(mins) if cur else None,
        "sweep_qty": sq, "sweep_cost": sc, "sweep_profit": sq * sell_at * (1 - AH_CUT) - sc, "next_price": nxt,
        "signal": signal,
    })
    return out


def item_detail(db, item_id, days=7):
    last = last_snapshot(db)
    now = last["ts"] if last else int(time.time())
    allrows = [list(r) for r in db.execute(
        "SELECT ts, min_price, market, qty, sold FROM item_stats WHERE item_id=? ORDER BY ts", (item_id,))]
    series = [r for r in allrows if r[0] >= now - days * 86400]
    hp = hour_profile([(r[0], r[1]) for r in series])
    wd_s, wd_n = [0.0] * 7, [0] * 7
    for ts, mn, _, _, _ in series:
        if mn:
            d = time.localtime(ts).tm_wday
            wd_s[d] += mn
            wd_n[d] += 1

    def rng(sec):
        priced = [r for r in allrows if r[1] and r[0] >= now - sec]
        if not priced:
            return None
        lo, hi = min(priced, key=lambda r: r[1]), max(priced, key=lambda r: r[1])
        return {"lo": lo[1], "lo_ts": lo[0], "hi": hi[1], "hi_ts": hi[0],
                "avg": sum(r[1] for r in priced) / len(priced), "n": len(priced)}

    depth = [list(r) for r in db.execute(
        "SELECT unit, SUM(qty), COUNT(*) FROM latest WHERE item_id=? AND unit>0 GROUP BY unit ORDER BY unit LIMIT 40", (item_id,))]
    info = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    summ = db.execute("SELECT * FROM summary WHERE item_id=?", (item_id,)).fetchone()
    return {
        "item_id": item_id,
        "info": dict(info) if info else None,
        "summary": dict(summ) if summ else None,
        "series": series,
        "ranges": {"d1": rng(86400), "d7": rng(7 * 86400), "d30": rng(30 * 86400), "all": rng(10 ** 10)},
        "daily": hilo(allrows, day_key)[-30:][::-1],
        "weekly": hilo(allrows, week_key)[-12:][::-1],
        "hours": [{"h": h, "price": v, "n": n} for h, (v, n) in enumerate(hp)],
        "best": best_hours(hp),
        "wdays": [{"d": d, "price": (wd_s[d] / wd_n[d] if wd_n[d] else None), "n": wd_n[d]} for d in range(7)],
        "depth": depth,
        "plan": trade_plan(db, item_id, now),
        "watched": bool(db.execute("SELECT 1 FROM watch WHERE item_id=?", (item_id,)).fetchone()),
    }


def set_watch(db, item_id, on):
    if on:
        db.execute("INSERT OR IGNORE INTO watch VALUES(?,?)", (item_id, int(time.time())))
    else:
        db.execute("DELETE FROM watch WHERE item_id=?", (item_id,))
    db.commit()


def stats(db):
    r = db.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM snapshots").fetchone()
    last = db.execute("SELECT auctions FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    return {
        "snapshots": r[0], "first_ts": r[1], "last_ts": r[2], "listings": last[0] if last else 0,
        "items": db.execute("SELECT COUNT(*) FROM summary").fetchone()[0],
        "named": db.execute("SELECT COUNT(*) FROM summary s JOIN items i ON i.id=s.item_id WHERE i.name IS NOT NULL").fetchone()[0],
        "watching": db.execute("SELECT COUNT(*) FROM watch").fetchone()[0],
    }
