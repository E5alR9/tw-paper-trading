"""本機資料庫：證交所／公開資訊觀測站的全市場官方資料，一天一天存進 SQLite（warehouse/market.db）。

排名選股要「每天、每一檔」的資料，一檔一檔抓太慢；官方有「一次請求給全市場」的表，這裡把它們存起來：
  prices     每日行情（開高低收、成交股數、成交金額）        證交所 MI_INDEX
  inst       每日三大法人買賣超股數                           證交所 T86
  valuation  每月最後一個交易日的本益比、股價淨值比、殖利率     證交所 BWIBBU_d
  exrights   除權除息結果（前收、參考價）                     證交所 TWT49U，按月
  capred     減資恢復買賣（前收、參考價）                      證交所 TWTAUU，按月
  revenue    每月營收（含年增率），以「次月 11 日」當作可用日   公開資訊觀測站，按月

只收上市（證交所）股票；上櫃不在範圍內。抓過的日子不會重抓，可以中斷後接著補。

    python -m data.warehouse sync --start 2019-01-01      # 補資料（第一次要一兩個小時）
    python -m data.warehouse status
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "warehouse", "market.db")
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
TWSE = "https://www.twse.com.tw/rwd/zh"
MOPS = "https://mopsov.twse.com.tw/nas/t21/sii"
MIN_INTERVAL = 2.0  # 證交所大約每 5 秒 3 次以上就會擋，保守一點

SCHEMA = """
CREATE TABLE IF NOT EXISTS days (date TEXT PRIMARY KEY, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS prices (date TEXT, symbol TEXT, open REAL, high REAL, low REAL, close REAL,
    volume REAL, value REAL, PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS inst (date TEXT, symbol TEXT, foreign_net REAL, trust_net REAL, dealer_net REAL,
    PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS valuation (date TEXT, symbol TEXT, pe REAL, pb REAL, yield REAL,
    PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS exrights (date TEXT, symbol TEXT, before REAL, reference REAL, value REAL, kind TEXT,
    PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS capred (date TEXT, symbol TEXT, before REAL, reference REAL, reason TEXT,
    PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS revenue (ym TEXT, symbol TEXT, revenue REAL, yoy REAL, available TEXT,
    PRIMARY KEY (ym, symbol));
CREATE TABLE IF NOT EXISTS fetched (task TEXT PRIMARY KEY, fetched_on TEXT);
CREATE TABLE IF NOT EXISTS chips (date TEXT, symbol TEXT, shares REAL, foreign_pct REAL, margin REAL, short REAL,
    PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS industry (symbol TEXT PRIMARY KEY, code TEXT, fetched_on TEXT);
"""


class FetchError(Exception):
    pass


_last_request = 0.0


def _get(url: str, params: dict | None = None, timeout: int = 40) -> requests.Response:
    global _last_request
    last_err = None
    for attempt in range(4):
        wait = MIN_INTERVAL - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.time()
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r
            last_err = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last_err = str(e)
        time.sleep(10 * (attempt + 1))  # 被擋時多等一下
    raise FetchError(f"{url} {params} 失敗：{last_err}")


def _num(v) -> float | None:
    s = str(v).replace(",", "").strip()
    if s in ("", "--", "---", "-", "X", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _table(j: dict, key_field: str) -> tuple[list[str], list[list]]:
    """證交所新版回 tables=[...]，舊版直接回 fields/data；找含 key_field 欄位的那張。"""
    if "fields" in j and key_field in (j.get("fields") or []):
        return j["fields"], j.get("data") or []
    for t in j.get("tables") or []:
        if key_field in (t.get("fields") or []):
            return t["fields"], t.get("data") or []
    raise FetchError(f"找不到含「{key_field}」的表格")


def _col(fields: list[str], *names: str) -> int:
    for n in names:
        if n in fields:
            return fields.index(n)
    raise FetchError(f"找不到欄位 {names}")


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=120)  # 背景補資料時另一個程式可能正在寫，等一下
    con.executescript(SCHEMA)
    return con


def taipei_today() -> str:
    return (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 每日

def fetch_prices(date: str) -> list[tuple] | None:
    """某天上市全部股票的行情；休市回 None，查詢日期還沒到丟 FetchError。"""
    j = _get(f"{TWSE}/afterTrading/MI_INDEX", {"date": date.replace("-", ""), "type": "ALLBUT0999",
                                                "response": "json"}).json()
    stat = str(j.get("stat") or "")
    if stat != "OK":
        if "沒有符合條件" in stat:
            return None
        raise FetchError(f"{date} 行情：{stat}")
    f, data = _table(j, "證券代號")
    c = {k: _col(f, k) for k in ("證券代號", "開盤價", "最高價", "最低價", "收盤價", "成交股數", "成交金額")}
    rows = []
    for r in data:
        o, h, l, cl = (_num(r[c[k]]) for k in ("開盤價", "最高價", "最低價", "收盤價"))
        if o and h and l and cl:
            rows.append((date, r[c["證券代號"]].strip(), o, h, l, cl, _num(r[c["成交股數"]]) or 0.0,
                         _num(r[c["成交金額"]]) or 0.0))
    return rows


def fetch_inst(date: str) -> list[tuple] | None:
    """三大法人買賣超。還沒公布（通常比收盤行情晚）或那天沒有資料回 None，其他異常丟 FetchError。"""
    j = _get(f"{TWSE}/fund/T86", {"date": date.replace("-", ""), "selectType": "ALLBUT0999",
                                  "response": "json"}).json()
    stat = str(j.get("stat") or "")
    if stat != "OK":
        if "沒有符合條件" in stat:
            return None
        raise FetchError(f"{date} 三大法人：{stat}")
    f, data = _table(j, "證券代號")
    sym = _col(f, "證券代號")
    fo = _col(f, "外陸資買賣超股數(不含外資自營商)", "外資買賣超股數")
    tr = _col(f, "投信買賣超股數")
    de = _col(f, "自營商買賣超股數")
    return [(date, r[sym].strip(), _num(r[fo]) or 0.0, _num(r[tr]) or 0.0, _num(r[de]) or 0.0) for r in data]


def fetch_chips(date: str) -> list[tuple]:
    """月底籌碼：外資持股表（發行股數、外資持股比率）＋ 融資融券餘額（張）。兩張表合併成一列一檔。"""
    j = _get(f"{TWSE}/fund/MI_QFIIS", {"date": date.replace("-", ""), "selectType": "ALLBUT0999",
                                       "response": "json"}).json()
    if str(j.get("stat")) != "OK":
        raise FetchError(f"{date} 外資持股：{j.get('stat')}")
    f, data = _table(j, "證券代號")
    sym, sh, pct = _col(f, "證券代號"), _col(f, "發行股數"), _col(f, "全體外資及陸資持股比率")
    out = {r[sym].strip(): [_num(r[sh]), _num(r[pct]), None, None] for r in data}
    if len(out) < 500:
        raise FetchError(f"{date} 外資持股只有 {len(out)} 筆")
    j = _get(f"{TWSE}/marginTrading/MI_MARGN", {"date": date.replace("-", ""), "selectType": "STOCK",
                                                "response": "json"}).json()
    if str(j.get("stat")) != "OK":
        raise FetchError(f"{date} 融資融券：{j.get('stat')}")
    f, data = _table(j, "代號")
    # 欄位依序是 融資（買進、賣出、現金償還、前日餘額、今日餘額…）、融券（…今日餘額…），兩組都叫「今日餘額」
    bal = [i for i, name in enumerate(f) if name == "今日餘額"]
    code = _col(f, "代號")
    for r in data:
        s = r[code].strip()
        if s in out and len(bal) >= 2:
            out[s][2], out[s][3] = _num(r[bal[0]]), _num(r[bal[1]])
    return [(date, s, *v) for s, v in out.items()]


def sync_industry(con: sqlite3.Connection) -> None:
    """上市公司產業別（證交所開放資料，只有現在的公司；下市公司查不到就當「未知」）。一個月更新一次。"""
    today = taipei_today()
    row = con.execute("SELECT MAX(fetched_on) FROM industry").fetchone()
    if row and row[0] and row[0][:7] == today[:7]:
        return
    r = _get("https://openapi.twse.com.tw/v1/opendata/t187ap03_L")
    rows = [(d["公司代號"].strip(), str(d.get("產業別") or "").strip(), today) for d in r.json()]
    if len(rows) < 500:
        raise FetchError(f"產業別只有 {len(rows)} 筆")
    with con:
        con.executemany("INSERT OR REPLACE INTO industry VALUES (?,?,?)", rows)


def fetch_valuation(date: str) -> list[tuple]:
    j = _get(f"{TWSE}/afterTrading/BWIBBU_d", {"date": date.replace("-", ""), "selectType": "ALL",
                                               "response": "json"}).json()
    if str(j.get("stat")) != "OK":
        raise FetchError(f"{date} 本益比表：{j.get('stat')}")
    f, data = _table(j, "證券代號")
    sym, pe, pb, y = (_col(f, "證券代號"), _col(f, "本益比"), _col(f, "股價淨值比"), _col(f, "殖利率(%)"))
    rows = [(date, r[sym].strip(), _num(r[pe]), _num(r[pb]), _num(r[y])) for r in data]
    if len(rows) < 500:  # 正常有九百多檔，太少代表回應不完整，不能存成「已抓」
        raise FetchError(f"{date} 本益比表只有 {len(rows)} 筆")
    return rows


# ---------------------------------------------------------------- 每月

def _roc_to_iso(roc: str) -> str:
    roc = roc.strip()
    if "年" in roc:
        y, rest = roc.split("年")
        m, rest = rest.split("月")
        d = rest.rstrip("日")
    else:
        y, m, d = roc.split("/")
    return f"{int(y) + 1911}-{int(m):02d}-{int(d):02d}"


def fetch_exrights(start: str, end: str) -> list[tuple]:
    j = _get(f"{TWSE}/exRight/TWT49U", {"startDate": start.replace("-", ""), "endDate": end.replace("-", ""),
                                        "response": "json"}).json()
    if str(j.get("stat")) != "OK":
        if "沒有符合條件" in str(j.get("stat")):
            return []
        raise FetchError(f"除權息結果 {start}~{end}：{j.get('stat')}")
    f = j["fields"]
    c = {k: _col(f, k) for k in ("資料日期", "股票代號", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息")}
    return [(_roc_to_iso(r[c["資料日期"]]), r[c["股票代號"]].strip(), _num(r[c["除權息前收盤價"]]),
             _num(r[c["除權息參考價"]]), _num(r[c["權值+息值"]]), r[c["權/息"]].strip()) for r in j.get("data") or []]


def fetch_capred(start: str, end: str) -> list[tuple]:
    j = _get(f"{TWSE}/reducation/TWTAUU", {"startDate": start.replace("-", ""), "endDate": end.replace("-", ""),
                                           "response": "json"}).json()
    if str(j.get("stat")) != "OK":
        if "沒有符合條件" in str(j.get("stat")):
            return []
        raise FetchError(f"減資 {start}~{end}：{j.get('stat')}")
    f = j["fields"]
    c = {k: _col(f, k) for k in ("恢復買賣日期", "股票代號", "停止買賣前收盤價格", "恢復買賣參考價", "減資原因")}
    return [(_roc_to_iso(r[c["恢復買賣日期"]]), r[c["股票代號"]].strip(), _num(r[c["停止買賣前收盤價格"]]),
             _num(r[c["恢復買賣參考價"]]), r[c["減資原因"]].strip()) for r in j.get("data") or []]


_REV_ROW = re.compile(r"<tr align=right><td align=center>(\w+)</td><td align=left>[^<]*</td>"
                      r"<td nowrap>([^<]*)</td><td nowrap>[^<]*</td><td nowrap>([^<]*)</td>", re.I)


def fetch_revenue(ym: str) -> list[tuple]:
    """某月（YYYY-MM）上市公司營收。年增率自己用「當月 / 去年當月」算，可用日 = 次月 11 日。"""
    y, m = int(ym[:4]), int(ym[5:7])
    nxt = datetime(y + (m == 12), m % 12 + 1, 11).strftime("%Y-%m-%d")
    rows = {}
    for suffix in ("0", "1"):  # 0 = 國內公司，1 = 外國公司（KY）
        r = _get(f"{MOPS}/t21sc03_{y - 1911}_{m}_{suffix}.html")
        html = r.content.decode("big5", errors="replace")
        for sym, cur, last_year in _REV_ROW.findall(html):
            rev, prev = _num(cur), _num(last_year)
            if rev is None:
                continue
            yoy = (rev / prev - 1) if prev and prev > 0 else None
            rows[sym] = (ym, sym, rev, yoy, nxt)
    if len(rows) < 500:  # 正常九百多家；太少代表頁面格式變了或伺服器回「查詢過載」
        raise FetchError(f"{ym} 月營收只解析到 {len(rows)} 家")
    return list(rows.values())


# ---------------------------------------------------------------- 同步

def weekdays(start: str, end: str) -> list[str]:
    out, d, last = [], datetime.strptime(start, "%Y-%m-%d"), datetime.strptime(end, "%Y-%m-%d")
    while d <= last:
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    return out


def months(start: str, end: str) -> list[str]:
    out, y, m = [], int(start[:4]), int(start[5:7])
    while f"{y:04d}-{m:02d}" <= end[:7]:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def month_end(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).strftime("%Y-%m-%d")


def sync_days(con: sqlite3.Connection, start: str, end: str, log=print) -> None:
    """每日行情 + 三大法人。沒資料的平日要等後面出現交易日才記成休市（跟模擬盤同一套規則）。"""
    done = {d for (d,) in con.execute("SELECT date FROM days")}
    pending = []
    todo = [d for d in weekdays(start, end) if d not in done]
    for i, d in enumerate(todo):
        try:
            rows = fetch_prices(d)
        except FetchError as e:
            if "大於今日" in str(e):
                break
            raise
        if rows is None:
            pending.append(d)
            continue
        try:
            inst = fetch_inst(d)
        except FetchError as e:
            if "小於" not in str(e):  # 證交所三大法人只從 2012-05-02 開始有，更早的日子當作沒有法人資料
                raise
            inst = []
        if inst is None:
            if d >= (datetime.strptime(taipei_today(), "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d"):
                break  # 最近幾天：三大法人只是還沒公布，這天先不記，下次再抓
            inst = []  # 很久以前的日子真的沒有，就當那天沒有法人資料
        with con:
            con.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?)", rows)
            con.executemany("INSERT OR REPLACE INTO inst VALUES (?,?,?,?,?)", inst)
            con.executemany("INSERT OR REPLACE INTO days VALUES (?, 'closed')", [(p,) for p in pending])
            con.execute("INSERT OR REPLACE INTO days VALUES (?, 'trading')", (d,))
        pending = []
        if i % 20 == 0:
            log(f"  {d}：{len(rows)} 檔行情、{len(inst)} 檔法人（{i + 1}/{len(todo)}）")


MONTHLY_PARTS = ("exrights", "capred", "valuation", "revenue", "chips")


def sync_monthly(con: sqlite3.Connection, start: str, end: str, log=print, parts=MONTHLY_PARTS) -> None:
    """每月資料。parts 指定要哪幾種（模擬盤一般帳本只需要除權息和減資）。"""
    today = taipei_today()
    for ym in months(start, end):
        me = month_end(ym)
        # 下個月已經有交易日 → 這個月的最後一個交易日確定了，月底估值可以抓（換股當天就要用）
        complete = con.execute("SELECT 1 FROM days WHERE status='trading' AND date > ?", (me,)).fetchone() is not None
        for task, fn, sql in (
            ("exrights", lambda: fetch_exrights(ym + "-01", me), "INSERT OR REPLACE INTO exrights VALUES (?,?,?,?,?,?)"),
            ("capred", lambda: fetch_capred(ym + "-01", me), "INSERT OR REPLACE INTO capred VALUES (?,?,?,?,?)"),
        ):
            if task not in parts:
                continue
            key = f"{task}:{ym}"
            row = con.execute("SELECT fetched_on FROM fetched WHERE task=?", (key,)).fetchone()
            if row and (row[0] > me or row[0] == today):  # 月份過完後抓的就是完整的；當月一天最多抓一次
                continue
            rows = fn()
            with con:
                con.executemany(sql, rows)
                con.execute("INSERT OR REPLACE INTO fetched VALUES (?,?)", (key, today))
        # 每月最後一個交易日的估值
        last = con.execute("SELECT MAX(date) FROM days WHERE status='trading' AND date LIKE ?", (ym + "%",)).fetchone()[0]
        if "valuation" in parts and complete and last:
            key = f"valuation:{ym}"
            if not con.execute("SELECT 1 FROM fetched WHERE task=?", (key,)).fetchone():
                rows = fetch_valuation(last)
                with con:
                    con.executemany("INSERT OR REPLACE INTO valuation VALUES (?,?,?,?,?)", rows)
                    con.execute("INSERT OR REPLACE INTO fetched VALUES (?,?)", (key, today))
        # 月底籌碼：發行股數、外資持股比率、融資融券餘額（月底換股時用，跟估值同一天）
        if "chips" in parts and complete and last:
            key = f"chips:{ym}"
            if not con.execute("SELECT 1 FROM fetched WHERE task=?", (key,)).fetchone():
                rows = fetch_chips(last)
                with con:
                    con.executemany("INSERT OR REPLACE INTO chips VALUES (?,?,?,?,?,?)", rows)
                    con.execute("INSERT OR REPLACE INTO fetched VALUES (?,?)", (key, today))
        # 營收：次月 10 日後才公布完整
        avail = datetime(int(ym[:4]) + (ym[5:7] == "12"), int(ym[5:7]) % 12 + 1, 11).strftime("%Y-%m-%d")
        if "revenue" in parts and avail <= today:
            key = f"revenue:{ym}"
            if not con.execute("SELECT 1 FROM fetched WHERE task=?", (key,)).fetchone():
                rows = fetch_revenue(ym)
                with con:
                    con.executemany("INSERT OR REPLACE INTO revenue VALUES (?,?,?,?,?)", rows)
                    # 申報期限遇假日會順延，15 號以前抓的可能少了晚報的公司：先存，但不記成完成，之後每天再補
                    if today >= shift15(avail):
                        con.execute("INSERT OR REPLACE INTO fetched VALUES (?,?)", (key, today))
        log(f"  {ym} 月資料完成")


def shift15(avail: str) -> str:
    """營收可用日（次月 11 日）→ 次月 15 日。"""
    return avail[:8] + "15"


def sync(start: str, end: str | None = None, log=print) -> None:
    end = end or taipei_today()
    con = connect()
    log(f"同步每日行情與法人 {start} ~ {end}")
    sync_days(con, start, end, log)
    log("同步每月資料（除權息、減資、估值、營收、籌碼）")
    sync_monthly(con, start, end, log)
    sync_industry(con)
    con.close()


def status() -> None:
    con = connect()
    for t in ("days", "prices", "inst", "valuation", "exrights", "capred", "revenue"):
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        rng = con.execute(f"SELECT MIN({'ym' if t == 'revenue' else 'date'}), "
                          f"MAX({'ym' if t == 'revenue' else 'date'}) FROM {t}").fetchone()
        print(f"{t:<10}{n:>10,} 筆  {rng[0]} ~ {rng[1]}")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["sync", "status"])
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default=None)
    a = ap.parse_args()
    if a.command == "sync":
        sync(a.start, a.end)
    else:
        status()
