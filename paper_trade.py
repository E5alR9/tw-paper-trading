#!/usr/bin/env python3
"""模擬盤：假裝投錢，每天收盤後自動記帳，不碰真錢。

    python paper_trade.py init      # 建立模擬帳戶（每個策略 100 萬 + 0050 買進持有當基準）
    python paper_trade.py run       # 補跑到最新交易日（每天排程跑這個；漏跑幾天也會補）
    python paper_trade.py status    # 看目前成績

資料來源：
  - 建立帳戶那天以前的歷史（算指標用）：FinMind
  - 建立帳戶那天起的每一天：證交所＋櫃買中心官方「全市場當日行情」，抓過就存在帳本旁邊的 official/，不會再變
  - 除權息、分割：FinMind（公告的精確金額）

測試用：--as-of YYYY-MM-DD 假裝今天是那天；--state 指定別的狀態檔，不會動到正式帳戶。
"""
import argparse
import json
import os
import sys
import time
import traceback
import warnings
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
DATA_DIR = os.path.join(ROOT, "paper", "data")
DEFAULT_STATE = os.path.join(DATA_DIR, "state.json")
CONFIG_PATH = os.path.join(ROOT, "paper", "config.json")
# 紀錄檔和鎖放在帳本同一個資料夾：測試帳本（--state 指到別處）不會卡住或弄髒正式帳本的
LOG_PATH = os.path.join(DATA_DIR, "paper.log")
LOCK_PATH = os.path.join(DATA_DIR, "run.lock")
WARMUP_DAYS = 400  # 往前抓的日曆天數，讓 60 日均線、50 日帶寬平均等指標有足夠歷史
PRICE_LIMIT = 0.105  # 台股漲跌幅 10%；超過代表有沒抓到的除權息、減資或資料錯誤

os.makedirs(DATA_DIR, exist_ok=True)
# 排程用 pythonw 跑時沒有主控台，stdout/stderr 是 None，導到紀錄檔（逐行寫入，被中斷也不會掉尾巴）
HEADLESS = sys.stdout is None or sys.stderr is None
if HEADLESS:
    _log_file = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log_file
    sys.stderr = sys.stderr or _log_file
warnings.filterwarnings("ignore")

import pandas as pd

from data import warehouse as wh
from data.tw_sources import (EVENT_COLUMNS, SourceError, adjust, align_events, finmind_dividend_amounts,
                             finmind_splits, infer_split_ratio)
from paper import agents
from paper.engine import STATE_VERSION, new_state, process_day, summarize
from paper.rank_engine import CASH, STATE_VERSION as RANK_STATE_VERSION, new_rank_state, process_rank_day, summarize_rank
from strategies.decision.jev_model import JEVDecisionModel
from strategies.decision.state_builder import build_state_document
from strategies.fixed import FIXED_STRATEGIES, run_strategy

warnings.simplefilter("ignore")


class DataNotReady(Exception):
    """資料還沒到齊或看起來有問題。這次不處理，下次排程會再試。"""


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    if HEADLESS:
        print(line)  # stdout 已經是紀錄檔，只寫一次
        return
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode())
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


LAST_STATUS = {"ok": True, "message": ""}


def note(ok: bool, message: str) -> None:
    """記下這一本帳本這次的結果（run_both 最後合併寫進 status.json）。"""
    LAST_STATUS.update(ok=ok, message=message)


def write_status(state_path: str, ok: bool, message: str) -> None:
    """每次執行都在帳本旁邊留一筆結果（status.json），網頁看得到「上次有沒有成功」。"""
    note(ok, message)
    status = {"last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": ok, "message": message}
    from paper.storage import atomic_write_json
    atomic_write_json(os.path.join(os.path.dirname(os.path.abspath(state_path)), "status.json"), status)


def taipei_now() -> datetime:
    return datetime.utcnow() + timedelta(hours=8)  # 台灣沒有夏令時間


def cutoff_date(as_of: str | None) -> str:
    """最新可以處理到哪一天。台灣 13:30 收盤，14:30 前官方當日行情可能還沒公布，不算今天。"""
    if as_of:
        return as_of
    now = taipei_now()
    day = now if now.hour * 60 + now.minute >= 14 * 60 + 30 else now - timedelta(days=1)
    return day.strftime("%Y-%m-%d")


