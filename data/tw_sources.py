"""台股 FinMind 資料與還原權息計算。官方全市場資料在 data/warehouse.py；Yahoo 只當最後備援（data/realtime.py）。

- finmind_prices(...)      FinMind 歷史日 K（原始價格，跟證交所同源）
- finmind_dividend_amounts 公告的精確現金股利、配股比例（補金額用）
- finmind_splits(...)      股票分割／反分割
- finmind_price_factors    回測用：除權息前收盤 → 參考價的等效事件
- adjust(bars, events)     用原始價格和事件自己算還原權息價（結果跟查詢範圍無關，可重現）
- fetch_tw_adjusted(...)   回測用：還原權息日 K

環境變數 FINMIND_TOKEN（選填）：到 finmindtrade.com 免費註冊後拿到，請求額度比較高。
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta

import pandas as pd
import requests

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

BAR_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


class SourceError(Exception):
    """來源暫時抓不到（網路、限流、格式變了）。呼叫端應該整次放棄、下次再試。"""


def _num(v) -> float | None:
    try:
        s = str(v).replace(",", "").strip()
        if s in ("", "--", "---", "-", "X"):
            return None
        return float(s)
    except (TypeError, ValueError):
        return None


def _get_json(url: str, params: dict, timeout: int = 30, retries: int = 3) -> dict:
    last = None
    for attempt in range(retries):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
        time.sleep(2 * (attempt + 1))
    raise SourceError(f"{url} 失敗：{last}")


# ---------------------------------------------------------------- FinMind

def _finmind_token() -> str | None:
    """環境變數 FINMIND_TOKEN，沒有的話讀專案根目錄 .env 裡的 FINMIND_TOKEN=...（.env 不進 git）。"""
    token = os.environ.get("FINMIND_TOKEN")
    if token:
        return token.strip()
    env = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(env):
        with open(env, encoding="utf-8-sig") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                if key.strip() == "FINMIND_TOKEN" and value.strip():
                    return value.strip().strip('"').strip("'")
    return None


def _finmind(dataset: str, symbol: str, start: str, end: str | None = None) -> list[dict]:
    params = {"dataset": dataset, "data_id": symbol, "start_date": start}
    if end:
        params["end_date"] = end
    token = _finmind_token()
    if token:
        params["token"] = token
    try:
        j = _get_json(FINMIND_URL, params)
    except SourceError as e:
        if "HTTP 402" in str(e):
            raise SourceError("FinMind 請求次數超過免費額度（HTTP 402），大約一小時後恢復；"
                              "註冊免費帳號、把 token 填進 .env 可以提高額度") from e
        raise
    if j.get("status") != 200:
        raise SourceError(f"FinMind {dataset} {symbol}：{j.get('msg')}")
    return j.get("data") or []


def finmind_prices(symbol: str, start: str, end: str) -> pd.DataFrame:
    """原始價格日 K（沒有還原權息）。沒成交的日子 FinMind 給 0，丟掉。"""
    rows = _finmind("TaiwanStockPrice", symbol, start, end)
    df = pd.DataFrame([{
        "date": r["date"], "open": r["open"], "high": r["max"], "low": r["min"],
        "close": r["close"], "volume": r["Trading_Volume"],
    } for r in rows], columns=BAR_COLUMNS)
    df = df[(df[["open", "high", "low", "close"]] > 0).all(axis=1)]
    return df.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)


EVENT_COLUMNS = ["date", "cash", "stock_ratio", "split_ratio"]


def finmind_dividend_amounts(symbol: str, start: str) -> dict[str, dict]:
    """公告的精確股利：{除息/除權日: {"cash": 每股現金, "stock_ratio": 配股後股數倍數}}。

    台股面額 10 元，配 X 元股票股利 = 股數乘 (1 + X/10)。同一個除權息日有好幾筆公告（更正、股東會通過）
    時只留最後公告的那筆，不能加總。這份資料只拿來補「金額」，日期以官方除權息結果為準。
    """
    # 公告日可能比除權息日早好幾個月，往前多查一年
    query_from = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    latest: dict[tuple[str, str], tuple[str, float]] = {}
    for r in _finmind("TaiwanStockDividend", symbol, query_from):
        ann = f"{r.get('AnnouncementDate') or ''} {r.get('AnnouncementTime') or ''} {r.get('date') or ''}"
        cash = float(r.get("CashEarningsDistribution") or 0) + float(r.get("CashStatutorySurplus") or 0)
        stock = float(r.get("StockEarningsDistribution") or 0) + float(r.get("StockStatutorySurplus") or 0)
        for kind, d, amount in (("cash", r.get("CashExDividendTradingDate"), cash),
                                ("stock", r.get("StockExDividendTradingDate"), stock)):
            if not d or amount <= 0 or d < start:
                continue
            if (kind, d) not in latest or ann > latest[(kind, d)][0]:
                latest[(kind, d)] = (ann, amount)
    out: dict[str, dict] = {}
    for (kind, d), (_, amount) in latest.items():
        e = out.setdefault(d, {"cash": 0.0, "stock_ratio": 1.0})
        if kind == "cash":
            e["cash"] = amount
        else:
            e["stock_ratio"] = 1 + amount / 10
    return out


def _split_ratio(before: float, after: float) -> float:
    """分割前後價格比換成股數倍數。參考價有四捨五入，取到小數一位；反分割（比例 < 1）要倒過來取整再倒回去。"""
    r = before / after
    return round(r, 1) if r >= 1 else 1 / round(1 / r, 1)


def finmind_splits(symbol: str, start: str) -> dict[str, float]:
    """股票分割／反分割：{日期: 股數倍數}（0050 一拆四 = 4，四合一 = 0.25）。"""
    out = {}
    for r in _finmind("TaiwanStockSplitPrice", symbol, start):
        before, after = float(r.get("before_price") or 0), float(r.get("after_price") or 0)
        if before > 0 and after > 0:
            out[r["date"]] = _split_ratio(before, after)
    return out


def infer_split_ratio(prev_ref: float, open_: float, close: float, limit: float = 0.105) -> float | None:
    """跳空超過漲跌停、又沒有除權息資料時，判斷是不是股票分割（面額變更）。

    分割後當天還會再漲跌最多 10%，所以只要「價格 × k」落在參考價 ±10.5% 內就算一拆 k
    （國巨 2025-08-25 一拆四當天又漲 4.8%）；反分割同理。回傳股數倍數（一拆四 = 4、四合一 = 0.25），不是分割回 None。
    """
    if not prev_ref or not open_ or not close:
        return None
    def pick(ratios):
        best = None
        for ratio in ratios:
            ok = all(abs(px * ratio / prev_ref - 1) <= limit for px in (open_, close))
            # 用開盤價挑倍數（收盤可能已經漲停或跌停）
            err = abs(open_ * ratio / prev_ref - 1)
            if ok and (best is None or err < best[1]):
                best = (ratio, err)
        return best[0] if best else None

    # 台股面額變更幾乎都是 10→1、10→2.5、10→5（股數 ×10、×4、×2），ETF 分割也是這幾種：先只看常見比例。
    # 分割首日開盤就漲停時（例如 8070 2020-08-17 一拆十、開盤 +10%），1 拆 9 也落在範圍內，要靠這個優先順序分開
    common = [10.0, 5.0, 4.0, 2.0, 1 / 2, 1 / 4, 1 / 5, 1 / 10]
    return pick(common) or pick([r for k in range(2, 11) for r in (float(k), 1.0 / k) if r not in common])


def finmind_price_factors(symbol: str, start: str, end: str | None = None) -> pd.DataFrame:
    """回測用：除權息結果的「除權息前收盤 → 參考價」，換成等效事件（只影響價格還原，不分現金或股數）。"""
    rows = {}
    for r in _finmind("TaiwanStockDividendResult", symbol, start, end):
        before, after = float(r.get("before_price") or 0), float(r.get("after_price") or 0)
        if before > 0 and after > 0:
            rows[r["date"]] = {"date": r["date"], "cash": 0.0, "stock_ratio": before / after, "split_ratio": 1.0}
    for d, ratio in finmind_splits(symbol, start).items():
        if not end or d <= end:
            rows.setdefault(d, {"date": d, "cash": 0.0, "stock_ratio": 1.0, "split_ratio": 1.0})["split_ratio"] = ratio
    return pd.DataFrame(sorted(rows.values(), key=lambda e: e["date"]), columns=EVENT_COLUMNS)


def align_events(dates: pd.Series, events: pd.DataFrame) -> pd.DataFrame:
    """事件日當天那檔沒有 K 棒（除權息日剛好颱風休市順延、或那天暫停交易）時，移到下一根 K 棒。

    還沒有下一根 K 棒的事件（未來的除權息）原樣保留，等 K 棒出現再生效。
    """
    if events.empty:
        return events
    have = sorted(set(dates))
    merged: dict[str, dict] = {}
    for e in events.to_dict("records"):
        d = e["date"]
        if d not in set(have):
            later = [x for x in have if x > d]
            if later:
                d = later[0]
        m = merged.setdefault(d, {"date": d, "cash": 0.0, "stock_ratio": 1.0, "split_ratio": 1.0})
        m["cash"] += float(e["cash"])
        m["stock_ratio"] *= float(e["stock_ratio"])
        m["split_ratio"] *= float(e["split_ratio"])
    return pd.DataFrame(sorted(merged.values(), key=lambda e: e["date"]), columns=EVENT_COLUMNS)


def adjust(bars: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """回傳還原權息後的日 K（同欄位）。

    除權息日 E 的調整係數 = 參考價 / 前一日收盤 = (前收 - 現金) / (配股倍數 × 分割倍數) / 前收；
    第 d 天的價格乘上所有 E > d 的係數。只用原始價格和事件計算，所以不管查哪段範圍結果都一樣。
    """
    out = bars.copy().reset_index(drop=True)
    if out.empty:
        return out
    factor = pd.Series(1.0, index=out.index)
    share_factor = pd.Series(1.0, index=out.index)
    ev = events.set_index("date") if not events.empty else pd.DataFrame()
    prev_close = out["close"].shift(1)
    for i, d in enumerate(out["date"]):
        if i == 0 or d not in ev.index:
            continue
        e = ev.loc[d]
        pc = prev_close.iloc[i]
        ratio = float(e["stock_ratio"]) * float(e["split_ratio"])
        factor.iloc[i] = (pc - float(e["cash"])) / ratio / pc
        share_factor.iloc[i] = ratio
    k = factor[::-1].cumprod()[::-1].shift(-1, fill_value=1.0)
    for c in ("open", "high", "low", "close"):
        out[c] = out[c] * k
    # 成交量也要換成「現在的股數」，不然分割那天量會突然暴增好幾倍，量價策略會誤判
    out["volume"] = out["volume"] * share_factor[::-1].cumprod()[::-1].shift(-1, fill_value=1.0)
    return out


def fetch_tw_adjusted(symbol: str, start: str, end: str) -> pd.DataFrame:
    """回測用的還原權息日 K（df.attrs["source"] = "finmind"）。抓不到回空表，呼叫端再退到 Yahoo。"""
    try:
        bars = finmind_prices(symbol, start, end)
        if bars.empty:
            return pd.DataFrame(columns=BAR_COLUMNS)
        events = align_events(bars["date"], finmind_price_factors(symbol, start, end))
        df = adjust(bars, events)[BAR_COLUMNS]
        df.attrs["source"] = "finmind"
        return df
    except SourceError as e:
        print(f"  {symbol}: FinMind 抓不到（{e}），改用 Yahoo")
        return pd.DataFrame(columns=BAR_COLUMNS)
