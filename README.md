# 台股模擬盤（測試用）

用假錢跑的台股模擬交易，不碰真錢、不是投資建議。

每個交易日台北 18:00，GitHub Actions 會自動：

1. 從證交所抓當天全市場的官方行情（每 2 秒最多一次請求），存進資料庫（放在 Actions 快取，不在 repo 裡）
2. 照固定的策略和排名選股規則，在模擬帳本上買賣
3. 把帳本 commit 回 `ledger/`

## 帳本

- `ledger/state.json`：15 檔權值股 × 多種技術指標策略，每個帳戶 100 萬，0050 買進持有當基準
- `ledger/rank_state.json`：每月換股的排名選股（指數增強、市值加權、前 20 名等權）
- `ledger/status.json`：上次執行有沒有成功
- `ledger/paper.log`：執行紀錄

## 自己跑

```
pip install -r requirements.txt
python paper_trade.py init --state ledger/state.json
python paper_trade.py init-rank --state ledger/state.json
python paper_trade.py run --state ledger/state.json
python paper_trade.py status --state ledger/state.json
```

第一次會從證交所補一年多的資料，大約要半小時到一小時。

資料來源：臺灣證券交易所、公開資訊觀測站、FinMind（除權息金額）。