def shift_days(date: str, days: int) -> str:
    return (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def all_symbols(cfg: dict) -> list[str]:
    return list(dict.fromkeys(cfg["symbols"] + [cfg["benchmark"]]))


# ---------------------------------------------------------------- 資料（本機資料庫 data/warehouse.py）

def _write_json(path: str, obj) -> None:
    from paper.storage import atomic_write_json
    atomic_write_json(path, obj)


def _read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _read_ledger(path: str):
    """讀帳本：斷電弄壞的話改用最近一份好的備份（paper/storage.py），沒有備份就停下來、不會開新帳本。"""
    from paper.storage import load_with_fallback
    return load_with_fallback(path, log)


SKIP_SYNC = False  # 測試用（--no-sync）：只讀本機資料庫，不去抓證交所


def sync_warehouse(anchor: str, cutoff: str, parts=("exrights", "capred")) -> None:
    """把本機資料庫補到 cutoff：每天只多 2 次證交所請求；第一次會從 anchor 補起（要一段時間）。

    一般帳本只需要除權息和減資；排名選股另外要估值和月營收（parts 傳 wh.MONTHLY_PARTS）。
    """
    if SKIP_SYNC:
        return
    con = wh.connect()
    try:
        wh.sync_days(con, anchor, cutoff, log=lambda m: None)
        wh.sync_monthly(con, anchor, cutoff, log=lambda m: None, parts=parts)
    except wh.FetchError as e:
        raise DataNotReady(f"證交所資料抓不到：{e}")
    finally:
        con.close()


def trading_days(start: str, end: str) -> list[str]:
    con = wh.connect()
    try:
        return [d for (d,) in con.execute(
            "SELECT date FROM days WHERE status='trading' AND date BETWEEN ? AND ? ORDER BY date", (start, end))]
    finally:
        con.close()


def cached_finmind(kind: str, symbol: str, anchor: str, base: str, refresh: bool = False):
    """FinMind 的股利金額（amounts）或分割（splits），只在少數情況用得到，存檔；refresh 時一天最多重抓一次。"""
    today = taipei_now().strftime("%Y-%m-%d")
    path = os.path.join(base, "finmind", f"{kind}_{symbol}_{anchor}.json")
    saved = _read_json(path) if os.path.exists(path) else None
    if saved is None or (refresh and saved["fetched_on"] != today):
        data = finmind_dividend_amounts(symbol, anchor) if kind == "amounts" else finmind_splits(symbol, anchor)
        saved = {"fetched_on": today, "data": data}
        _write_json(path, saved)
    return saved["data"]


def build_events(con, symbol: str, anchor: str, cutoff: str, base: str, bar_dates: pd.Series,
                 with_splits: bool = False) -> pd.DataFrame:
    """某檔的除權息、減資、分割事件（date, cash, stock_ratio, split_ratio），日期已對齊到有 K 棒的日子。

    - 除權息：證交所除權除息計算結果表。只除息 → 現金 = 息值；只除權 → 配股倍數 = 前收 ÷ 參考價；
      同一天又除權又除息才需要 FinMind 公告的金額把現金和股數拆開
    - 減資：證交所減資恢復買賣表，用 前收 ÷ 參考價 當成股數倍數（市值不變的近似，退還的現金沒有另外入帳）
    - 分割：平常不查；漲跌停檢查發現對不起來時才去 FinMind 查（with_splits）
    """
    events = []
    for d, before, ref, value, kind in con.execute(
            "SELECT date, before, reference, value, kind FROM exrights WHERE symbol=? AND date BETWEEN ? AND ?",
            (symbol, anchor, cutoff)):
        if not before or not ref:
            continue
        if kind == "息":
            events.append({"date": d, "cash": float(value or before - ref), "stock_ratio": 1.0, "split_ratio": 1.0})
        elif kind == "權":
            events.append({"date": d, "cash": 0.0, "stock_ratio": before / ref, "split_ratio": 1.0})
        else:
            a = cached_finmind("amounts", symbol, anchor, base).get(d)
            if a is None or abs((before - a["cash"]) / a["stock_ratio"] / ref - 1) > 0.01:
                a = cached_finmind("amounts", symbol, anchor, base, refresh=True).get(d)
            if a is None or abs((before - a["cash"]) / a["stock_ratio"] / ref - 1) > 0.01:
                raise DataNotReady(f"{symbol} {d} 同時除權又除息，FinMind 沒有對得上的配息配股金額，"
                                   f"沒辦法拆成現金和股數")
            events.append({"date": d, "cash": float(a["cash"]), "stock_ratio": float(a["stock_ratio"]),
                           "split_ratio": 1.0})
    for d, before, ref, reason in con.execute(
            "SELECT date, before, reference, reason FROM capred WHERE symbol=? AND date BETWEEN ? AND ?",
            (symbol, anchor, cutoff)):
        if before and ref:
            log(f"注意：{symbol} {d} 減資（{reason}），用市值不變近似處理")
            events.append({"date": d, "cash": 0.0, "stock_ratio": 1.0, "split_ratio": before / ref})
    if with_splits:
        for d, ratio in cached_finmind("splits", symbol, anchor, base, refresh=True).items():
            if anchor <= d <= cutoff:
                events.append({"date": d, "cash": 0.0, "stock_ratio": 1.0, "split_ratio": ratio})
    df = pd.DataFrame(events, columns=EVENT_COLUMNS)
    return align_events(bar_dates, df) if not df.empty else df


def load_market(cfg: dict, anchor: str, cutoff: str, base: str, check_since: str, accepted: list[str]):
    """每檔股票的原始日 K 和事件 data[symbol] = {"raw": ..., "events": ...}（都來自本機資料庫的官方資料）。

    check_since 之後（還沒處理過）的日子要通過漲跌停檢查；accepted 是使用者確認過可以放行的「代號@日期」。
    """
    con = wh.connect()
    data = {}
    try:
        for s in all_symbols(cfg):
            raw = pd.read_sql_query(
                "SELECT date, open, high, low, close, volume FROM prices WHERE symbol=? AND date BETWEEN ? AND ? "
                "ORDER BY date", con, params=(s, anchor, cutoff))
            if raw.empty:
                raise DataNotReady(f"資料庫裡沒有 {s}（目前只支援上市股票和 ETF）")
            events = add_inferred_splits(s, raw, build_events(con, s, anchor, cutoff, base, raw["date"]))
            bad = price_limit_violations(s, raw, events, check_since, accepted)
            if bad:  # 還是對不起來：去 FinMind 查分割再檢查一次
                events = add_inferred_splits(
                    s, raw, build_events(con, s, anchor, cutoff, base, raw["date"], with_splits=True))
                bad = price_limit_violations(s, raw, events, check_since, accepted)
            if bad:
                d, msg = bad[0]
                raise DataNotReady(f"{msg}。確認沒問題的話執行：python paper_trade.py accept {s} {d}")
            data[s] = {"raw": raw, "events": events}
    except SourceError as e:
        raise DataNotReady(f"FinMind 抓不到：{e}")
    finally:
        con.close()
    return data


def add_inferred_splits(symbol: str, raw: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """整段歷史（含暖機期）裡超過漲跌停、又能用「一拆 k」解釋的跳空，補成分割事件。

    官方除權息表沒有分割（0050 2025-06 一拆四、國巨 2025-08 一拆四），不補的話還原價會有幾倍的斷層。
    """
    added = []
    for d, _ in price_limit_violations(symbol, raw, events, "", []):
        i = raw.index[raw["date"] == d][0]
        ev = events.set_index("date") if not events.empty else None
        ref = raw["close"].iat[i - 1]
        if ev is not None and d in ev.index:
            ref = (ref - float(ev.at[d, "cash"])) / float(ev.at[d, "stock_ratio"] * ev.at[d, "split_ratio"])
        ratio = infer_split_ratio(ref, raw["open"].iat[i], raw["close"].iat[i])
        if ratio:
            log(f"注意：{symbol} {d} 判斷為分割（股數 × {ratio:g}）")
            added.append({"date": d, "cash": 0.0, "stock_ratio": 1.0, "split_ratio": ratio})
    if not added:
        return events
    return align_events(raw["date"], pd.concat([events, pd.DataFrame(added)], ignore_index=True))


def price_limit_violations(symbol: str, raw: pd.DataFrame, events: pd.DataFrame, since: str,
                           accepted: list[str]) -> list[tuple[str, str]]:
    """還沒處理過的日子（> since）：開盤、收盤相對參考價不能超過漲跌停，超過代表有事件沒抓到。"""
    ev = events.set_index("date") if not events.empty else None
    closes = raw["close"].values
    out = []
    for i in range(1, len(raw)):
        d = raw["date"].iat[i]
        if d <= since or f"{symbol}@{d}" in accepted:
            continue
        ref = closes[i - 1]
        if ev is not None and d in ev.index:
            ref = (ref - float(ev.at[d, "cash"])) / float(ev.at[d, "stock_ratio"] * ev.at[d, "split_ratio"])
        for col in ("open", "close"):
            if abs(raw[col].iat[i] / ref - 1) > PRICE_LIMIT:
                out.append((d, f"{symbol} {d} {col} {raw[col].iat[i]} 相對參考價 {ref:.2f} 超過漲跌停，"
                               f"可能有分割、減資、增資或除權息沒抓到"))
                break
    return out


# ---------------------------------------------------------------- 訊號

def strategy_names(cfg: dict) -> list[str]:
    names = list(FIXED_STRATEGIES) if cfg["strategies"] == "all" else list(cfg["strategies"])
    if cfg.get("include_jev"):
        names.append("JEV_Heuristic")
    return names


def signals_for_dates(cfg: dict, data: dict[str, dict], dates: list[str]) -> dict[str, dict[str, dict[str, int]]]:
    """回傳 out[date][strategy][symbol]。

    第 d 天的訊號：拿「d 為止的原始價 + d 為止的除權息」重新算還原價再跑策略。
    每天的輸入只跟 d 以前有關，所以補跑和每天跑算出來完全一樣
    （直接用整段的還原價，之後才發生的除權息會讓浮點數差一點點，剛好相等的比較就會翻掉）。
    """
    out = {d: {name: {} for name in strategy_names(cfg)} for d in dates}
    jev = JEVDecisionModel(use_so1=False) if cfg.get("include_jev") else None
    for sym in cfg["symbols"]:
        raw, events = data[sym]["raw"], data[sym]["events"]
        have = [d for d in dates if d in set(raw["date"])]  # 停牌：沒有這天的 K 棒就沒有訊號
        ev_dates = sorted(events["date"]) if not events.empty else []
        # 加速：兩次除權息之間的日子，用「到這段最後一天」的資料算一次就好。
        # 這段裡 d 之後沒有事件，還原係數多乘的都是 1.0，策略又只看過去，所以跟逐日切到 d 算出來完全一樣
        segments: dict[str, list[str]] = {}
        for d in have:
            nxt = next((e for e in ev_dates if e > d), None)
            seg_end = max(x for x in have if nxt is None or x < nxt)
            segments.setdefault(seg_end, []).append(d)
        for seg_end, ds in segments.items():
            df = adjust(raw[raw["date"] <= seg_end],
                        events[events["date"] <= seg_end] if not events.empty else events)
            pos = {d: i for i, d in enumerate(df["date"])}
            for name in strategy_names(cfg):
                if name == "JEV_Heuristic":
                    for d in ds:
                        i = pos[d]
                        action, _, _ = jev.decide(build_state_document("", df.iloc[max(0, i - 119): i + 1]))
                        out[d][name][sym] = 1 if action == "BUY" else (-1 if action == "SELL" else 0)
                else:
                    sig = run_strategy(name, df)["signal"].values
                    for d in ds:
                        out[d][name][sym] = int(sig[pos[d]])
    return out


def bars_on(data: dict[str, dict], date: str) -> dict[str, dict]:
    out = {}
    for sym, d in data.items():
        row = d["raw"][d["raw"]["date"] == date]
        if not len(row):
            continue
        ev = d["events"][d["events"]["date"] == date] if not d["events"].empty else d["events"]
        e = ev.iloc[0] if len(ev) else None
        out[sym] = {"open_raw": float(row["open"].iat[0]), "close_raw": float(row["close"].iat[0]),
                    "dividend": float(e["cash"]) if e is not None else 0.0,
                    "split": float(e["stock_ratio"] * e["split_ratio"]) if e is not None else 0.0}
    return out


# ---------------------------------------------------------------- 帳本

def save_state(state: dict, path: str) -> None:
    # 先寫暫存檔、確實寫進硬碟再換掉：寫到一半當機或斷電也不會弄壞帳本（2026-11-20 加 fsync）
    from paper.storage import atomic_write_json
    atomic_write_json(path, state)


def base_dir_for(state_path: str) -> str:
    return os.path.dirname(os.path.abspath(state_path))


def cmd_init(args) -> int:
    if os.path.exists(args.state) and not args.force:
        log(f"{args.state} 已經存在。要重新開始請加 --force（舊的會備份）")
        return 1
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cutoff = cutoff_date(args.as_of)
    # 起始日 = cutoff 往回最近一個資料庫裡有的交易日；資料庫先補到 cutoff（第一次會從 400 天前補起）
    sync_warehouse(shift_days(cutoff, -WARMUP_DAYS - 14), cutoff)
    recent = trading_days(shift_days(cutoff, -14), cutoff)
    if not recent:
        log("找不到可以開始的交易日"); return 1
    d0 = recent[-1]
    data = load_market(cfg, shift_days(d0, -WARMUP_DAYS), d0, base_dir_for(args.state), check_since=d0, accepted=[])
    sigs = signals_for_dates(cfg, data, [d0])[d0]
    # 用 --as-of 建立的是拿現在的資料回補過去，屬於回測，不算即時模擬
    state = new_state(cfg, d0, strategy_names(cfg), bars_on(data, d0), sigs, live=args.as_of is None)
    if os.path.exists(args.state):
        os.replace(args.state, args.state.replace(".json", f".backup-{datetime.now():%Y%m%d%H%M%S}.json"))
    save_state(state, args.state)
    pending = sum(1 for a in state["accounts"].values() for s in a["slots"].values() if s["pending"])
    msg = (f"模擬盤建立完成：{len(state['accounts'])} 個帳戶，起始日 {d0}，"
           f"{pending} 筆單會在下一個交易日開盤成交")
    log(msg)
    write_status(args.state, True, msg)
    return 0


def cmd_run(args) -> int:
    if not os.path.exists(args.state):
        log("還沒有模擬帳戶，先跑 python paper_trade.py init")
        note(False, "還沒建立（python paper_trade.py init）")
        return 1
    state = _read_ledger(args.state)
    if state.get("version") != STATE_VERSION:
        log(f"帳本格式版本 {state.get('version')} 跟程式（{STATE_VERSION}）不一樣，不處理")
        write_status(args.state, False, "帳本格式版本不符"); return 1
    cfg = state["config"]
    with open(CONFIG_PATH, encoding="utf-8") as f:
        if json.load(f) != cfg:
            # 帳戶建立後股票、策略就固定了；改設定要重新 init --force（舊帳本會備份）
            log("注意：paper/config.json 跟建立帳戶時不一樣，這次照建立時的設定跑")
    cutoff = cutoff_date(args.as_of)
    last = state["last_processed"]
    if last >= cutoff:
        log(f"已經是最新（處理到 {last}）")
        if agents.apply_daily_late(state, ROOT, taipei_now(), log=log):
            save_state(state, args.state)
        write_status(args.state, True, f"已經是最新（處理到 {last}）"); return 0
    start = state["start_date"]
    anchor = shift_days(start, -WARMUP_DAYS)
    sync_warehouse(anchor, cutoff)
    # 歷史起點固定在「建立帳戶那天往前 400 天」：EMA、拋物線 SAR 跟起點有關，起點不動結果才可重現
    data = load_market(cfg, anchor, cutoff, base_dir_for(args.state),
                       check_since=last, accepted=state.get("accepted_anomalies", []))
    dates = [d for d in trading_days(shift_days(last, 1), cutoff)]
    if not dates:
        msg = f"沒有新的交易日（處理到 {last}）"
        log(msg)
        if agents.apply_daily_late(state, ROOT, taipei_now(), log=log):
            save_state(state, args.state)
        write_status(args.state, True, msg); return 0
    sigs = signals_for_dates(cfg, data, dates)
    # AI 親手操盤帳戶：第一次跑到就開戶（從上次處理到的那天起算 100 萬），訊號來自 agents/<名字>.json
    for name in agents.AGENTS:
        if name not in state["accounts"]:
            state["accounts"][name] = agents.new_daily_account(state, last)
            log(f"開了 {name} 親手操盤帳戶（從 {last} 起算）")
    now = taipei_now()
    for name in agents.AGENTS:
        orders = agents.load_orders(ROOT, name, log=log)
        for d in dates:
            sigs[d][name] = agents.daily_signals(orders, d, cfg["symbols"], now, name, log=log)
    for d in dates:
        process_day(state, d, bars_on(data, d), sigs[d])
        accs = state["accounts"].values()
        trades = sum(1 for a in accs for t in a["trades"] if t["date"] == d)
        divs = sum(1 for a in accs for t in a["dividends"] if t["date"] == d)
        splits = sum(1 for a in accs for t in a["splits"] if t["date"] == d)
        log(f"處理 {d}：成交 {trades} 筆" + (f"，配息 {divs} 筆" if divs else "")
            + (f"，配股／分割 {splits} 筆" if splits else ""))
    save_state(state, args.state)
    write_status(args.state, True, f"處理了 {dates[0]} ~ {dates[-1]}，共 {len(dates)} 個交易日")
    return 0


def cmd_accept(args) -> int:
    """使用者確認某檔某天的大漲大跌沒問題（例如查過是減資），放行那一天。"""
    if not args.symbol or not args.date:
        log("用法：python paper_trade.py accept 代號 日期，例如 accept 2330 2026-11-05"); return 1
    with open(args.state, encoding="utf-8") as f:
        state = json.load(f)
    key = f"{args.symbol}@{args.date}"
    accepted = state.setdefault("accepted_anomalies", [])
    if key not in accepted:
        accepted.append(key)
        save_state(state, args.state)
    log(f"已放行 {key}，下次執行會照常處理")
    return 0


# ---------------------------------------------------------------- 排名選股模擬盤

# 帳戶依 2026-10-31 的回測結果事先選定，之後不改（改了就不是往前驗證）：
#   Enh_*  指數增強：市值權重 × e^(0.5 × 標準化分數)，回測跟 0050 差不多、回落略小
#   Cap150 市值加權 150 檔（對照組），Rank_* 等權持有前 20 名（月營收、法人籌碼是回測裡唯二穩定為正的因子）
RANK_ENHANCE_K = 0.5
RANK_CONFIG = {"top": 20, "slippage": 0.001, "capital": 1_000_000, "benchmark": "0050",
               "accounts": ["Enh_composite", "Enh_revenue", "Cap150", "Rank_composite", "Rank_revenue",
                            "Rank_flow", "BuyHold_0050"]}


def rank_state_path(state_path: str) -> str:
    return os.path.join(base_dir_for(state_path), "rank_state.json")


def rank_targets(cfg: dict, signal_date: str) -> dict[str, list | dict]:
    """signal_date（上個月最後一個交易日）收盤後，各帳戶要持有的名單（list = 等權，dict = 權重）。
    只讀 signal_date 以前的資料。"""
    import numpy as np
    from strategies.ranking.factors import Panel, factor_scores, market_caps
    panel = Panel(shift_days(signal_date, -550), signal_date)
    scores = factor_scores(panel, signal_date)
    if scores.empty:
        raise DataNotReady(f"{signal_date} 算不出排名（資料庫歷史不夠）")
    caps = market_caps(panel, signal_date, list(scores.index)).dropna()
    out = {}
    for name in cfg["accounts"]:
        if name.startswith("BuyHold_"):
            out[name] = [cfg["benchmark"]]
        elif name == "Cap150":
            out[name] = caps.to_dict()
        elif name.startswith("Enh_"):
            sc = scores.loc[caps.index, name.removeprefix("Enh_")]
            z = (sc - sc.mean()) / (sc.std() or 1.0)
            out[name] = (caps * np.exp(RANK_ENHANCE_K * z)).to_dict()
        else:
            col = name.removeprefix("Rank_")
            out[name] = list(scores[col].sort_values(ascending=False).index[: cfg["top"]])
    return out


def rank_day_inputs(con, d: str, prev_d: str, symbols: set[str], base: str, anchor: str):
    """d 這天需要的行情和除權息（事件日期落在 prev_d 之後到 d 之間的都算在 d：休市順延）。"""
    bars = {s: {"open": o, "close": c} for s, o, c in con.execute(
        "SELECT symbol, open, close FROM prices WHERE date=?", (d,)) if s in symbols}
    events: dict[str, dict] = {}
    for s, ex_d, before, ref, value, kind in con.execute(
            "SELECT symbol, date, before, reference, value, kind FROM exrights WHERE date > ? AND date <= ?", (prev_d, d)):
        if s not in symbols or not before or not ref:
            continue
        if kind == "息":
            events[s] = {"cash": float(value or before - ref), "ratio": 1.0}
        elif kind == "權":
            events[s] = {"cash": 0.0, "ratio": before / ref}
        else:
            try:
                a = cached_finmind("amounts", s, anchor, base, refresh=True).get(ex_d)
            except SourceError:
                a = None
            if a and abs((before - a["cash"]) / a["stock_ratio"] / ref - 1) < 0.01:
                events[s] = {"cash": float(a["cash"]), "ratio": float(a["stock_ratio"])}
            else:
                log(f"注意：{s} {ex_d} 同時除權除息、拿不到拆分金額，用市值不變近似（全部算成配股）")
                events[s] = {"cash": 0.0, "ratio": before / ref}
    for s, cr_d, before, ref, reason in con.execute(
            "SELECT symbol, date, before, reference, reason FROM capred WHERE date > ? AND date <= ?", (prev_d, d)):
        if s in symbols and before and ref:
            log(f"注意：{s} {cr_d} 減資（{reason}），用市值不變近似處理")
            e = events.setdefault(s, {"cash": 0.0, "ratio": 1.0})
            e["ratio"] *= before / ref
    return bars, events


def detect_rank_splits(state: dict, d: str, bars: dict, events: dict) -> None:
    """持股今天開盤、收盤超過參考價漲跌停，又能用「一拆 k」解釋 → 補成分割事件（官方除權息表沒有分割）。

    解釋不了的就照實記帳、留一行紀錄：排名帳本一檔只佔 1/20，不因此停下整本帳。
    """
    prev_close = {}
    for acc in state["accounts"].values():
        for s in acc["holdings"]:
            if s in acc["last_close"]:
                prev_close[s] = acc["last_close"][s]
    for s, pc in prev_close.items():
        if s not in bars:
            continue
        e = events.get(s, {"cash": 0.0, "ratio": 1.0})
        ref = (pc - (e.get("cash") or 0.0)) / (e.get("ratio") or 1.0)
        o, c = bars[s]["open"], bars[s]["close"]
        if all(abs(px / ref - 1) <= PRICE_LIMIT for px in (o, c)):
            continue
        ratio = infer_split_ratio(ref, o, c)
        if ratio:
            log(f"注意：排名選股持股 {s} {d} 判斷為分割（股數 × {ratio:g}）")
            events[s] = {"cash": e.get("cash") or 0.0, "ratio": (e.get("ratio") or 1.0) * ratio}
        else:
            log(f"注意：排名選股持股 {s} {d} 開 {o} 收 {c}，相對參考價 {ref:.2f} 超過漲跌停又不像分割，照實記帳")


def cmd_init_rank(args) -> int:
    path = rank_state_path(args.state)
    if os.path.exists(path) and not args.force:
        log(f"{path} 已經存在。要重新開始請加 --force（舊的會備份）"); return 1
    cutoff = cutoff_date(args.as_of)
    sync_warehouse(shift_days(cutoff, -560), cutoff, parts=wh.MONTHLY_PARTS)
    recent = trading_days(shift_days(cutoff, -14), cutoff)
    if not recent:
        log("找不到可以開始的交易日"); return 1
    state = new_rank_state(dict(RANK_CONFIG), recent[-1], live=args.as_of is None)
    if os.path.exists(path):
        os.replace(path, path.replace(".json", f".backup-{datetime.now():%Y%m%d%H%M%S}.json"))
    save_state(state, path)
    log(f"排名選股模擬盤建立完成：{len(state['accounts'])} 個帳戶，起始日 {recent[-1]}，下個月第一個交易日開盤第一次換股")
    return 0


def _rank_agent_snapshot(state: dict, now) -> bool:
    """AI 帳戶看完最後處理日收盤下的單先記進帳本（下一個交易日開盤才成交）：之後再改檔案也不算數，不會偷看到隔天開盤。"""
    d, got_any = state["last_processed"], False
    for name in agents.AGENTS:
        got = agents.rank_weights(agents.load_orders(ROOT, name, log=log), d, now, name, log=log)
        if got is None:
            continue
        w, cash = got
        weights = {**w, CASH: cash} if (w and cash > 0) else (w or {CASH: 1.0})
        nxt = state.setdefault("agent_next", {})
        if nxt.get(name) != {"date": d, "weights": weights}:
            nxt[name] = {"date": d, "weights": weights}
            got_any = True
            log(f"排名選股：{name} {d} 的單收到了，下個交易日開盤調整")
    return got_any


def cmd_run_rank(args) -> int:
    path = rank_state_path(args.state)
    if not os.path.exists(path):
        note(True, "還沒建立（python paper_trade.py init-rank）")
        return 0  # 沒建立就不跑
    state = _read_ledger(path)
    if state.get("version") != RANK_STATE_VERSION:
        log("排名選股帳本格式版本不符，不處理"); note(False, "帳本格式版本不符"); return 1
    cfg = state["config"]
    cutoff = cutoff_date(args.as_of)
    last = state["last_processed"]
    anchor = shift_days(state["start_date"], -560)
    sync_warehouse(anchor, cutoff, parts=wh.MONTHLY_PARTS)
    days = trading_days(last, cutoff)  # 含 last 本身，方便知道前一個交易日
    if len(days) < 2:
        log(f"排名選股：沒有新的交易日（處理到 {last}）")
        if any(n in state["accounts"] for n in agents.AGENTS) and _rank_agent_snapshot(state, taipei_now()):
            save_state(state, path)
        note(True, f"沒有新的交易日（處理到 {last}）"); return 0
    for name in agents.AGENTS:  # AI 親手操盤帳戶：第一次跑到就開戶
        if name not in state["accounts"]:
            state["accounts"][name] = agents.new_rank_account(state, last)
            log(f"排名選股：開了 {name} 親手操盤帳戶（從 {last} 起算）")
    now = taipei_now()
    con = wh.connect()
    try:
        for prev_d, d in zip(days, days[1:]):
            held = {s for a in state["accounts"].values() for s in a["holdings"]}
            targets, signal = None, None
            if d[:7] != prev_d[:7]:  # 每月第一個交易日開盤換股，用上個月最後一個交易日的分數
                signal = prev_d
                targets = rank_targets(cfg, signal)
            for name, want in list(state.get("agent_next", {}).items()):  # 看完 prev_d 收盤下的單，d 開盤調整
                if want["date"] == prev_d:
                    targets = dict(targets or {})
                    targets[name] = want["weights"]
                    signal = signal or prev_d
                    del state["agent_next"][name]
            need = held | ({s for t in targets.values() for s in t if s != CASH} if targets else set())
            bars, events = rank_day_inputs(con, d, prev_d, need, base_dir_for(args.state), anchor)
            detect_rank_splits(state, d, bars, events)
            process_rank_day(state, d, bars, events, targets, signal, log=log)
            n = sum(1 for a in state["accounts"].values() for t in a["trades"] if t["date"] == d)
            if targets or n:
                log(f"排名選股 {d}：" + (f"換股（訊號日 {signal}），" if targets else "") + f"成交 {n} 筆")
    finally:
        con.close()
    _rank_agent_snapshot(state, now)
    save_state(state, path)
    log(f"排名選股：處理到 {state['last_processed']}")
    note(True, f"處理到 {state['last_processed']}")
    last_rb = max((r["date"] for a in state["accounts"].values() for r in a["rebalances"]), default=None)
    if last_rb and last_rb > last:  # 這次執行有換股：每月一次的例行通知
        summary = "、".join(f"{r['name']} {r['return']:+.1%}" for r in summarize_rank(state)[:3])
        notify(args, f"rebalance:{last_rb}", "排名選股模擬盤換股完成", f"{last_rb} 開盤換股。目前前三名：{summary}")
    return 0


# ---------------------------------------------------------------- 新聞版模擬盤

# 2026-10-31 加的往前實驗：重大訊息由 Claude 判斷利多／利空（data/news.py），看「避開利空」有沒有幫助。
#   Enh_control  跟排名選股的 Enh_composite 同一套指數增強（同一天開始，當對照組）
#   Enh_news     同一套權重，但判成利空的股票：持有的隔天開盤賣掉、之後 block_days 天內換股時不買，
#                那部分權重留現金（不分給別檔，不然台積電這種大權重被避開時，差距會變成「其他股票加倍」）
# 新聞沒辦法回測（拿舊新聞判斷等於偷看答案），只能往前跑幾個月比較兩個帳戶。
# 開盤價落在跌停附近（參考價 × 0.9，四捨五入到檔位後最多高一點）：利空隔天常跌停無量，當作賣不掉。
# 注意：一般換股、其他帳戶沒有這個限制，所以新聞版的出場還是比真實情況樂觀一些
LIMIT_DOWN_OPEN = 0.095
NEWS_CONFIG = {"slippage": 0.001, "capital": 1_000_000, "benchmark": "0050", "block_days": 30,
               "accounts": ["Enh_control", "Enh_news", "BuyHold_0050"]}


def news_state_path(state_path: str) -> str:
    return os.path.join(base_dir_for(state_path), "news_state.json")


def news_judgment_dir(state_path: str) -> str:
    return os.path.join(base_dir_for(state_path), "news", "judgments")


def news_targets(cfg: dict, signal_date: str, blocked: set[str]) -> dict[str, list | dict]:
    base = rank_targets({"accounts": ["Enh_composite"], "benchmark": cfg["benchmark"], "top": 20},
                        signal_date)["Enh_composite"]
    news_w = {s: w for s, w in base.items() if s not in blocked}
    skipped = sum(w for s, w in base.items() if s in blocked)
    if skipped:
        news_w[CASH] = skipped
    return {"Enh_control": base, "Enh_news": news_w,
            f"BuyHold_{cfg['benchmark']}": [cfg["benchmark"]]}


def cmd_init_news(args) -> int:
    path = news_state_path(args.state)
    if os.path.exists(path) and not args.force:
        log(f"{path} 已經存在。要重新開始請加 --force（舊的會備份）"); return 1
    cutoff = cutoff_date(args.as_of)
    sync_warehouse(shift_days(cutoff, -560), cutoff, parts=wh.MONTHLY_PARTS)
    recent = trading_days(shift_days(cutoff, -14), cutoff)
    if not recent:
        log("找不到可以開始的交易日"); return 1
    state = new_rank_state(dict(NEWS_CONFIG), recent[-1], live=args.as_of is None)
    state["news_exits"] = []
    if os.path.exists(path):
        os.replace(path, path.replace(".json", f".backup-{datetime.now():%Y%m%d%H%M%S}.json"))
    save_state(state, path)
    log(f"新聞版模擬盤建立完成：{len(state['accounts'])} 個帳戶，起始日 {recent[-1]}，下個月第一個交易日開盤第一次換股")
    return 0


def cmd_run_news(args) -> int:
    from data import news
    path = news_state_path(args.state)
    if not os.path.exists(path):
        note(True, "還沒建立（python paper_trade.py init-news）")
        return 0
    state = _read_ledger(path)
    if state.get("version") != RANK_STATE_VERSION:
        log("新聞版帳本格式版本不符，不處理"); note(False, "帳本格式版本不符"); return 1
    cfg = state["config"]
    cutoff = cutoff_date(args.as_of)
    last = state["last_processed"]
    anchor = shift_days(state["start_date"], -560)
    sync_warehouse(anchor, cutoff, parts=wh.MONTHLY_PARTS)
    days = trading_days(last, cutoff)
    if len(days) < 2:
        log(f"新聞版：沒有新的交易日（處理到 {last}）"); note(True, f"沒有新的交易日（處理到 {last}）"); return 0
    judgments = news.load_judgments(news_judgment_dir(args.state), log=log)
    acc = state["accounts"]["Enh_news"]
    # 判成利空、還沒賣掉的持股（停牌或跌停開盤賣不掉時記著，之後每天再試，不因為過了 block_days 就忘記）
    owed = state.setdefault("news_pending_exit", {})
    con = wh.connect()
    try:
        for prev_d, d in zip(days, days[1:]):
            blocked = news.blocked_on(judgments, d, cfg["block_days"])
            for s, ids in blocked.items():
                if s in acc["holdings"]:
                    owed[s] = sorted(set(owed.get(s, [])) | set(ids))
            held = {s for a in state["accounts"].values() for s in a["holdings"]}
            targets, signal = None, None
            if d[:7] != prev_d[:7]:
                signal = prev_d
                targets = news_targets(cfg, signal, set(blocked))
            need = held | ({s for t in targets.values() for s in t} if targets else set())
            bars, events = rank_day_inputs(con, d, prev_d, need, base_dir_for(args.state), anchor)
            detect_rank_splits(state, d, bars, events)
            exits, stuck = set(), set()
            for s in sorted(owed):
                if s not in acc["holdings"] or s not in bars:
                    continue
                # 參考價：前一天收盤扣掉今天（含停牌期間累積、今天才套用）的除權息
                e, pe = events.get(s, {}), state.get("pending_events", {}).get(s, {})
                cash = (e.get("cash") or 0.0) + (pe.get("cash") or 0.0)
                ratio = (e.get("ratio") or 1.0) * (pe.get("ratio") or 1.0)
                ref = (acc["last_close"].get(s, 0.0) - cash) / ratio
                if ref > 0 and bars[s]["open"] <= ref * (1 - LIMIT_DOWN_OPEN):
                    log(f"新聞版 {d}：{s} 跌停開盤，當作賣不掉，明天再試")
                    stuck.add(s)  # 換股日也不能賣
                    continue
                exits.add(s)
            sold_before = {t["symbol"] for t in acc["trades"] if t["date"] == d and t["side"] == "sell"}
            process_rank_day(state, d, bars, events, targets, signal, log=log, exits={"Enh_news": exits},
                             frozen={"Enh_news": stuck})
            sold = {t["symbol"] for t in acc["trades"] if t["date"] == d and t["side"] == "sell"} - sold_before
            for s in sorted(owed):
                if s in acc["holdings"]:
                    continue
                if s in sold:  # 指定出場或換股日不在名單裡被賣掉，都算因利空出場
                    state["news_exits"].append({"date": d, "symbol": s, "ids": owed[s]})
                    log(f"新聞版 {d}：{s} 判成利空（{'、'.join(owed[s])}），開盤賣出")
                del owed[s]  # 賣掉了（或配股減資後變 0 股）
            n = sum(1 for a in state["accounts"].values() for t in a["trades"] if t["date"] == d)
            if targets or n:
                log(f"新聞版 {d}：" + (f"換股（訊號日 {signal}，避開利空 {len(blocked)} 檔），" if targets else "")
                    + f"成交 {n} 筆")
    finally:
        con.close()
    save_state(state, path)
    log(f"新聞版：處理到 {state['last_processed']}")
    note(True, f"處理到 {state['last_processed']}")
    return 0


def cmd_status(args) -> int:
    if not os.path.exists(args.state):
        print("還沒有模擬帳戶，先跑 python paper_trade.py init"); return 1
    with open(args.state, encoding="utf-8") as f:
        state = json.load(f)
    print(f"起始日 {state['start_date']}，處理到 {state['last_processed']}")
    if not state.get("live_from"):
        print("注意：這是用 --as-of 回補建立的測試帳本，結果等於回測，不是即時模擬")
    print(f"{'帳戶':<26}{'資產':>14}{'報酬':>9}{'比基準':>9}{'最大回落':>9}{'持股':>6}{'交易':>6}{'配息':>10}")
    for r in summarize(state):
        print(f"{r['name']:<26}{r['equity']:>14,.0f}{r['return']:>+9.2%}{r['vs_benchmark']:>+9.2%}"
              f"{r['max_drawdown']:>9.2%}{r['holdings']:>6}{r['trades']:>6}{r['dividends']:>10,.0f}")
    return 0


def acquire_lock() -> bool:
    try:
        if os.path.exists(LOCK_PATH) and time.time() - os.path.getmtime(LOCK_PATH) > 7200:
            os.remove(LOCK_PATH)  # 超過兩小時的鎖當作上次當掉留下的
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $xml.GetElementsByTagName('text')
$t.Item(0).AppendChild($xml.CreateTextNode($env:TOAST_TITLE)) | Out-Null
$t.Item(1).AppendChild($xml.CreateTextNode($env:TOAST_BODY)) | Out-Null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def notify(args, key: str, title: str, body: str) -> None:
    """Windows 右下角通知。只有正式帳本（預設路徑、沒有 --as-of）才通知；同一件事一天只通知一次。

    文字用環境變數傳給 PowerShell，避免引號、中文被命令列弄壞。通知失敗不影響記帳。
    """
    if os.path.abspath(args.state) != os.path.abspath(DEFAULT_STATE) or args.as_of:
        return
    path = os.path.join(base_dir_for(args.state), "notified.json")
    today = taipei_now().strftime("%Y-%m-%d")
    sent = _read_json(path) if os.path.exists(path) else {}
    if sent.get(key) == today:
        return
    try:
        from paper import failover
        failover.toast(title, body)  # Windows 跳通知；雲端主機（Linux）交給桌機跳
        sent[key] = today
        _write_json(path, sent)
    except Exception as e:
        log(f"通知送不出去：{e}")


def run_both(args) -> int:
    """一般策略帳本和排名選股帳本各自補到最新：一本出問題不會擋住另一本，最後合併寫一份 status。"""
    parts, worst = [], 0
    if os.path.abspath(args.state) == os.path.abspath(DEFAULT_STATE):
        try:  # 每天備份一次所有帳本（paper/data/backups/日期/，留 30 天）
            from paper.storage import daily_backup
            folder = daily_backup()
            if folder:
                log(f"帳本備份到 {folder}")
        except Exception as e:
            log(f"備份發生錯誤：{type(e).__name__}: {e}")
    for label, fn in (("一般帳本", cmd_run), ("排名選股", cmd_run_rank), ("新聞版", cmd_run_news)):
        try:
            code = fn(args)
            parts.append((code == 0, f"{label}：{LAST_STATUS['message']}"))
        except DataNotReady as e:
            log(f"{label} 這次先不處理：{e}")
            code = 1
            parts.append((False, f"{label}：這次先不處理，下次會自動再試：{e}"))
        except Exception as e:
            log(f"{label} 發生錯誤：{type(e).__name__}: {e}\n{traceback.format_exc()}")
            code = 1
            parts.append((False, f"{label}：發生錯誤 {type(e).__name__}: {e}"))
        worst = max(worst, code)
    # 順便累積盤中 1 分 K（Yahoo 只保留最近一週，要每天存；測試和回測不抓）。失敗不影響帳本
    if not args.no_sync and args.as_of is None and os.path.abspath(args.state) == os.path.abspath(DEFAULT_STATE):
        try:
            from data import intraday
            intraday.cmd_fetch(log=log)
        except Exception as e:
            log(f"分 K 發生錯誤：{type(e).__name__}: {e}")
        try:  # 上櫃每日行情（櫃買中心只給最近一天，要每天存；盤中多盯用它挑上櫃股票）
            from data import otc
            otc.fetch(log=log)
        except Exception as e:
            log(f"上櫃行情：{e}")
    write_status(args.state, all(ok for ok, _ in parts), " ／ ".join(m for _, m in parts))
    for ok, msg in parts:
        if not ok and "還沒建立" not in msg:
            notify(args, f"fail:{msg[:40]}", "模擬盤需要注意", msg)
    # 帳本落後超過 7 天（電腦一直沒開、或資料一直抓不到）也提醒
    try:
        last = _read_json(args.state)["last_processed"]
        if shift_days(last, 7) < cutoff_date(args.as_of):
            notify(args, "stale", "模擬盤好幾天沒更新", f"一般帳本只處理到 {last}，請看網頁「模擬交易」頁的狀態")
    except (OSError, KeyError, ValueError):
        pass
    return worst


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "init-rank", "init-news", "run", "status", "accept"])
    parser.add_argument("symbol", nargs="?", help="accept 用：股票代號")
    parser.add_argument("date", nargs="?", help="accept 用：日期 YYYY-MM-DD")
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--as-of", default=None, help="測試用：假裝今天是這一天（YYYY-MM-DD）")
    parser.add_argument("--force", action="store_true", help="init 時覆蓋既有帳戶（會先備份）")
    parser.add_argument("--no-sync", action="store_true", help="測試用：不更新本機資料庫，只用已經有的資料")
    args = parser.parse_args()
    global LOG_PATH, LOCK_PATH, SKIP_SYNC
    SKIP_SYNC = args.no_sync
    state_dir = os.path.dirname(os.path.abspath(args.state))
    os.makedirs(state_dir, exist_ok=True)
    if not HEADLESS:  # 排程（無主控台）時 stdout 已經接到預設紀錄檔，維持不變
        LOG_PATH = os.path.join(state_dir, "paper.log")
    LOCK_PATH = os.path.join(state_dir, "run.lock")
    if args.as_of:
        try:
            datetime.strptime(args.as_of, "%Y-%m-%d")
        except ValueError:
            parser.error("--as-of 要是 YYYY-MM-DD")
    if args.command == "status":
        return cmd_status(args)
    if args.command in ("run", "accept") and os.path.abspath(args.state) == os.path.abspath(DEFAULT_STATE) \
            and not args.as_of:
        from paper import failover
        if not failover.allowed():  # 兩台接力：現在不是這台在跑（帳本在另一台），這台不要動帳本
            log("待命中：現在由另一台電腦跑模擬盤，這台不處理"); return 0
    if not acquire_lock():
        log("另一個模擬盤程序正在跑，這次跳過"); return 1
    try:
        if args.command == "accept":
            return cmd_accept(args)
        if args.command == "init-rank":
            return cmd_init_rank(args)
        if args.command == "init-news":
            return cmd_init_news(args)
        if args.command == "init":
            return cmd_init(args)
        return run_both(args)
    except DataNotReady as e:
        log(f"這次先不處理：{e}")
        write_status(args.state, False, f"這次先不處理，下次會自動再試：{e}")
        return 1
    except Exception as e:
        log(f"發生錯誤：{type(e).__name__}: {e}")
        write_status(args.state, False, f"發生錯誤：{type(e).__name__}: {e}")
        raise
    finally:
        os.remove(LOCK_PATH)


if __name__ == "__main__":
    sys.exit(main())
