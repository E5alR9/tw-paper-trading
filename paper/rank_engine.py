"""排名選股模擬盤的帳本邏輯：純計算，不碰網路和檔案。

每個帳戶持有一籃股票（整數股，可以是零股）。每月第一個交易日開盤換股：
先賣掉不在名單裡的，再把名單裡每檔調整到「總資產 ÷ 檔數」。其他日子只處理配息配股和收盤市值。

rank_state.json 格式（version 1）：
  start_date, live_from, last_processed, config（top、slippage、capital、accounts）
  accounts[name]  cash, holdings {symbol: shares}, cost_basis {symbol: 含手續費成本},
                  last_close {symbol: 原始收盤}, last_seen {symbol: 最後有成交的日期},
                  trades[] {date, symbol, side, shares, price, fee, tax, cost|net},
                  dividends[] {date, symbol, shares, per_share, amount}, splits[] {date, symbol, ratio, ...},
                  rebalances[] {date, signal_date, targets}, equity [[date, 收盤市值]]
"""
from __future__ import annotations

from engine.simulator import buy_fill, sell_fill

STATE_VERSION = 1
DELIST_DAYS = 60  # 連續這麼多個交易日沒成交（多半是下市），用最後收盤價強制結算
CASH = "_cash"    # 換股權重裡的這個鍵代表「這部分留現金」（新聞版避開的股票權重不分給別檔）
# 加減碼金額低於這個就不做：手續費最低 20 元，幾千元的小額調整光手續費就吃掉 1% 以上
# （指數增強持有一百多檔，不擋的話每月會有很多這種小單）。整檔出場不受限制
MIN_TRADE = 3000


def _r(x: float) -> float:
    return round(float(x), 2)


def new_rank_state(config: dict, start_date: str, live: bool = True) -> dict:
    accounts = {}
    for name in config["accounts"]:
        accounts[name] = {"cash": float(config["capital"]), "holdings": {}, "cost_basis": {}, "last_close": {},
                          "last_seen": {}, "trades": [], "dividends": [], "splits": [], "rebalances": [],
                          "equity": [[start_date, _r(config["capital"])]]}
    return {"version": STATE_VERSION, "start_date": start_date, "live_from": start_date if live else None,
            "last_processed": start_date, "config": config, "accounts": accounts}


def _sell(acc: dict, date: str, sym: str, shares: int, price: float, slippage: float) -> None:
    fill = sell_fill(shares, price, "TW", slippage)
    held = acc["holdings"][sym]
    basis = acc["cost_basis"].get(sym, 0.0) * shares / held
    acc["cash"] += fill["net"]
    acc["trades"].append({"date": date, "symbol": sym, "side": "sell", "shares": shares, "price": _r(fill["price"]),
                          "fee": _r(fill["fee"]), "tax": _r(fill["tax"]), "net": _r(fill["net"]),
                          "pnl": _r(fill["net"] - basis)})
    acc["cost_basis"][sym] = acc["cost_basis"].get(sym, 0.0) - basis
    acc["holdings"][sym] = held - shares
    if acc["holdings"][sym] == 0:
        for k in ("holdings", "cost_basis"):
            acc[k].pop(sym, None)


def _buy(acc: dict, date: str, sym: str, budget: float, price: float, slippage: float) -> None:
    fill = buy_fill(min(budget, acc["cash"]), price, "TW", slippage)
    if not fill:
        return
    acc["cash"] -= fill["cost"]
    acc["holdings"][sym] = acc["holdings"].get(sym, 0) + fill["shares"]
    acc["cost_basis"][sym] = acc["cost_basis"].get(sym, 0.0) + fill["cost"]
    acc["trades"].append({"date": date, "symbol": sym, "side": "buy", "shares": fill["shares"],
                          "price": _r(fill["price"]), "fee": _r(fill["fee"]), "tax": 0.0, "cost": _r(fill["cost"])})


