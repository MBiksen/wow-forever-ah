"""把資料庫匯出成網站用的靜態 JSON（data/status.json、data/index.json、data/item/<id>.json）。"""
import json
import os
import shutil
import time

import store

DETAIL_DAYS = 30     # 物品頁提供的每小時明細天數
VERSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
SPARK_POINTS = 24

ROW_COLS = ["item_id", "name", "quality", "cls", "subcls", "icon", "vendor", "vendor_qty", "req_level",
            "cur_min", "cur_market", "cur_qty", "avg_market", "med", "p10", "p90", "volat", "sold_day",
            "buy_hour", "sell_hour", "margin", "margin_pct", "profit_day", "vs_med", "n_snaps", "lo7", "hi7", "chg24"]
PLAN_COLS = ["ready", "n", "buy_at", "sell_at", "net", "net_pct", "pos", "sweep_qty", "sweep_cost", "sweep_profit", "signal"]


def _r(v):
    """縮短浮點數，減少檔案大小。"""
    if isinstance(v, float):
        return round(v, 4) if abs(v) < 100 else round(v)
    return v


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def app_version():
    """網站版本號，來自專案根目錄的 VERSION 檔。"""
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def status(db, extra=None):
    out = store.stats(db)
    out.update({"window_days": store.WINDOW_DAYS, "share": store.SHARE, "ah_cut": store.AH_CUT,
                "plan_need": store.PLAN_MIN_SNAPS, "detail_days": DETAIL_DAYS, "generated": int(time.time()),
                "app_version": app_version()})
    out.update(extra or {})
    return out


def index(db, plans=None):
    """所有物品的摘要列，用欄位陣列壓縮。plans: {item_id: plan}，沒給就現算。"""
    rows = [dict(r) for r in db.execute(store.SELECT_ROW + store.JOINS["all"] + store.JOIN_TAIL + "ORDER BY b.item_id")]
    store.attach_sparks(db, rows, points=SPARK_POINTS)
    last = store.last_snapshot(db)
    now = last["ts"] if last else 0
    out = []
    for r in rows:
        p = (plans or {}).get(r["item_id"]) or store.trade_plan(db, r["item_id"], now)
        out.append([_r(r.get(c)) for c in ROW_COLS] + [_r(p.get(c)) for c in PLAN_COLS] + [r.get("spark") or []])
    return {"cols": ROW_COLS + ["p_" + c for c in PLAN_COLS] + ["spark"], "rows": out}


def tips(db):
    """物品提示框內容（遊戲內滑鼠移到物品上看到的那些行），{物品 ID: 行陣列}。網站第一次需要時才載入。"""
    out = {}
    for iid, tip in db.execute("SELECT id, tip FROM items WHERE tip IS NOT NULL AND tip<>'[]' "
                               "AND id IN (SELECT item_id FROM summary)"):
        try:
            out[iid] = json.loads(tip)
        except ValueError:
            pass
    return out


def item(db, item_id):
    d = store.item_detail(db, item_id, DETAIL_DAYS)
    for k in ("hours", "wdays", "best", "watched"):      # 這些由瀏覽器依所選期間計算
        d.pop(k, None)
    if d["summary"]:
        d["summary"] = {k: _r(v) for k, v in d["summary"].items()}
    if d["info"]:
        d["info"] = {k: d["info"].get(k) for k in ("name", "quality", "cls", "subcls", "icon", "sell_price", "req_level", "level")}
    for key in ("daily", "weekly"):
        d[key] = [{k: _r(v) for k, v in row.items()} for row in d[key]]
    d["ranges"] = {k: ({a: _r(b) for a, b in v.items()} if v else None) for k, v in d["ranges"].items()}
    d["plan"] = {k: _r(v) for k, v in d["plan"].items()}
    return d


def write_site(db, out_dir, static_dir, extra_status=None):
    """產生完整的靜態網站到 out_dir。"""
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(os.path.join(out_dir, "data", "item"))
    shutil.copy(os.path.join(static_dir, "index.html"), os.path.join(out_dir, "index.html"))
    open(os.path.join(out_dir, ".nojekyll"), "w").close()
    plans = {}
    ids = [r[0] for r in db.execute("SELECT item_id FROM summary")]
    for iid in ids:
        d = item(db, iid)
        plans[iid] = d["plan"]
        with open(os.path.join(out_dir, "data", "item", f"{iid}.json"), "w", encoding="utf-8") as f:
            f.write(dumps(d))
    with open(os.path.join(out_dir, "data", "index.json"), "w", encoding="utf-8") as f:
        f.write(dumps(index(db, plans)))
    with open(os.path.join(out_dir, "data", "tips.json"), "w", encoding="utf-8") as f:
        f.write(dumps(tips(db)))
    with open(os.path.join(out_dir, "data", "status.json"), "w", encoding="utf-8") as f:
        f.write(dumps(status(db, extra_status)))
    return len(ids)
