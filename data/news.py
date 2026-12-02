"""公開資訊觀測站「重大訊息」：抓下來存進 warehouse/news.db，讓 Claude 判斷利多／利空，判斷結果給新聞版帳本用。

每個交易日 17:45 的 Claude 檢查任務會依序跑：
    python -m data.news fetch                 # 抓最近幾天的上市公司重大訊息，相關股票連內文一起抓
    python -m data.news pending               # 列出還沒判斷的相關訊息（JSON），Claude 逐則判斷
    python -m data.news save 判斷.json         # 檢查格式後存成 paper/data/news/judgments/時間.json（每次一個新檔）

抓取：最近 FETCH_BACK 天裡還沒在 17:30 以後抓過的頁面都會補抓，關機幾天也接得上。
Claude 交給 save 的檔案（放 paper/data/news/inbox/，不要放進 judgments/）：[{"id": "...", "verdict": "利多|中性|利空", "reason": "一句話理由"}, ...]
存下來的判斷檔：{"judged_at": "YYYY-MM-DD HH:MM:SS", "items": [{id, symbol, date, time, subject, verdict, reason}]}
judged_at 由程式蓋上當下的台北時間；帳本只採用「判斷時間早於那天開盤」的判斷，不會偷看。
「相關股票」= 新聞版帳本目前持有和最近一次換股名單裡的股票（還沒換過股時用排名選股的股票池）。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import html
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "warehouse", "news.db")
JUDGMENT_DIR = os.path.join(ROOT, "paper", "data", "news", "judgments")
NEWS_STATE = os.path.join(ROOT, "paper", "data", "news_state.json")
RANK_STATE = os.path.join(ROOT, "paper", "data", "rank_state.json")
API = "https://mops.twse.com.tw/mops/api/"
HEADERS = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
MIN_INTERVAL = 2.0
VERDICTS = ("利多", "中性", "利空")
FETCH_BACK = 14       # 電腦關機或抓取失敗時，最多往回補幾天的訊息頁
PENDING_DAYS = 14     # 這麼多天內還沒判斷的都拿出來判（判得晚只是晚生效，不會偷看）
DETAIL_CHARS = 800    # 給 Claude 看的內文長度上限

SCHEMA = """
CREATE TABLE IF NOT EXISTS announcements (id TEXT PRIMARY KEY, date TEXT, time TEXT, symbol TEXT, name TEXT,
    subject TEXT, api TEXT, params TEXT, clause TEXT, detail TEXT, fetched_at TEXT);
