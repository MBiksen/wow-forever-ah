# 永恆拍賣場資料庫

WoW Forever（永恆）拍賣場的價格追蹤網站。資料來自 Blizzard 官方 Game Data API，約每小時更新一次。

## 運作方式

- `.github/workflows/collect.yml`：GitHub Actions 每小時執行，抓取拍賣場快照、更新資料庫、產生靜態網站並發佈到 GitHub Pages。
- 資料庫（SQLite）壓縮後存放在本 repo 的 `data` Release 裡。
- `static/index.html`：網站本體，讀取 `data/*.json`。關注清單存在瀏覽器的 localStorage。

## 需要的設定

在 repo 的 Settings → Secrets and variables → Actions 新增兩個 secret：

- `BLIZZARD_CLIENT_ID`
- `BLIZZARD_CLIENT_SECRET`

並在 Settings → Pages 把 Source 設為 **GitHub Actions**。

要換拍賣場，修改 `collect.yml` 裡的 `AH_ID` 與 `AH_NAME`，並刪除 `data` Release 裡的 `ah.db.gz`（不同拍賣場的資料不能混在一起）。

## 本機執行

```
py server.py          # 本機版，金鑰填在設定頁
py server.py --demo   # 模擬資料預覽
```

非官方工具，與 Blizzard Entertainment 無關。
