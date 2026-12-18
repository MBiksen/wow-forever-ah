"""雲端（GitHub Actions）用：抓一份拍賣場快照、補物品名稱，然後匯出靜態網站。

  python collect.py <輸出資料夾> [--force]

需要的環境變數：BLIZZARD_CLIENT_ID、BLIZZARD_CLIENT_SECRET
可選：REGION（預設 tw）、VERSION（forever）、REALM_ID（1）、AH_ID（113）、AH_NAME
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import blizzard
import export
import store

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("AH_DB") or os.path.join(ROOT, "ah.db")


def fetch_names(db, cl, budget_seconds=600):
    """補齊缺少名稱或圖示的物品。回傳新增的數量。"""
    retry_before = int(time.time()) - 86400
    ids = [r[0] for r in db.execute(
        "SELECT item_id FROM summary WHERE item_id NOT IN "
        "(SELECT id FROM items WHERE (name IS NOT NULL AND icon IS NOT NULL AND tip IS NOT NULL) OR fetched>?)", (retry_before,))]
    if not ids:
        return 0

    icons = dict(db.execute("SELECT id, icon FROM items WHERE icon IS NOT NULL AND icon<>''"))

    def fetch(iid):
        try:
            return iid, cl.item(iid, icons.get(iid)), None
        except blizzard.ApiError as e:
            return iid, None, e.status
        except Exception:
            return iid, None, 0

    done, start = 0, time.time()
    with ThreadPoolExecutor(max_workers=16) as pool:     # 遠低於 Blizzard 每秒 100 次的上限
        for i in range(0, len(ids), 160):
            stop = False
            for iid, it, err in pool.map(fetch, ids[i:i + 160]):
                now = int(time.time())
                if it:
                    db.execute("INSERT OR REPLACE INTO items(id,name,quality,cls,subcls,sell_price,level,fetched,failed,icon,req_level,tip) "
                               "VALUES(?,?,?,?,?,?,?,?,0,?,?,?)",
                               (iid, it["name"], it["quality"], it["cls"], it["subcls"], it["sell_price"], it["level"], now, it["icon"], it["req_level"], it["tip"]))
                    done += 1
                elif err in (0, 401, 403, 429):
                    stop = True
                else:
                    # 查不到：只記下時間（一天後重試），不要蓋掉之前已經抓到的名稱與圖示
                    db.execute("INSERT INTO items(id,fetched,failed) VALUES(?,?,1) "
                               "ON CONFLICT(id) DO UPDATE SET fetched=excluded.fetched, failed=1", (iid, now))
            db.commit()
            if stop or time.time() - start > budget_seconds:
                break
    return done


def fix_icons(db, cl):
    """Blizzard 永恆版圖庫的部分圖示時好時壞（間歇性 403）。打不開的改用穩定的經典版圖示；
    經典版也沒有的維持原樣（網站會把載入失敗的圖隱藏）。回傳修正的物品數。"""
    import json
    checked = set(json.loads(store.kv_get(db, "icons_ok") or "[]"))
    noalt = set(json.loads(store.kv_get(db, "icons_noalt") or "[]"))
    urls = [r[0] for r in db.execute("SELECT DISTINCT icon FROM items WHERE icon IS NOT NULL AND icon<>''") if r[0] not in checked]
    if not urls:
        return 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        status = dict(zip(urls, pool.map(blizzard.url_ok, urls)))
    fixed = 0
    for url, ok in status.items():
        if ok:
            checked.add(url)
        elif ok is False:
            for (iid,) in db.execute("SELECT id FROM items WHERE icon=?", (url,)).fetchall():
                if iid in noalt:
                    continue
                alt = next((u for u in (cl.media_icon(iid, v) for v in ("classic1x", "classic")) if u and u != url and blizzard.url_ok(u)), None)
                if alt:
                    checked.add(alt)
                    db.execute("UPDATE items SET icon=? WHERE id=?", (alt, iid))
                    fixed += 1
                else:
                    noalt.add(iid)
    db.execute("INSERT OR REPLACE INTO kv VALUES('icons_ok', ?)", (json.dumps(sorted(checked)),))
    db.execute("INSERT OR REPLACE INTO kv VALUES('icons_noalt', ?)", (json.dumps(sorted(noalt)),))
    db.commit()
    return fixed


def set_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")
    print(f"{name}={value}")


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "site"
    force = "--force" in sys.argv
    region = os.environ.get("REGION", "tw")
    version = os.environ.get("VERSION", "forever")
    realm_id = int(os.environ.get("REALM_ID", "1"))
    ah_id = int(os.environ.get("AH_ID", "113"))
    ah_name = os.environ.get("AH_NAME", f"拍賣場 #{ah_id}")
    cid, sec = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not cid or not sec:
        sys.exit("缺少 BLIZZARD_CLIENT_ID 或 BLIZZARD_CLIENT_SECRET（請在 repo 的 Settings → Secrets and variables → Actions 設定）")

    cl = blizzard.Client(cid, sec, region, version)
    db = store.connect(DB_PATH)
    if store.migrate(db):
        store.rebuild_summary(db)

    target = f"{region}/{version}/{realm_id}/{ah_id}"
    prev = store.kv_get(db, "target")
    if prev and prev != target:
        sys.exit(f"資料庫裡是 {prev} 的資料，但現在設定為 {target}。不同拍賣場的資料不能混在一起。")

    new = False
    res = cl.auctions(realm_id, ah_id, store.kv_get(db, "last_modified"))
    if res is None:
        print("拍賣場資料尚未更新")
    else:
        auctions, ts, raw = res
        ts = ts or int(time.time())
        if auctions and store.ingest(db, ts, auctions):
            store.kv_set(db, "target", target)
            if raw:
                store.kv_set(db, "last_modified", raw)
            store.rebuild_summary(db)
            new = True
            print(f"已寫入快照：{len(auctions)} 筆拍賣")
        else:
            print("沒有新的快照")

    names = fetch_names(db, cl)
    print(f"補上 {names} 個物品名稱")
    icons = fix_icons(db, cl)
    print(f"修正 {icons} 個失效的圖示")

    changed = new or names > 0 or icons > 0 or force
    if changed:
        t = time.time()
        n = export.write_site(db, out_dir, os.path.join(ROOT, "static"), {"ah_name": ah_name, "local": False})
        print(f"已匯出 {n} 個物品，耗時 {time.time() - t:.1f} 秒")
    # 收成單一檔案，方便上傳保存
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.execute("PRAGMA journal_mode=DELETE")
    db.close()
    set_output("changed", "true" if changed else "false")
    set_output("new_snapshot", "true" if new else "false")


if __name__ == "__main__":
    main()
