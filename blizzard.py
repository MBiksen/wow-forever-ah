"""Blizzard Battle.net Game Data API client (標準函式庫即可，不需安裝套件)。"""
import base64
import gzip
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime

VERSIONS = {
    "forever": "永恆 (WoW Forever)",
    "classic1x": "經典永恆版 (Classic Era)",
    "classicann": "週年紀念版 (Anniversary)",
    "classic": "經典進度版 (Progression)",
}
LOCALES = {"tw": "zh_TW", "kr": "ko_KR", "us": "en_US", "eu": "en_GB"}
DEFAULT_AHS = [{"id": 2, "name": "聯盟拍賣場"}, {"id": 6, "name": "部落拍賣場"}, {"id": 7, "name": "中立拍賣場"}]
UA = "ah-tracker/1.0"


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(f"HTTP {status}: {msg}")
        self.status = status


class Client:
    def __init__(self, client_id, client_secret, region="tw", version="forever"):
        self.client_id = client_id
        self.client_secret = client_secret
        self.region = region
        self.version = version
        self.locale = LOCALES.get(region, "en_US")
        self.host = f"https://{region}.api.blizzard.com"
        self._token = None
        self._token_exp = 0

    # ---- low level -------------------------------------------------------
    def _open(self, url, headers, data=None, timeout=90):
        headers = dict(headers)
        headers.setdefault("User-Agent", UA)
        headers.setdefault("Accept-Encoding", "gzip")
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return r.status, r.headers, body
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, e.headers, b""
            detail = ""
            try:
                raw = e.read()
                if e.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                detail = raw[:300].decode("utf-8", "replace")
            except Exception:
                pass
            raise ApiError(e.code, detail or e.reason)
        except urllib.error.URLError as e:
            raise ApiError(0, f"連線失敗：{e.reason}")

    def token(self):
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        _, _, body = self._open(
            "https://oauth.battle.net/token",
            {"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            data=b"grant_type=client_credentials",
            timeout=30,
        )
        d = json.loads(body)
        self._token = d["access_token"]
        self._token_exp = time.time() + int(d.get("expires_in", 3600))
        return self._token

    def get(self, path, kind="dynamic", version=None, extra_headers=None):
        """回傳 (status, headers, json 或 None)。"""
        ns = f"{kind}-{version or self.version}-{self.region}"
        q = urllib.parse.urlencode({"namespace": ns, "locale": self.locale})
        headers = {"Authorization": f"Bearer {self.token()}"}
        if extra_headers:
            headers.update(extra_headers)
        status, h, body = self._open(f"{self.host}{path}?{q}", headers)
        return status, h, (json.loads(body) if body else None)

    # ---- high level ------------------------------------------------------
    @property
    def forever(self):
        return self.version == "forever"

    def realms(self):
        if self.forever:
            # 永恆沒有「伺服器」的概念：各規則集（PvP／普通）共用同一批拍賣場，所以只給一個選項。
            self.get("/data/wow/ruleset/index")
            return [{"id": 1, "name": f"WoW Forever {self.region.upper()}（PvP 與普通共用拍賣場）"}]
        _, _, idx = self.get("/data/wow/connected-realm/index")
        out = []
        for cr in idx.get("connected_realms", []):
            m = re.search(r"connected-realm/(\d+)", cr.get("href", ""))
            if not m:
                continue
            rid = int(m.group(1))
            try:
                _, _, d = self.get(f"/data/wow/connected-realm/{rid}")
                names = [_name(r.get("name")) for r in d.get("realms", [])]
                cat = next((_name(r.get("category")) for r in d.get("realms", []) if r.get("category")), "")
            except ApiError:
                names, cat = [], ""
            label = " / ".join(n for n in names if n) or f"Realm {rid}"
            out.append({"id": rid, "name": f"【{cat}】{label}" if cat else label})
        out.sort(key=lambda r: r["name"])
        return out

    def auction_houses(self, realm_id):
        if self.forever:
            _, _, d = self.get(f"/data/wow/ruleset/{realm_id}/auctions/index")
            out = []
            for a in d.get("auctions", []):
                n = 0
                for sub in ("", "/commodities"):
                    _, _, h = self.get(f"/data/wow/ruleset/{realm_id}/auctions/{a['id']}{sub}")
                    n += len((h or {}).get("auctions") or [])
                if n:   # 空的拍賣場（尚未啟用的分流）不列出
                    out.append({"id": a["id"], "name": f"{_name(a.get('name'))} #{a['id']}（目前 {n:,} 筆）"})
            return out
        try:
            _, _, d = self.get(f"/data/wow/connected-realm/{realm_id}/auctions/index")
            ahs = [{"id": a["id"], "name": _name(a.get("name")) or f"AH {a['id']}"} for a in d.get("auctions", [])]
            return ahs or DEFAULT_AHS
        except ApiError:
            return DEFAULT_AHS

    def auctions(self, realm_id, ah_id, if_modified_since=None):
        """回傳 (auctions list, last_modified_ts, last_modified_raw)；未更新則回傳 None。"""
        extra = {"If-Modified-Since": if_modified_since} if if_modified_since else None
        base = f"/data/wow/ruleset/{realm_id}/auctions/{ah_id}" if self.forever else f"/data/wow/connected-realm/{realm_id}/auctions/{ah_id}"
        status, h, d = self.get(base, extra_headers=extra)
        if status == 304 or d is None:
            return None
        if self.forever:
            # 永恆把可堆疊的材料（commodities，用 unit_price）和一般物品分成兩個端點，合併成一份快照
            _, _, cm = self.get(base + "/commodities")
            d = {"auctions": (d.get("auctions") or []) + ((cm or {}).get("auctions") or [])}
        raw = h.get("Last-Modified")
        ts = None
        if raw:
            try:
                ts = int(parsedate_to_datetime(raw).timestamp())
            except Exception:
                ts = None
        return d.get("auctions", []), ts, raw

    def media_icon(self, item_id, version):
        try:
            _, _, md = self.get(f"/data/wow/media/item/{item_id}", kind="static", version=version)
            return next((a.get("value") for a in md.get("assets", []) if a.get("key") == "icon"), None)
        except ApiError:
            return None

    def item(self, item_id, icon=None):
        """icon：已經有圖示網址時傳入，就不再多查一次圖示（重抓提示框內容時可省下一半的請求）。"""
        last = None
        # 永恆的物品資料庫不完整（許多舊物品會 404），查不到時改查經典版的資料
        for ver in dict.fromkeys([self.version, "classic1x", "classic"]):
            try:
                _, _, d = self.get(f"/data/wow/item/{item_id}", kind="static", version=ver)
            except ApiError as e:
                last = e
                if e.status in (401, 403, 429) or e.status == 0:
                    raise
                continue
            if not icon:
                try:
                    _, _, md = self.get(f"/data/wow/media/item/{item_id}", kind="static", version=ver)
                    icon = next((a.get("value") for a in md.get("assets", []) if a.get("key") == "icon"), None)
                except ApiError:
                    pass
            return {
                "icon": icon, "req_level": d.get("required_level") or 0,
                "name": _name(d.get("name")) or f"#{item_id}",
                "quality": (d.get("quality") or {}).get("type", ""),
                "cls": _name((d.get("item_class") or {}).get("name")),
                "subcls": _name((d.get("item_subclass") or {}).get("name")),
                "sell_price": d.get("sell_price") or 0,
                "level": d.get("level") or 0,
                "tip": json.dumps(build_tip(d), ensure_ascii=False, separators=(",", ":")),
            }
        raise last or ApiError(404, "item not found")


def url_ok(url, timeout=20):
    """圖示網址是否真的存在（Blizzard 的圖庫有些檔案會回 403）。網路錯誤時回傳 None 表示無法判斷。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code in (403, 404, 410) else None
    except Exception:
        return None


def _ds(v):
    """取出 API 裡各種形式的顯示文字（字串、{display_string}、{display:{display_string}}、{name}）。"""
    if isinstance(v, dict):
        return _ds(v.get("display_string") or v.get("display") or v.get("name"))
    return re.sub(r"\s+", " ", v).strip() if isinstance(v, str) else ""


def build_tip(d):
    """把物品 API 的 preview_item 整理成遊戲內提示框的每一行。
    每行是 [樣式, 文字] 或 [樣式, 左, 右]；樣式：'' 白字、'g' 綠字（裝備／使用效果）、'y' 黃字（敘述）、'd' 灰字。"""
    p = d.get("preview_item") or {}
    out = []

    def add(style, text, right=None):
        text, right = _ds(text), _ds(right)
        if text:
            out.append([style, text, right] if right else [style, text])

    add("y", p.get("name_description"))
    add("", p.get("binding"))
    add("", p.get("item_starts_quest"))
    add("", p.get("unique_equipped"))
    add("", p.get("limit_category"))
    inv = p.get("inventory_type") or {}
    if inv.get("type") == "BAG" and p.get("container_slots"):
        add("", p.get("container_slots"))
    elif inv.get("type") and inv.get("type") != "NON_EQUIP":
        add("", inv, None if p.get("is_subclass_hidden") else p.get("item_subclass"))
    w = p.get("weapon") or {}
    if w:
        add("", w.get("damage"), w.get("attack_speed"))
        add("", w.get("dps"))
    add("", p.get("armor"))
    add("", p.get("shield_block"))
    stats = p.get("stats") or []
    for s in stats:
        if not s.get("is_equip_bonus"):
            add("", s)
    add("", p.get("durability"))
    req = p.get("requirements") or {}
    for k in ("level", "skill", "playable_classes", "playable_races", "faction", "reputation", "ability"):
        add("", req.get(k))
    for s in stats:
        if s.get("is_equip_bonus"):
            add("g", s)
    for s in p.get("spells") or []:
        add("g", s.get("description"))
    st = p.get("set") or {}
    if st:
        add("y", st)
        for e in st.get("effects") or []:
            add("d", e)
    rc = p.get("recipe") or {}
    if rc:
        add("", "製造：" + _ds((rc.get("item") or {}).get("name")) if (rc.get("item") or {}).get("name") else "")
        parts = []
        for r in rc.get("reagents") or []:
            n, q = _ds((r.get("reagent") or {}).get("name")), r.get("quantity") or 1
            if n:
                parts.append(n if q == 1 else f"{n} ×{q}")
        add("d", "材料：" + "、".join(parts) if parts else rc.get("reagents_display_string"))
    add("d", p.get("crafting_reagent"))
    desc = _ds(p.get("description") or d.get("description"))
    if desc:
        add("y", f"「{desc}」")
    if d.get("level"):
        add("d", f"物品等級 {d['level']}")
    return out


def _name(v):
    if isinstance(v, dict):
        return v.get("zh_TW") or v.get("en_US") or next(iter(v.values()), "")
    return v or ""
