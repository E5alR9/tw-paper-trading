"""排名選股的資料與因子：全部來自本機資料庫（data/warehouse.py），每個數字都只用「當時」看得到的資料。

    panel = load_panel("2019-01-01", "2026-10-31")
    scores = factor_scores(panel, "2024-05-31")     # 那天收盤後的股票池和各因子排名分數
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd

from data import warehouse as wh
from data.tw_sources import infer_split_ratio

COMMON_STOCK = re.compile(r"^[1-9][0-9]{3}$")  # 一般股票；00 開頭是 ETF，91 開頭是 TDR（另外排除）
UNIVERSE_SIZE = 150
PRICE_LIMIT = 0.11
OLD_LIMIT = (0.075, "2015-06-01")  # 2015-06-01 以前漲跌幅是 7%（研究 2011～2015 的舊資料時用）

FACTORS = {
    "momentum": "動能：過去 12 個月漲幅（扣掉最近 1 個月）",
    "reversal": "短期反轉：最近 1 個月跌比較多的",
    "low_vol": "低波動：最近 60 天漲跌比較穩",
    "value": "價值：本益比、股價淨值比低、殖利率高",
    "revenue": "月營收成長：最近 3 個月營收年增率",
    "flow": "法人籌碼：最近 20 天外資＋投信買超佔成交量",
    "foreign": "外資持股：外資持股比率比上個月底增加",
    "margin": "融資：融資餘額比上個月底減少（散戶退場）",
}


class Panel:
    """寬表（日期 × 股票）：原始價、還原價、成交金額、法人買賣超，加上估值、營收的長表。"""

    def __init__(self, start: str, end: str):
        con = wh.connect()
        try:
            px = pd.read_sql_query("SELECT * FROM prices WHERE date BETWEEN ? AND ?", con, params=(start, end))
            inst = pd.read_sql_query("SELECT * FROM inst WHERE date BETWEEN ? AND ?", con, params=(start, end))
            self.valuation = pd.read_sql_query("SELECT * FROM valuation WHERE date BETWEEN ? AND ?", con,
                                               params=(start, end))
            self.revenue = pd.read_sql_query("SELECT * FROM revenue", con)
            self.chips = pd.read_sql_query("SELECT * FROM chips WHERE date BETWEEN ? AND ?", con, params=(start, end))
            self.industry = dict(con.execute("SELECT symbol, code FROM industry").fetchall())
            ex = pd.read_sql_query("SELECT date, symbol, before, reference FROM exrights WHERE date BETWEEN ? AND ?",
                                   con, params=(start, end))
            cr = pd.read_sql_query("SELECT date, symbol, before, reference FROM capred WHERE date BETWEEN ? AND ?",
                                   con, params=(start, end))
        finally:
            con.close()
        self.open = px.pivot(index="date", columns="symbol", values="open").sort_index()
        self.close = px.pivot(index="date", columns="symbol", values="close").reindex(self.open.index)
        self.volume = px.pivot(index="date", columns="symbol", values="volume").reindex(self.open.index)
        self.value = px.pivot(index="date", columns="symbol", values="value").reindex(self.open.index)
        inst["net"] = inst["foreign_net"] + inst["trust_net"]
        self.inst = inst.pivot(index="date", columns="symbol", values="net").reindex(self.open.index)
        self.dates = list(self.open.index)
        self._check_gaps()
        self.adj_factor, self.anomalies = self._adjustment(pd.concat([ex, cr], ignore_index=True))
        self.adj_close = self.close * self.adj_factor
        self.adj_open = self.open * self.adj_factor
        # 單日報酬（還原價、收盤對收盤）；停牌的日子是 NaN。
        # 解釋不了的跳空照實算進報酬（價格真的這樣動了），只是那檔接下來 60 天不選進股票池
        prev = self.adj_close.ffill().shift(1)
        self.ret = self.adj_close / prev - 1

    def _check_gaps(self) -> None:
        """交易日中間有超過 20 天的空洞代表資料還沒補完，動能、上市天數都會算錯，直接報錯。"""
        d = pd.to_datetime(pd.Series(self.dates))
        gaps = d.diff().dt.days
        if len(d) > 1 and gaps.max() > 20:
            i = int(gaps.idxmax())
            raise ValueError(f"資料庫在 {self.dates[i - 1]} ~ {self.dates[i]} 之間有缺口，請先補完資料或調整 --start")

    def _adjustment(self, events: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
        """還原係數：除權息、減資用官方的 參考價 ÷ 前收；分割（官方表上沒有）用 infer_split_ratio 判斷。

        回傳 (係數寬表, 異常跳空的布林寬表)。第 d 天的係數 = d 之後所有事件係數的乘積。
        """
        close = self.close
        f = pd.DataFrame(1.0, index=close.index, columns=close.columns)
        for e in events.itertuples():
            if e.symbol not in f.columns or not e.before or not e.reference:
                continue
            col = close[e.symbol]
            later = col.index[(col.index >= e.date) & col.notna()]
            if len(later):  # 事件日沒有 K 棒（停牌、颱風順延）就套在下一根
                f.at[later[0], e.symbol] *= e.reference / e.before
        prev_close = close.ffill().shift(1)
        jump = close / (prev_close * f)
        limit = pd.Series(np.where(close.index < OLD_LIMIT[1], OLD_LIMIT[0], PRICE_LIMIT), index=close.index)
        bad = (jump - 1).abs().gt(limit, axis=0)
        # 上市前 5 天沒有漲跌幅限制
        listed_days = close.notna().cumsum()
        bad &= listed_days > 5
        # 分割、面額變更：「價格 × k」回到參考價漲跌停範圍內就當成一拆 k（當天本身也可能漲跌 10%）
        for d, s in zip(*np.nonzero(bad.values)):
            date, sym = bad.index[d], bad.columns[s]
            ratio = infer_split_ratio(prev_close.iat[d, s] * f.iat[d, s], self.open.iat[d, s], close.iat[d, s])
            if ratio:
                f.iat[d, s] /= ratio
                bad.iat[d, s] = False
        k = f[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
        return k, bad

    def last_trading_days_of_month(self) -> list[str]:
        s = pd.Series(self.dates, index=self.dates)
        return list(s.groupby(s.str[:7]).max())


def load_panel(start: str, end: str) -> Panel:
    return Panel(start, end)


def market_caps(panel: Panel, t: str, syms: list[str]) -> pd.Series:
    """t 收盤市值 = 收盤價 × 發行股數（t 以前最近一份月底外資持股表的發行股數）。"""
    cdates = panel.chips.loc[panel.chips["date"] <= t, "date"]
    if not len(cdates):
        return pd.Series(np.nan, index=syms)
    shares = panel.chips[panel.chips["date"] == cdates.max()].set_index("symbol")["shares"].reindex(syms)
    return panel.close.loc[t, syms] * shares


def _rank(s: pd.Series) -> pd.Series:
    """股票池內排名，換成 -0.5 ~ +0.5；缺資料給 0（中性）。"""
    return (s.rank(pct=True) - 0.5).fillna(0.0)


def universe(panel: Panel, t: str) -> list[str]:
    """t 收盤後的股票池：一般股票、上市滿 260 個交易日、最近 60 天沒有異常跳空、收盤 ≥ 10 元，
    取最近 60 天平均成交金額最大的 150 檔。用的都是當時的資料，包含後來下市的公司。"""
    i = panel.dates.index(t)
    if i < 260:
        return []
    window = slice(panel.dates[i - 59], t)
    cols = [c for c in panel.close.columns if COMMON_STOCK.match(c) and not c.startswith("91")]
    close_t = panel.close.loc[t, cols]
    hist = panel.close[cols].iloc[: i + 1].notna().sum()
    recent_bad = panel.anomalies.loc[window, cols].any()
    ok = close_t.notna() & (close_t >= 10) & (hist >= 260) & ~recent_bad
    avg_value = panel.value.loc[window, cols].mean()[ok]
    return list(avg_value.sort_values(ascending=False).index[:UNIVERSE_SIZE])


def factor_scores(panel: Panel, t: str) -> pd.DataFrame:
    """t 收盤後的股票池，各因子的排名分數（越大越好）和 composite（等權平均）。"""
    syms = universe(panel, t)
    if not syms:
        return pd.DataFrame()
    i = panel.dates.index(t)
    d = panel.dates
    ac = panel.adj_close[syms].iloc[: i + 1].ffill()  # 停牌那天沿用前一個收盤；只看到 t 為止
    raw = pd.DataFrame(index=syms)
    raw["momentum"] = ac.loc[d[i - 21]] / ac.loc[d[i - 252]] - 1
    raw["reversal"] = -(ac.loc[t] / ac.loc[d[i - 21]] - 1)
    raw["low_vol"] = -panel.ret.loc[d[i - 59]:t, syms].std()
    # 估值：t 當天以前最近一份月底本益比表（月底換股時就是 t 當天）
    vdates = panel.valuation.loc[panel.valuation["date"] <= t, "date"]
    vdate = vdates.max() if len(vdates) else None
    val = panel.valuation[panel.valuation["date"] == vdate].set_index("symbol").reindex(syms)
    ep = 1 / val["pe"].where(val["pe"] > 0)
    # 本益比表上有這家公司、但本益比空白 = 虧損，盈餘殖利率應該排最後，不能補成中間值
    ep[ep.isna() & val["pb"].notna()] = -1.0
    bp = 1 / val["pb"].where(val["pb"] > 0)
    raw["value"] = (_rank(ep) + _rank(bp) + _rank(val["yield"])) / 3
    # 營收：t 當天已經公布的最近 3 個月年增率平均（可用日 = 次月 11 日）
    rev = panel.revenue[(panel.revenue["available"] <= t) & panel.revenue["symbol"].isin(syms)]
    rev = rev.sort_values("ym").groupby("symbol").tail(3)
    raw["revenue"] = rev.groupby("symbol")["yoy"].mean().clip(-1, 3).reindex(syms)
    flow_window = slice(d[i - 19], t)
    raw["flow"] = panel.inst.loc[flow_window, syms].sum() / panel.volume.loc[flow_window, syms].sum()
    # 籌碼：t 以前最近兩份月底資料的變化
    cdates = sorted(panel.chips.loc[panel.chips["date"] <= t, "date"].unique())
    if len(cdates) >= 2:
        now = panel.chips[panel.chips["date"] == cdates[-1]].set_index("symbol").reindex(syms)
        prev = panel.chips[panel.chips["date"] == cdates[-2]].set_index("symbol").reindex(syms)
        raw["foreign"] = now["foreign_pct"] - prev["foreign_pct"]
        raw["margin"] = -(now["margin"] / prev["margin"].where(prev["margin"] > 0) - 1)
    else:
        raw["foreign"] = np.nan
        raw["margin"] = np.nan
    scores = raw.apply(_rank)
    scores["composite"] = scores[list(FACTORS)].mean(axis=1)
    return scores
