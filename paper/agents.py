"""AI 親手操盤帳戶（Grok、Claude、GPT）：從 agents/<名字>.json 讀下單，交給一般帳本和排名選股帳本照原本的規則成交。

下單檔格式（agents/Grok.json、agents/Claude.json、agents/GPT.json，日期是「看完這天收盤後下的單」）：
  {
    "daily": {"2026-12-21": {"2330": "buy", "2317": "sell"}},
    "rank":  {"2026-12-21": {"2330": 0.3, "2454": 0.2}},
    "note":  {"2026-12-21": "一句話說為什麼"}
  }
daily：一般帳本那 15 檔，每檔一格（本金 1/15），buy＝空手就整格買進，sell＝有持股就全賣；隔天開盤價成交。
rank ：排名選股帳本，任意上市櫃股票的目標權重（合計不超過 1，剩下留現金；{} 代表全部賣掉），
       隔天開盤照排名選股的規則調整（小於 3000 元的加減碼不做）。沒寫的日子就不動。

防偷看：d 這天的單，只在「d 之後第一個平日 08:30（台北）」以前讀到才算數。
帳本每天收盤後跑一次（約 18:00），所以單要在那之前寫好；漏跑隔天早上補跑也還來得及。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta

AGENTS = ("Grok", "Claude", "GPT")
_SYM = re.compile(r"^[0-9]{4,6}[A-Z]?$")


def load_orders(root: str, name: str, log=print) -> dict:
    path = os.path.join(root, "agents", f"{name}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        log(f"{name} 的下單檔讀不懂，這次當作沒下單：{e}")
        return {}


def deadline(date: str) -> datetime:
    """d 這天的單最晚什麼時候要被讀到：d 之後第一個平日 08:30（台北時間；遇到國定假日只會更嚴）。"""
    d = datetime.strptime(date, "%Y-%m-%d") + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.replace(hour=8, minute=30)


def in_time(date: str, now_taipei: datetime) -> bool:
    return now_taipei < deadline(date)


def daily_signals(orders: dict, date: str, symbols: list[str], now_taipei: datetime, name: str, log=print) -> dict[str, int]:
    day = (orders.get("daily") or {}).get(date)
    if not day:
        return {}
    if not in_time(date, now_taipei):
        log(f"{name} {date} 的一般帳本單太晚讀到（超過隔天開盤前），不算")
        return {}
    out = {}
    for sym, side in day.items() if isinstance(day, dict) else ():
        side = str(side).lower()
        if sym not in symbols or side not in ("buy", "sell"):
            log(f"{name} {date}：{sym} {side} 不是這本帳能下的單，略過")
            continue
        out[sym] = 1 if side == "buy" else -1
    return out


def rank_weights(orders: dict, date: str, now_taipei: datetime, name: str, log=print) -> dict[str, float] | None:
    """回傳隔天開盤要調整成的權重（含 CASH 以外的部分）；None 代表這天沒下單、持股不動。"""
    day = (orders.get("rank") or {}).get(date)
    if day is None:
        return None
    if not in_time(date, now_taipei):
        log(f"{name} {date} 的排名選股單太晚讀到（超過隔天開盤前），不算")
        return None
    if not isinstance(day, dict):
        log(f"{name} {date} 的排名選股單格式不對，略過"); return None
    w = {}
    for sym, x in day.items():
        try:
            x = float(x)
        except (TypeError, ValueError):
            x = -1
        if not _SYM.match(str(sym)) or not 0 < x <= 1:
            log(f"{name} {date}：{sym} 權重 {day[sym]} 不合格，略過")
            continue
        w[str(sym)] = x
    if len(w) > 40:
        log(f"{name} {date}：超過 40 檔，只取權重最大的 40 檔")
        w = dict(sorted(w.items(), key=lambda kv: -kv[1])[:40])
    total = sum(w.values())
    if total > 1:
        w = {s: x / total for s, x in w.items()}
        total = 1.0
    return w, max(0.0, 1.0 - total)


def new_daily_account(state: dict, since: str) -> dict:
    symbols = state["config"]["symbols"]
    capital = float(state["config"]["capital_per_account"])
    closes = {}
    for acc in state["accounts"].values():
        for sym, slot in acc["slots"].items():
            if slot.get("last_close") is not None:
                closes[sym] = slot["last_close"]
    slots = {sym: {"cash": capital / len(symbols), "shares": 0, "pending": None, "entry_cost": 0.0,
                   "entry_date": None, "last_close": closes.get(sym)} for sym in symbols}
    return {"type": "strategy", "agent": True, "since": since, "slots": slots,
            "trades": [], "dividends": [], "splits": [], "equity": [[since, round(capital, 2)]]}


def new_rank_account(state: dict, since: str) -> dict:
    capital = float(state["config"]["capital"])
    return {"agent": True, "since": since, "cash": capital, "holdings": {}, "cost_basis": {}, "last_close": {},
            "last_seen": {}, "trades": [], "dividends": [], "splits": [], "rebalances": [],
            "equity": [[since, round(capital, 2)]]}


def apply_daily_late(state: dict, root: str, now_taipei: datetime, log=print) -> bool:
    """帳本已經處理到最新、單才寫好（例如備用排程先跑過了）：直接把最後處理日的單掛成明天開盤的待成交單。"""
    d = state["last_processed"]
    changed = False
    for name in AGENTS:
        acc = state["accounts"].get(name)
        if not acc:
            continue
        sig = daily_signals(load_orders(root, name, log=log), d, list(acc["slots"]), now_taipei, name, log=log)
        for sym, x in sig.items():
            slot = acc["slots"][sym]
            want = "buy" if x == 1 and slot["shares"] == 0 else "sell" if x == -1 and slot["shares"] > 0 else None
            if want and slot["pending"] != want:
                slot["pending"] = want
                changed = True
        if sig:
            log(f"{name} {d} 的單補收到了，下個交易日開盤成交")
    return changed