def process_rank_day(state: dict, date: str, bars: dict[str, dict], events: dict[str, dict],
                     targets: dict[str, list[str]] | None, signal_date: str | None, log=print,
                     exits: dict[str, set[str]] | None = None, frozen: dict[str, set[str]] | None = None) -> None:
    """處理一個交易日。

    bars[symbol] = {open, close}（原始價）；沒有這天 K 棒的股票不能交易、市值沿用前一個收盤。
    events[symbol] = {cash, ratio}：這天的除息（每股現金）和配股／分割／減資的股數倍數。
    targets[account] = 這天開盤要持有的名單（換股日才有，其他日子 None）；權重裡的 CASH 留現金。
    exits[account] = 這天開盤要整檔賣掉的股票（新聞版帳本用：判成利空的持股），賣得的錢留現金到下次換股。
    frozen[account] = 這個帳戶今天不能買賣的股票（新聞版：跌停開盤賣不掉），換股時當成停牌。
    """
    slippage = float(state["config"].get("slippage", 0.0))
    idx_today = len(state["accounts"][next(iter(state["accounts"]))]["equity"])
    # 事件日那檔沒有 K 棒（停牌）：先記著，等它恢復交易那天再套用（股利還是屬於原本的持有人）
    pending = state.setdefault("pending_events", {})
    events = dict(events)
    for sym, e in list(events.items()):
        if sym not in bars:
            p = pending.setdefault(sym, {"cash": 0.0, "ratio": 1.0})
            p["cash"] += e.get("cash") or 0.0
            p["ratio"] *= e.get("ratio") or 1.0
            del events[sym]
    for sym in [s for s in pending if s in bars]:
        p = pending.pop(sym)
        e = events.setdefault(sym, {"cash": 0.0, "ratio": 1.0})
        e["cash"] = (e.get("cash") or 0.0) + p["cash"]
        e["ratio"] = (e.get("ratio") or 1.0) * p["ratio"]
    for name, acc in state["accounts"].items():
        # 1. 除權息：前一天收盤持有的才有
        for sym, shares in list(acc["holdings"].items()):
            e = events.get(sym)
            if not e or sym not in bars:
                continue
            if e.get("cash"):
                amount = shares * e["cash"]
                acc["cash"] += amount
                acc["dividends"].append({"date": date, "symbol": sym, "shares": shares, "per_share": e["cash"],
                                         "amount": _r(amount)})
            if e.get("ratio") and e["ratio"] != 1:
                after = int(shares * e["ratio"])
                acc["holdings"][sym] = after
                acc["splits"].append({"date": date, "symbol": sym, "ratio": e["ratio"],
                                      "shares_before": shares, "shares_after": after})
                if after == 0:
                    acc["holdings"].pop(sym)
                    acc["cost_basis"].pop(sym, None)
        # 2. 開盤：先處理指定出場，再換股
        for sym in sorted((exits or {}).get(name, ())):
            if sym in acc["holdings"] and sym in bars:
                _sell(acc, date, sym, acc["holdings"][sym], bars[sym]["open"], slippage)
        want = targets.get(name) if targets else None
        if want is not None:
            stuck = (frozen or {}).get(name, set())
            tradable = {s: b for s, b in bars.items() if s not in stuck}
            for sym in list(acc["holdings"]):
                if sym not in want and sym in tradable:
                    _sell(acc, date, sym, acc["holdings"][sym], bars[sym]["open"], slippage)
            value_at_open = acc["cash"] + sum(sh * (bars[s]["open"] if s in bars else acc["last_close"].get(s, 0.0))
                                              for s, sh in acc["holdings"].items())
            # list = 等權重；dict = {股票: 權重}（指數增強用市值權重加減碼）
            weights = want if isinstance(want, dict) else {s: 1.0 for s in want}
            # 目標金額不到 MIN_TRADE 的新部位乾脆不持有，權重分給其他股票（不然那筆錢會變成閒置現金）
            while True:
                wsum = sum(weights.values()) or 1.0
                tiny = [s for s, w in weights.items()
                        if value_at_open * w / wsum < MIN_TRADE and s not in acc["holdings"]]
                if not tiny or len(tiny) == len(weights):
                    break
                for s in tiny:
                    del weights[s]
            goals = {s: value_at_open * w / wsum for s, w in weights.items()}
            # 先把超過目標的賣到目標，再用現金補不足的（停牌的股票買不進也賣不掉）；權重大的先買
            for sym, goal in goals.items():
                if sym in acc["holdings"] and sym in tradable:
                    extra = int((acc["holdings"][sym] * bars[sym]["open"] - goal) / bars[sym]["open"])
                    if extra > 0 and extra * bars[sym]["open"] >= MIN_TRADE:
                        _sell(acc, date, sym, extra, bars[sym]["open"], slippage)
            for sym, goal in sorted(goals.items(), key=lambda kv: -kv[1]):
                if sym in tradable:  # CASH 不在 bars 裡，那部分自然留現金
                    have = acc["holdings"].get(sym, 0) * bars[sym]["open"]
                    if goal - have > max(bars[sym]["open"], MIN_TRADE):
                        _buy(acc, date, sym, goal - have, bars[sym]["open"], slippage)
            acc["rebalances"].append({"date": date, "signal_date": signal_date,
                                      "targets": {s: round(w / wsum, 4) for s, w in weights.items()}})
        # 3. 收盤市值；太久沒成交的強制結算
        for sym in list(acc["holdings"]):
            if sym in bars:
                acc["last_close"][sym] = bars[sym]["close"]
                acc["last_seen"][sym] = idx_today
            elif idx_today - acc["last_seen"].get(sym, idx_today) > DELIST_DAYS:
                shares = acc["holdings"][sym]
                log(f"{name}：{sym} 超過 {DELIST_DAYS} 個交易日沒成交，用最後收盤 {acc['last_close'].get(sym)} 結算")
                _sell(acc, date, sym, shares, acc["last_close"].get(sym, 0.0), slippage)
        equity = acc["cash"] + sum(sh * acc["last_close"].get(s, 0.0) for s, sh in acc["holdings"].items())
        acc["equity"].append([date, _r(equity)])
    state["last_processed"] = date


def summarize_rank(state: dict) -> list[dict]:
    capital = float(state["config"]["capital"])
    bench = next((n for n in state["accounts"] if n.startswith("BuyHold_")), None)
    bench_ret = state["accounts"][bench]["equity"][-1][1] / capital - 1 if bench else 0.0
    rows = []
    for name, acc in state["accounts"].items():
        eq = acc["equity"][-1][1]
        peak, mdd = 0.0, 0.0
        for _, v in acc["equity"]:
            peak = max(peak, v)
            mdd = min(mdd, v / peak - 1)
        rows.append({"name": name, "equity": eq, "return": eq / capital - 1, "vs_benchmark": eq / capital - 1 - bench_ret,
                     "max_drawdown": mdd, "holdings": len(acc["holdings"]), "trades": len(acc["trades"]),
                     "dividends": _r(sum(d["amount"] for d in acc["dividends"]))})
    rows.sort(key=lambda r: r["return"], reverse=True)
    return rows
