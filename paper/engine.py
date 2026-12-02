"""模擬盤（paper trading）核心：純計算，不碰網路和檔案，方便測試。

流程（每個新的交易日 d 依序處理，漏跑幾天也會一天一天補）：
  1. 前一天收盤時持有的股票，若 d 是除息日，配息加進現金；若 d 是除權日（配股），股數乘上配股比例
  2. 前一天收盤產生的待成交單，用 d 的「原始開盤價」成交（含滑價、手續費、證交稅）
  3. 用 d 收盤後的資料算訊號，產生新的待成交單（下一個交易日開盤成交）
  4. 用 d 的原始收盤價計算每個帳戶的資產

訊號用「還原權息」價格算（除息不會被誤判成下跌），成交和市值用「原始」價格，配息配股另外入帳。

state.json 格式（version 1）：
  start_date      建立帳戶那天（只產生訊號，不成交）
  live_from       從哪天開始是「每天即時跑」的真正模擬；用 --as-of 回補建立的測試帳本是 null
  last_processed  已經處理到哪個交易日
  accounts[name]  type: strategy | benchmark
    slots[symbol] cash, shares, pending(buy|sell|null), entry_cost（含手續費的買進成本）,
                  entry_date, last_close（最近一次原始收盤價）
    trades        {date, symbol, side, shares, price, fee, tax, cost(買) | net(賣), pnl(賣), entry_date(賣)}
    dividends     {date, symbol, shares, per_share, amount}
    splits        {date, symbol, ratio, shares_before, shares_after}
    equity        [[date, 收盤市值], ...]
"""
from __future__ import annotations

from engine.simulator import buy_fill, sell_fill

STATE_VERSION = 1


def _r(x: float) -> float:
    return round(float(x), 2)


def new_state(config: dict, start_date: str, strategies: list[str],
              start_bars: dict[str, dict], start_signals: dict[str, dict[str, int]],
              live: bool = True) -> dict:
    """建立初始狀態。start_date 當天只產生訊號（隔天開盤才成交），不做任何成交。"""
    symbols = config["symbols"]
    capital = float(config["capital_per_account"])
    accounts = {}
    for name in strategies:
        per_slot = capital / len(symbols)
        slots = {}
        for sym in symbols:
            sig = start_signals.get(name, {}).get(sym)
            slots[sym] = {"cash": per_slot, "shares": 0, "pending": "buy" if sig == 1 else None,
                          "entry_cost": 0.0, "entry_date": None,
                          "last_close": start_bars.get(sym, {}).get("close_raw")}
        accounts[name] = {"type": "strategy", "slots": slots, "trades": [], "dividends": [], "splits": [],
                          "equity": [[start_date, _r(capital)]]}
    bench = config["benchmark"]
    accounts[f"BuyHold_{bench}"] = {
        "type": "benchmark",
        "slots": {bench: {"cash": capital, "shares": 0, "pending": "buy", "entry_cost": 0.0,
                          "entry_date": None, "last_close": start_bars.get(bench, {}).get("close_raw")}},
        "trades": [], "dividends": [], "splits": [], "equity": [[start_date, _r(capital)]],
    }
    return {"version": STATE_VERSION, "start_date": start_date, "live_from": start_date if live else None,
            "last_processed": start_date,
            "config": config, "accounts": accounts}


