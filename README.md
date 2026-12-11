# 今彩539 API（ok 小紅 版）

由 boss 上傳的 Manus 版程式（`lottery539-api-program_0_7lb6.txt`）整理重寫。
只保留公開的今彩539查詢端點，移除 Manus OAuth、管理員統計、storage proxy
與 Google Drive proxy（那些需要 Manus 密鑰／資料庫，公開暴露不安全）。
無第三方套件，Python 3 標準函式庫即可執行。

## 執行

```bash
python3 server.py            # 預設 http://127.0.0.1:8539
HOST=0.0.0.0 PORT=8080 python3 server.py   # 部署到外部主機時
```

## 端點

| 路徑 | 說明 |
|---|---|
| `GET /api/health` | 健康檢查 |
| `GET /api/539/latest` | 最新一期＋近期開獎（支援 `?since=YYYY-MM-DD`、`?dates=`、`?includeDates=1`、`?refresh=1`） |
| `GET /api/539/daily_cash` | 近期開獎列表（號碼為兩位數字串） |
| `GET /api/539/draws_synced` | 同上，附 `syncedAt` |
| `GET /api/539/lottery_com` | lottery.com.tw 來源 |
| `GET /api/539/pilio` | pilio.idv.tw 來源 |
| `GET /api/draws?date=YYYY-MM-DD` | 指定日期（相容舊備援 API 形狀） |

資料來源：lottery.com.tw、pilio.idv.tw、舊 Manus 備援 API，合併去重後
快取於 `cache.json`。台灣彩券官方 API 從伺服器 IP 直接呼叫會回 403，
故未列為來源。

## 部署到外部主機（取得公開 API 網址）

Muse 本身不提供公開 API 網域；要給 App／外部程式呼叫，需部署到
Render / Railway / Fly.io 等主機（需 boss 自己的帳號）：

- Build command：無（免安裝套件）
- Start command：`HOST=0.0.0.0 python3 server.py`（平台會注入 `PORT`）
