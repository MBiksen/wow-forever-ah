"""WoW 經典版拍賣場追蹤器：本機小網站 + 背景定時抓取。

  python server.py          正式模式（第一次請到「設定」頁填入 API 金鑰）
  python server.py --demo   模擬資料預覽（不需要金鑰）
"""
import json
import os
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import blizzard
import export
import store

ROOT = os.path.dirname(os.path.abspath(__file__))
DEMO = "--demo" in sys.argv
PORT = 8788 if DEMO else 8787
DB_PATH = os.path.join(ROOT, "demo.db" if DEMO else "ah.db")
CFG_PATH = os.path.join(ROOT, "config.json")
POLL_SECONDS = 600


def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


class Collector:
    def __init__(self):
        self.cfg = load_cfg()
        self.client = None
        self.state = "idle"
        self.msg = ""
        self.error = ""
        self.next_check = 0
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.name_wake = threading.Event()
        self.names_left = 0

    def get_client(self):
        c = self.cfg
        if not (c.get("client_id") and c.get("client_secret")):
            return None
        if self.client is None:
            self.client = blizzard.Client(c["client_id"], c["client_secret"], c.get("region", "tw"), c.get("version", "forever"))
        return self.client

    def update_cfg(self, patch):
        with self.lock:
            self.cfg.update(patch)
            save_cfg(self.cfg)
            self.client = None

    def ready(self):
        return bool(self.get_client() and self.cfg.get("realm_id") and self.cfg.get("ah_id"))

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
        threading.Thread(target=self.name_loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                self.tick()
                self.error = ""
            except Exception as e:  # 網路或 API 錯誤：記錄後下一輪再試
                self.error = str(e)
            self.state = "idle"
            self.next_check = time.time() + POLL_SECONDS
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()

    def tick(self):
        if not self.ready():
            self.msg = "尚未完成設定"
            return
        db = store.connect(DB_PATH)
        try:
            # 換伺服器或陣營時資料不能混在一起
            target = f"{self.cfg.get('region')}/{self.cfg.get('version')}/{self.cfg['realm_id']}/{self.cfg['ah_id']}"
            prev = store.kv_get(db, "target")
            if prev and prev != target:
                self.msg = "設定的伺服器/陣營與資料庫內的資料不同，已暫停抓取。請到設定頁改回，或刪除 ah.db 重新開始。"
                return
            self.state = "fetching"
            res = self.get_client().auctions(self.cfg["realm_id"], self.cfg["ah_id"], store.kv_get(db, "last_modified"))
            if res is None:
                self.msg = "拍賣場資料尚未更新"
                return
            auctions, ts, raw = res
            last = store.last_snapshot(db)
            if ts is None:
                ts = int(time.time())
                if last and ts - last["ts"] < 55 * 60:
                    return
            if not auctions:
                self.msg = "API 回傳 0 筆拍賣（可能是 Blizzard 端暫時沒有資料）"
                return
            self.state = "analyzing"
            if store.ingest(db, ts, auctions):
                store.kv_set(db, "target", target)
                if raw:
                    store.kv_set(db, "last_modified", raw)
                store.rebuild_summary(db)
                self.msg = f"已寫入快照：{len(auctions)} 筆拍賣"
                self.name_wake.set()
            else:
                self.msg = "拍賣場資料尚未更新"
        finally:
            db.close()

    def name_loop(self):
        """背景補齊物品名稱。"""
        while True:
            self.name_wake.wait(300)
            self.name_wake.clear()
            if not self.get_client():
                continue
            db = store.connect(DB_PATH)
            try:
                retry_before = int(time.time()) - 86400
                ids = [r[0] for r in db.execute(
                    "SELECT item_id FROM (SELECT item_id FROM summary UNION SELECT item_id FROM watch) "
                    "WHERE item_id NOT IN (SELECT id FROM items WHERE (name IS NOT NULL AND icon IS NOT NULL AND tip IS NOT NULL) OR fetched>?)", (retry_before,))]
                cl = self.get_client()
                cl.token()

                icons = dict(db.execute("SELECT id, icon FROM items WHERE icon IS NOT NULL AND icon<>''"))

                def fetch(iid):
                    try:
                        return iid, cl.item(iid, icons.get(iid)), None
                    except blizzard.ApiError as e:
                        return iid, None, e.status
                    except Exception:
                        return iid, None, 0

                self.names_left = len(ids)
                with ThreadPoolExecutor(max_workers=16) as pool:    # 遠低於 Blizzard 每秒 100 次的上限
                    for start in range(0, len(ids), 160):
                        stop = False
                        for iid, it, err in pool.map(fetch, ids[start:start + 160]):
                            if it:
                                db.execute("INSERT OR REPLACE INTO items(id,name,quality,cls,subcls,sell_price,level,fetched,failed,icon,req_level,tip) VALUES(?,?,?,?,?,?,?,?,0,?,?,?)",
                                           (iid, it["name"], it["quality"], it["cls"], it["subcls"], it["sell_price"], it["level"], int(time.time()), it["icon"], it["req_level"], it["tip"]))
                            elif err in (0, 401, 403, 429):
                                stop = True
                            else:
                                db.execute("INSERT INTO items(id,fetched,failed) VALUES(?,?,1) "
                                           "ON CONFLICT(id) DO UPDATE SET fetched=excluded.fetched, failed=1", (iid, int(time.time())))
                        db.commit()
                        self.names_left = max(0, len(ids) - start - 160)
                        if stop:
                            time.sleep(30)
                            break
                self.names_left = 0
            except Exception:
                pass
            finally:
                db.close()


COL = Collector()
INDEX_CACHE = (None, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            with open(os.path.join(ROOT, "static", "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path.startswith("/data/"):
            try:
                return self.data_get(u.path[6:])
            except Exception as e:
                return self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
        if not u.path.startswith("/api/"):
            return self.send_json({"error": "not found"}, 404)
        try:
            self.api_get(u.path[5:], q)
        except blizzard.ApiError as e:
            self.send_json({"error": str(e)}, 502)
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def data_get(self, path):
        """與雲端靜態網站相同格式的資料檔，讓同一份前端在本機也能用。"""
        global INDEX_CACHE
        db = store.connect(DB_PATH)
        try:
            if path == "status.json":
                return self.send_json(export.status(db, {
                    "ah_name": "示範" if DEMO else (COL.cfg.get("ah_name") or ""), "local": True, "demo": DEMO,
                    "configured": DEMO or COL.ready(), "names_left": COL.names_left}))
            if path == "index.json":
                st = store.stats(db)
                key = (st["last_ts"], st["named"])
                if INDEX_CACHE[0] != key:
                    INDEX_CACHE = (key, export.index(db))
                return self.send_json(INDEX_CACHE[1])
            if path == "tips.json":
                return self.send_json(export.tips(db))
            if path.startswith("item/") and path.endswith(".json"):
                return self.send_json(export.item(db, int(path[5:-5])))
            self.send_json({"error": "not found"}, 404)
        finally:
            db.close()

    def api_get(self, path, q):
        db = store.connect(DB_PATH)
        try:
            if path == "status":
                c = COL.cfg
                out = store.stats(db)
                out.update({
                    "demo": DEMO, "configured": DEMO or COL.ready(),
                    "cfg": {k: c.get(k) for k in ("region", "version", "realm_id", "realm_name", "ah_id", "ah_name")},
                    "client_id": c.get("client_id", ""), "has_secret": bool(c.get("client_secret")),
                    "versions": blizzard.VERSIONS,
                    "names_left": COL.names_left,
                    "collector": {"state": COL.state, "msg": COL.msg, "error": COL.error, "next_check": int(COL.next_check)},
                    "window_days": store.WINDOW_DAYS, "share": store.SHARE, "ah_cut": store.AH_CUT,
                })
                return self.send_json(out)
            if path == "items":
                return self.send_json(store.list_items(
                    db, q.get("view", "all"), q.get("q", "").strip(), q.get("sort", "cur_qty"), q.get("dir", "desc") != "asc",
                    int(q.get("page", 0)), min(int(q.get("size", 50)), 200),
                    q.get("cls", ""), q.get("subcls", ""), q.get("quality", ""), q.get("stock") == "1"))
            if path == "categories":
                return self.send_json(store.categories(db))
            if path == "recommend":
                return self.send_json(store.recommend(db, float(q.get("min_price") or 0), float(q.get("min_sold") or 1)))
            if path.startswith("item/"):
                return self.send_json(store.item_detail(db, int(path[5:]), min(int(q.get("days", 7)), store.KEEP_DAYS)))
            if path == "realms":
                cl = COL.get_client()
                if not cl:
                    return self.send_json({"error": "請先填入 Client ID 與 Secret"}, 400)
                return self.send_json({"realms": cl.realms()})
            if path == "ahs":
                return self.send_json({"ahs": COL.get_client().auction_houses(int(q["realm_id"]))})
            self.send_json({"error": "not found"}, 404)
        finally:
            db.close()

    def do_POST(self):
        # 只接受本頁面送出的 JSON 請求，避免其他網站代你操作
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send_json({"error": "forbidden"}, 403)
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self.send_json({"error": "bad content type"}, 400)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            path = urlparse(self.path).path
            if path == "/api/watch":
                db = store.connect(DB_PATH)
                try:
                    store.set_watch(db, int(body["item_id"]), bool(body.get("on")))
                finally:
                    db.close()
                COL.name_wake.set()
                return self.send_json({"ok": True})
            if DEMO:
                return self.send_json({"error": "示範模式無法變更設定"}, 400)
            if path == "/api/config":
                patch = {k: body[k] for k in ("client_id", "client_secret", "region", "version", "realm_id", "realm_name", "ah_id", "ah_name")
                         if k in body and body[k] not in ("", None)}
                COL.update_cfg(patch)
                if "client_id" in patch or "client_secret" in patch:
                    COL.get_client().token()   # 立即驗證金鑰
                COL.wake.set()
                return self.send_json({"ok": True})
            if path == "/api/collect":
                COL.wake.set()
                return self.send_json({"ok": True})
            self.send_json({"error": "not found"}, 404)
        except blizzard.ApiError as e:
            self.send_json({"error": f"Blizzard API 驗證失敗（{e}）"}, 400)
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)


def main():
    if DEMO:
        db = store.connect(DB_PATH)
        if not store.last_snapshot(db):
            print("產生模擬資料中…")
            import demo
            demo.build(db)
        db.close()
    else:
        db = store.connect(DB_PATH)
        if store.migrate(db):
            store.rebuild_summary(db)
        db.close()
        COL.start()
        COL.name_wake.set()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"拍賣場追蹤器執行中：{url}   （Ctrl+C 結束）")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
