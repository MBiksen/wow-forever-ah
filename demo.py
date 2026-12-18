"""產生模擬資料，讓你在還沒設定 API 前預覽介面。全部都是假的，物品 ID 從 900001 起。"""
import math
import random
import time

import store

NAMES = ["黑蓮花", "夢葉草", "山鼠草", "瘟疫花", "冰蓋草", "符文布", "魔紋布", "瑟銀錠", "祕銀錠", "奧術水晶",
         "大型強光碎片", "幻影之塵", "永恆精華", "厚皮革", "硬甲皮革", "火焰精華", "水之精華", "生命精華",
         "大地精華", "風之精華", "強效法力藥水", "極效治療藥水", "泰坦合劑", "精煉智慧合劑", "猫鼬藥劑",
         "火焰之油", "黑鐵礦石", "源質礦石", "金礦石", "石鱗鰻"]


def poisson(rng, lam):
    if lam <= 0:
        return 0
    L, k, p = math.exp(-min(lam, 50)), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


def build(db, n_items=220, days=8):
    rng = random.Random(7)
    now = int(time.time()) // 3600 * 3600
    items = []
    for i in range(n_items):
        iid = 900001 + i
        name = NAMES[i] if i < len(NAMES) else f"示範商品 {i + 1:03d}"
        items.append({
            "id": iid, "base": math.exp(rng.uniform(math.log(40), math.log(1_500_000))),
            "pop": math.exp(rng.uniform(math.log(0.15), math.log(6))),
            "amp": rng.choice([0, 0.03, 0.06, 0.1, 0.16, 0.24]),
            "wamp": rng.choice([0, 0, 0.05, 0.15]), "walk": 1.0,
            "stack": rng.choice([1, 1, 5, 10, 20]), "live": [],
        })
        db.execute("INSERT OR REPLACE INTO items(id,name,quality,cls,subcls,sell_price,level,fetched) VALUES(?,?,?,?,?,?,?,?)",
                   (iid, "【示範】" + name, rng.choice(["COMMON", "COMMON", "UNCOMMON", "RARE", "EPIC"]), "示範", "模擬資料", 0, 60, now))
    db.execute("INSERT OR IGNORE INTO watch VALUES(?,?)", (900001, now))
    db.execute("INSERT OR IGNORE INTO watch VALUES(?,?)", (900002, now))
    next_id = 1
    for step in range(days * 24, -1, -1):
        ts = now - step * 3600
        lt = time.localtime(ts)
        evening = math.cos(2 * math.pi * (lt.tm_hour - 21) / 24)      # 晚上 9 點需求最高
        out = []
        for it in items:
            it["walk"] *= math.exp(rng.gauss(0, 0.012))
            fair = it["base"] * it["walk"] * (1 + it["amp"] * evening) * (1 + (it["wamp"] if lt.tm_wday == 3 else 0))
            live = [a for a in it["live"] if a[3] > ts]
            live.sort(key=lambda a: a[2])
            for _ in range(poisson(rng, it["pop"] * (1 + 0.7 * evening))):   # 買家：從最便宜的開始買
                if live and live[0][2] <= fair * 1.12:
                    live.pop(0)
            for _ in range(poisson(rng, it["pop"] * (1.05 - 0.3 * evening))):  # 賣家上架
                unit = max(1, int(fair * rng.uniform(0.93, 1.18)))
                live.append([next_id, rng.randint(1, it["stack"]), unit, ts + rng.choice([8, 24, 24, 48]) * 3600])
                next_id += 1
            it["live"] = live
            for aid, q, unit, exp in live:
                left = exp - ts
                tl = "SHORT" if left < 1800 else "MEDIUM" if left < 7200 else "LONG" if left < 28800 else "VERY_LONG"
                out.append({"id": aid, "item": {"id": it["id"]}, "quantity": q, "buyout": unit * q, "time_left": tl})
        store.ingest(db, ts, out)
    store.rebuild_summary(db)