def process_day(state: dict, date: str, bars: dict[str, dict], signals: dict[str, dict[str, int]]) -> None:
    """處理一個交易日。bars[symbol] = {open_raw, close_raw, dividend, split}；沒有這天 K 棒的股票整天不動。

    open_raw / close_raw 必須是當天真正的成交價（沒有被之後的配股往回調整過），
    split 是配股比例（例如配 0.25 元股票股利 = 1.025），沒有就是 0。

    signals[strategy][symbol] = 這天收盤後的訊號（1 買、-1 賣、0 不動）。
    """
    market = state["config"].get("market", "TW")
    slippage = float(state["config"].get("slippage", 0.0))
    for name, acc in state["accounts"].items():
        for sym, slot in acc["slots"].items():
            bar = bars.get(sym)
            if bar is None:
                continue
            # 1. 配息：除息日前一天收盤持有的股數才領得到，所以要在今天成交之前算
            div = float(bar.get("dividend") or 0.0)
            if div > 0 and slot["shares"] > 0:
                amount = slot["shares"] * div
                slot["cash"] += amount
                acc["dividends"].append({"date": date, "symbol": sym, "shares": slot["shares"],
                                         "per_share": div, "amount": _r(amount)})
            # 配股：一樣是前一天收盤持有的才有；零股部分實際上會折現，金額很小先忽略
            ratio = float(bar.get("split") or 0.0)
            if ratio > 0 and ratio != 1 and slot["shares"] > 0:
                before = slot["shares"]
                slot["shares"] = int(before * ratio)
                acc["splits"].append({"date": date, "symbol": sym, "ratio": ratio,
                                      "shares_before": before, "shares_after": slot["shares"]})
            # 2. 昨天的待成交單，用今天原始開盤價成交
            price = float(bar["open_raw"])
            if slot["pending"] == "buy" and slot["shares"] == 0:
                fill = buy_fill(slot["cash"], price, market, slippage)
                if fill:
                    slot["cash"] -= fill["cost"]
                    slot["shares"] = fill["shares"]
                    slot["entry_cost"] = fill["cost"]
                    slot["entry_date"] = date
                    acc["trades"].append({"date": date, "symbol": sym, "side": "buy", "shares": fill["shares"],
                                          "price": _r(fill["price"]), "fee": _r(fill["fee"]), "tax": 0.0,
                                          "cost": _r(fill["cost"])})
            elif slot["pending"] == "sell" and slot["shares"] > 0:
                fill = sell_fill(slot["shares"], price, market, slippage)
                slot["cash"] += fill["net"]
                acc["trades"].append({"date": date, "symbol": sym, "side": "sell", "shares": slot["shares"],
                                      "price": _r(fill["price"]), "fee": _r(fill["fee"]), "tax": _r(fill["tax"]),
                                      "net": _r(fill["net"]), "pnl": _r(fill["net"] - slot["entry_cost"]), "entry_date": slot["entry_date"]})
                slot["shares"] = 0
                slot["entry_cost"] = 0.0
                slot["entry_date"] = None
            slot["pending"] = None
            slot["last_close"] = float(bar["close_raw"])
            # 3. 今天收盤後的訊號 → 明天開盤的單（基準帳戶買了就一直抱著）
            if acc["type"] == "strategy":
                sig = signals.get(name, {}).get(sym)
                if sig == 1 and slot["shares"] == 0:
                    slot["pending"] = "buy"
                elif sig == -1 and slot["shares"] > 0:
                    slot["pending"] = "sell"
        # 4. 收盤市值
        equity = sum(s["cash"] + s["shares"] * (s["last_close"] or 0.0) for s in acc["slots"].values())
        acc["equity"].append([date, _r(equity)])
    state["last_processed"] = date


def summarize(state: dict) -> list[dict]:
    bench_name = next((n for n, a in state["accounts"].items() if a["type"] == "benchmark"), None)
    capital = float(state["config"]["capital_per_account"])
    bench_ret = state["accounts"][bench_name]["equity"][-1][1] / capital - 1 if bench_name else 0.0
    rows = []
    for name, acc in state["accounts"].items():
        eq = acc["equity"][-1][1]
        peak, mdd = 0.0, 0.0
        for _, v in acc["equity"]:
            peak = max(peak, v)
            mdd = min(mdd, v / peak - 1)
        rows.append({
            "name": name, "type": acc["type"], "equity": eq, "return": eq / capital - 1,
            "vs_benchmark": eq / capital - 1 - bench_ret, "max_drawdown": mdd,
            "holdings": sum(1 for s in acc["slots"].values() if s["shares"] > 0),
            "trades": len(acc["trades"]),
            "dividends": _r(sum(d["amount"] for d in acc["dividends"])),
        })
    rows.sort(key=lambda r: r["return"], reverse=True)
    return rows
