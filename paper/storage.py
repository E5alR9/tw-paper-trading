"""帳本存檔與備份（2026-11-20）：電腦突然斷電、當機，帳本也不會壞、不會不見。

  atomic_write_json(path, obj)  先寫暫存檔、確實寫進硬碟（fsync）再換掉；斷電時只會留下舊的或新的，不會半個
  daily_backup()                每天把所有帳本複製一份到 paper/data/backups/日期/，留 KEEP_DAYS 天
  load_with_fallback(path)      帳本讀不出來（壞掉）時：壞的檔案改名留著，改讀最近一份備份

    python -m paper.storage backup             # 現在備份一次
    python -m paper.storage list               # 有哪些備份
    python -m paper.storage restore 日期 檔名   # 把某天的備份放回來（原本的檔案改名留著，不會刪）
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "paper", "data")
BACKUPS = os.path.join(DATA, "backups")
KEEP_DAYS = 30
LEDGERS = ("state.json", "rank_state.json", "news_state.json", "live_state.json", "live_wide_state.json",
           "crypto_state.json", "config.json")


def _stamped(path: str, tag: str) -> str:
    """live_state.json → live_state.<tag>.json（只換最後的副檔名）。"""
    root, ext = os.path.splitext(path)
    return f"{root}.{tag}{ext}"


def atomic_write_json(path: str, obj, indent=None) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"  # 暫存檔名帶程式編號：萬一兩個程式同時存，也不會寫進同一個暫存檔
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    for attempt in range(10):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())  # 確實寫進硬碟，不然斷電時換好的檔案可能是空的
            break
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.5)
    # Windows 上防毒或索引程式剛好開著檔案時 os.replace 會失敗，等一下再試
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            _clean_tmp(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.5)


def _clean_tmp(path: str) -> None:
    """斷電、被砍時留下的舊暫存檔（超過一小時的）清掉。"""
    now = time.time()
    for t in glob.glob(glob.escape(path) + ".*.tmp"):
        try:
            if now - os.path.getmtime(t) > 3600:
                os.remove(t)
        except OSError:
            pass


def _sources() -> list[str]:
    out = [os.path.join(DATA, n) for n in LEDGERS if n != "config.json"]
    out.append(os.path.join(ROOT, "paper", "config.json"))
    return [p for p in out if os.path.exists(p)]


def _valid(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            json.load(f)
        return True
    except (OSError, ValueError):
        return False


def daily_backup(now: datetime | None = None, force: bool = False) -> str | None:
    """今天還沒備份過的帳本就備份（逐檔判斷；force=True 全部再備一次）。回傳備份資料夾，這次沒備到任何檔案回 None。
    每個檔案先寫暫存檔、確實寫進硬碟再改名：備份到一半斷電，也只會少那一個、不會留下半個檔案。"""
    now = now or datetime.now()
    folder = os.path.join(BACKUPS, now.strftime("%Y-%m-%d"))
    os.makedirs(folder, exist_ok=True)
    done = 0
    for src in _sources():
        dst = os.path.join(folder, os.path.basename(src))
        if (not force and _valid(dst)) or not _valid(src):  # 今天已經有好的備份／原檔壞了（不要拿壞的蓋掉）
            continue
        with open(src, "rb") as f:
            data = f.read()
        tmp = f"{dst}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
        done += 1
    cutoff = (now - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for d in glob.glob(os.path.join(BACKUPS, "????-??-??")):
        if os.path.basename(d) < cutoff:
            shutil.rmtree(d, ignore_errors=True)
    return folder if done else None


def latest_backup(name: str) -> str | None:
    """最近一份「讀得出來」的備份（壞掉的備份跳過，往更早的找）。"""
    for d in sorted(glob.glob(os.path.join(BACKUPS, "????-??-??")), reverse=True):
        p = os.path.join(d, name)
        if _valid(p):
            return p
    return None


class LedgerCorrupt(Exception):
    """帳本壞掉、又沒有可用的備份：不能自己開一本新的（會把舊的成績整個洗掉），要人來看。"""


def load_with_fallback(path: str, log=print, notify=None):
    """讀帳本；讀不出來（斷電弄壞）就把壞檔改名留著、改用最近一份好的備份，並在紀錄寫清楚、通知一次。
    沒有好的備份：壞檔原地不動、丟 LedgerCorrupt（下次啟動也一樣會停在這裡，不會偷偷開新帳本）。
    檔案根本不存在時照常丟 FileNotFoundError（交給呼叫端決定要不要建新的）。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except ValueError as e:
        name = os.path.basename(path)
        official = os.path.dirname(os.path.abspath(path)) == os.path.abspath(DATA) or \
            os.path.abspath(path) == os.path.join(ROOT, "paper", "config.json")
        backup = latest_backup(name) if official else None  # 測試用的帳本（別的資料夾）不能拿正式備份來還原
        if not backup:
            msg = f"{name} 讀不出來（{e}），而且沒有可用的備份：先不跑，請看一下這個檔案"
            log("注意：" + msg)
            if notify:
                notify("帳本壞掉了", msg)
            raise LedgerCorrupt(msg) from e
        bad = _stamped(path, f"corrupt-{datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(path, bad)                         # 壞檔留一份（原檔先不動）
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(backup, "rb") as f:
            data = f.read()
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):                       # 最後一步才換掉：中途斷電，原路徑還是那個壞檔（下次再還原一次）
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.5)
        msg = (f"{name} 讀不出來（{e}），已改名成 {os.path.basename(bad)}，改用備份 {backup}"
               "（備份之後的交易要重跑或會遺失）")
        log("注意：" + msg)
        if notify:
            notify("帳本從備份還原", msg)
        with open(path, encoding="utf-8") as f:
            return json.load(f)


def main() -> int:
    a = sys.argv[1:]
    if a[:1] == ["backup"]:
        print(f"備份到 {daily_backup(force=True) or '（沒有檔案要備份）'}"); return 0
    if a[:1] == ["list"]:
        for d in sorted(glob.glob(os.path.join(BACKUPS, "????-??-??"))):
            print(os.path.basename(d), "、".join(sorted(os.listdir(d))))
        return 0
    if a[:1] == ["restore"] and len(a) == 3:
        src = os.path.join(BACKUPS, a[1], a[2])
        dst = os.path.join(ROOT, "paper", "config.json") if a[2] == "config.json" else os.path.join(DATA, a[2])
        if not os.path.exists(src):
            print(f"沒有 {src}"); return 1
        if os.path.exists(dst):
            os.replace(dst, _stamped(dst, f"before-restore-{datetime.now():%Y%m%d%H%M%S}"))
        shutil.copy2(src, dst)
        print(f"已把 {src} 放回 {dst}"); return 0
    print(__doc__); return 2


if __name__ == "__main__":
    sys.exit(main())