CREATE INDEX IF NOT EXISTS ann_date ON announcements (date);
CREATE TABLE IF NOT EXISTS pages (day TEXT PRIMARY KEY, fetched_at TEXT);
"""


class FetchError(Exception):
    pass


def taipei_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def connect(path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.executescript(SCHEMA)
    return con


_last_request = 0.0


def _post(api: str, payload: dict) -> dict | None:
    """回傳 result；查無資料回傳 None。"""
    global _last_request
    last_err = None
    for attempt in range(3):
        wait = MIN_INTERVAL - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.time()
        try:
            r = requests.post(API + api, json=payload, headers=HEADERS, timeout=40)
            if r.status_code == 200:
                j = r.json()
                if j.get("code") == 200:
                    return j.get("result")
                if j.get("code") == 406 or "查無" in str(j.get("message")):  # 那天沒有資料（實測回 406 查無相符資料）
                    return None
                last_err = f"{j.get('code')} {j.get('message')}"
            else:
                last_err = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last_err = str(e)
        time.sleep(10 * (attempt + 1))
    raise FetchError(f"公開資訊觀測站 {api} {payload} 失敗：{last_err}")


def _ad(roc: str) -> str:
    """115/10/30 → 2026-10-30"""
    y, m, d = roc.split("/")
    return f"{int(y) + 1911}-{int(m):02d}-{int(d):02d}"


def _hms(t: str) -> str:
    return t if ":" in t else f"{int(t):06d}"[:2] + ":" + f"{int(t):06d}"[2:4] + ":" + f"{int(t):06d}"[4:]


def parse_list(result: dict | None) -> list[dict]:
    """t05st02 的一頁 → 上市公司（marketKind = sii）的訊息清單。"""
    rows = []
    for r in (result or {}).get("data") or []:
        try:
            date, tm, code, name, subject, link = r[:6]
            p = link.get("parameters") or {}
            row = {"date": _ad(date), "time": _hms(tm), "symbol": str(code).strip(), "name": str(name).strip(),
                   "subject": " ".join(html.unescape(str(subject)).split()), "api": link.get("apiName"),
                   "params": json.dumps(p, ensure_ascii=False)}
        except (ValueError, TypeError, AttributeError):
            continue  # 格式看不懂的那一列略過，不要讓整頁失敗
        if p.get("marketKind") != "sii":
            continue
        if p.get("enterDate") and p.get("serialNumber") is not None:
            row["id"] = f"{row['symbol']}-{p['enterDate']}-{p['serialNumber']}"
        else:  # 沒有官方序號時用時間加主旨，避免同公司多則訊息被當成同一則
            row["id"] = f"{row['symbol']}-{row['date']}-{row['time']}-{hashlib.md5(row['subject'].encode()).hexdigest()[:8]}"
        rows.append(row)
    return rows


def fetch_day(day: datetime) -> list[dict]:
    """那一天的重大訊息頁（官方：包含前一天 17:30 以後的訊息）。"""
    return parse_list(_post("t05st02", {"year": str(day.year - 1911), "month": f"{day.month:02d}",
                                        "day": f"{day.day:02d}"}))


def fetch_detail(api: str, params: dict) -> tuple[str, str] | None:
    """(符合條款, 說明)。"""
    res = _post(api, params)
    data = (res or {}).get("data") or []
    if not data:
        return None
    row = data[0]
    if api == "t05st02_detail" and len(row) >= 10:  # 序號、日期、時間、發言人、職稱、電話、主旨、條款、事實發生日、說明
        return html.unescape(str(row[7])), html.unescape(str(row[9]))
    return "", html.unescape("\n".join(str(c) for c in row))  # 其他格式（例如 DR）欄位不同：整列給 Claude 看


def relevant_symbols(log=print) -> set[str]:
    def from_state(path: str, prefix: str) -> set[str]:
        if not os.path.exists(path):
            return set()
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        out = set()
        for name, acc in st.get("accounts", {}).items():
            if name.startswith(prefix):
                out |= set(acc.get("holdings", {}))
                if acc.get("rebalances"):
                    out |= set(acc["rebalances"][-1]["targets"])
        return out
    # 目前持有＋上次換股名單＋「現在的」股票池：下個月換股會從現在的股票池選，月底前的利空也要先判到
    syms = from_state(NEWS_STATE, "Enh_") or from_state(RANK_STATE, "Enh_")
    from data import warehouse as wh
    from strategies.ranking.factors import Panel, universe
    try:
        con = wh.connect()
        try:
            last = con.execute("SELECT max(date) FROM prices").fetchone()[0]
        finally:
            con.close()
        # 股票池要求上市滿 260 個交易日，所以往前抓的跟 rank_targets 一樣多
        start = (datetime.strptime(last, "%Y-%m-%d") - timedelta(days=550)).strftime("%Y-%m-%d")
        return syms | set(universe(Panel(start, last), last))
    except Exception as e:  # 資料庫有缺口、記憶體不足之類：至少持股和換股名單照判，不要整個停掉
        log(f"注意：算不出股票池（{type(e).__name__}: {e}），這次只看持股和上次換股名單")
        return syms


def pages_to_fetch(con: sqlite3.Connection, now: datetime) -> list[datetime]:
    """要抓的訊息頁：FETCH_BACK 天內還沒「抓完整」的日子＋今天。
    某天的頁面包含到那天 17:30 的訊息，所以 17:30 以後抓過才算完整；沒抓成功的下次會再試。"""
    done = {d for d, at in con.execute("SELECT day, fetched_at FROM pages") if at >= f"{d} 17:30:00"}
    days = []
    for k in range(FETCH_BACK, -1, -1):
        day = now - timedelta(days=k)
        if day.strftime("%Y-%m-%d") not in done or k == 0:
            days.append(day)
    return days


def cmd_fetch(log=print) -> int:
    con = connect()
    try:
        today = taipei_now()
        stamp = today.strftime("%Y-%m-%d %H:%M:%S")
        new, failed = 0, []
        latest = con.execute("SELECT max(day) FROM pages").fetchone()[0]
        oldest = (today - timedelta(days=FETCH_BACK)).strftime("%Y-%m-%d")
        if latest and latest < oldest:
            log(f"注意：上次抓到 {latest}，超過 {FETCH_BACK} 天沒抓，{oldest} 以前的訊息不會補，那段期間的利空帳本不知道")
        for day in reversed(pages_to_fetch(con, today)):  # 新的先抓：MOPS 出問題時至少今天的有
            try:
                rows = fetch_day(day)
            except FetchError as e:
                failed.append(day.strftime("%m/%d"))
                log(f"重大訊息 {day:%Y-%m-%d} 抓不到，下次再試：{e}")
                continue
            for row in rows:
                cur = con.execute("INSERT OR IGNORE INTO announcements (id, date, time, symbol, name, subject, api, params,"
                                  " fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                  (row["id"], row["date"], row["time"], row["symbol"], row["name"], row["subject"],
                                   row["api"], row["params"], stamp))
                new += cur.rowcount
            con.execute("INSERT OR REPLACE INTO pages VALUES (?, ?)", (day.strftime("%Y-%m-%d"), stamp))
            con.commit()
        syms = relevant_symbols(log=log)
        since = (today - timedelta(days=PENDING_DAYS)).strftime("%Y-%m-%d")
        need = [r for r in con.execute("SELECT id, symbol, api, params FROM announcements "
                                       "WHERE detail IS NULL AND date >= ?", (since,)) if r[1] in syms]
        for ann_id, _, api, params in need:
            try:
                got = fetch_detail(api, json.loads(params))
            except FetchError as e:
                log(f"內文抓不到（{ann_id}），之後再試：{e}")
                continue
            clause, detail = got or ("", "（查無內文）")
            con.execute("UPDATE announcements SET clause=?, detail=? WHERE id=?", (clause, detail, ann_id))
            con.commit()
        log(f"重大訊息：新增 {new} 則，補內文 {len(need)} 則，相關股票 {len(syms)} 檔"
            + (f"；這幾天的頁面抓不到：{'、'.join(failed)}" if failed else ""))
        return 1 if failed else 0
    finally:
        con.close()


def load_judgments(directory: str = JUDGMENT_DIR, log=print) -> dict[str, dict]:
    """id → 判斷（含 judged_at）。同一則判過兩次以最早的為準。"""
    out: dict[str, dict] = {}
    for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
        # 判斷檔只由 save() 原子寫入；萬一有人放了格式不對的檔案，略過並提醒，不要讓帳本和 save 一起停擺
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            stamp = doc["judged_at"]
            datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")  # 時間靠字串比大小，格式不對會默默算錯生效日
            items =[it for it in doc["items"] if isinstance(it, dict) and it.get("verdict") in VERDICTS
                     and it.get("id") and it.get("symbol")]
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"注意：判斷檔 {os.path.basename(path)} 格式不對，略過（{type(e).__name__}）")
            continue
        for it in items:
            prev = out.get(it["id"])
            if prev is None or stamp < prev["judged_at"]:
                out[it["id"]] = {**it, "judged_at": stamp}
    return out


def blocked_on(judgments: dict[str, dict], day: str, block_days: int) -> dict[str, list[str]]:
    """day 開盤時要避開的股票 → 造成的訊息 id：判斷時間在 day 09:00 以前、block_days 個日曆天以內的利空。"""
    open_at = f"{day} 09:00:00"
    since = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=block_days)).strftime("%Y-%m-%d 09:00:00")
    out: dict[str, list[str]] = {}
    for ann_id, j in sorted(judgments.items()):
        if j["verdict"] == "利空" and since <= j["judged_at"] < open_at:
            out.setdefault(j["symbol"], []).append(ann_id)
    return out


def pending(con: sqlite3.Connection, syms: set[str], judged: dict, now: datetime, start: str = "") -> list[dict]:
    """start = 新聞版帳本起始日：更早的訊息跟帳本無關，不用判。
    內文還沒抓到的先不列（只看主旨判了就定案改不掉），下次 fetch 補到內文再判。"""
    since = max((now - timedelta(days=PENDING_DAYS)).strftime("%Y-%m-%d"), start)
    out = []
    for ann_id, d, t, s, name, subject, clause, detail in con.execute(
            "SELECT id, date, time, symbol, name, subject, clause, detail FROM announcements "
            "WHERE date >= ? AND detail IS NOT NULL ORDER BY date, time", (since,)):
        if s in syms and ann_id not in judged:
            out.append({"id": ann_id, "symbol": s, "name": name, "date": d, "time": t,
                        "subject": html.unescape(subject), "clause": html.unescape(clause or ""),
                        "detail": html.unescape(detail)[:DETAIL_CHARS]})
    return out


def cmd_pending() -> int:
    start = ""
    if os.path.exists(NEWS_STATE):
        with open(NEWS_STATE, encoding="utf-8") as f:
            start = json.load(f)["start_date"]
    con = connect()
    try:
        warn = lambda m: print(m, file=sys.stderr)  # noqa: E731  stdout 只放 JSON
        items = pending(con, relevant_symbols(log=warn), load_judgments(log=warn), taipei_now(), start)
    finally:
        con.close()
    print(json.dumps(items, ensure_ascii=False, indent=1))
    return 0


def save(answers: list, con: sqlite3.Connection, now: datetime, directory: str = JUDGMENT_DIR) -> str | None:
    """檢查 Claude 的判斷、蓋上判斷時間，存成新檔；回傳檔案路徑（全部都判過了就回傳 None）。
    格式不對整批不收（丟 ValueError）；已經判過的（例如兩個任務撞在一起）略過，不影響其他則。"""
    if not isinstance(answers, list) or not answers:
        raise ValueError("要是一個非空的清單：[{id, verdict, reason}, ...]")
    judged = load_judgments(directory)
    items, seen = [], set()
    for a in answers:
        if not isinstance(a, dict) or not {"id", "verdict", "reason"} <= set(a):
            raise ValueError(f"每一項都要有 id、verdict、reason：{a}")
        if a["verdict"] not in VERDICTS:
            raise ValueError(f"verdict 只能是 {'、'.join(VERDICTS)}：{a}")
        row = con.execute("SELECT symbol, date, time, subject FROM announcements WHERE id=?", (a["id"],)).fetchone()
        if not row:
            raise ValueError(f"資料庫裡沒有這則訊息：{a['id']}")
        if a["id"] in seen or a["id"] in judged:
            continue
        seen.add(a["id"])
        items.append({"id": a["id"], "symbol": row[0], "date": row[1], "time": row[2], "subject": row[3],
                      "verdict": a["verdict"], "reason": str(a["reason"]).strip()[:200]})
    if not items:
        return None
    os.makedirs(directory, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    path = os.path.join(directory, now.strftime("%Y-%m-%d_%H%M%S") + ".json")
    if os.path.exists(path):
        raise ValueError(f"{path} 已經存在（同一秒存了兩次），判斷檔沒問題，等一秒原封不動再存一次")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"judged_at": stamp, "items": items}, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    return path


def cmd_save(file: str) -> int:
    with open(file, encoding="utf-8") as f:
        answers = json.load(f)
    con = connect()
    try:
        path = save(answers, con, taipei_now())
    except ValueError as e:
        print(f"沒有存：{e}")
        return 1
    finally:
        con.close()
    if path is None:
        print("這些訊息都已經判斷過了，沒有新的要存")
        return 0
    with open(path, encoding="utf-8") as f:
        items = json.load(f)["items"]
    n = {v: sum(1 for it in items if it["verdict"] == v) for v in VERDICTS}
    print(f"已存 {path}：利多 {n['利多']}、中性 {n['中性']}、利空 {n['利空']}")
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["fetch", "pending", "save"])
    parser.add_argument("file", nargs="?", help="save 用：Claude 的判斷 JSON 檔")
    args = parser.parse_args()
    if args.command == "fetch":
        return cmd_fetch()
    if args.command == "pending":
        return cmd_pending()
    if not args.file:
        parser.error("save 要給判斷檔的路徑")
    return cmd_save(args.file)


if __name__ == "__main__":
    sys.exit(main())
