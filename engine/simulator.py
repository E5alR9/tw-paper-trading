import numpy as np
import pandas as pd

# 台股：手續費 0.1425%（最低 20 元），證交稅 0.3% 只在賣出時收
# 美股：多數券商零手續費，不收證交稅
FEES = {
    "TW": {"commission_rate": 0.001425, "commission_min": 20.0, "sell_tax_rate": 0.003},
    "US": {"commission_rate": 0.0, "commission_min": 0.0, "sell_tax_rate": 0.0},
}


def buy_fill(cash: float, price: float, market: str = "TW", slippage: float = 0.0) -> dict | None:
    """用 cash 在 price 買進最多的整數股。slippage 是成交價比報價差多少（0.001 = 0.1%）。

    回傳 {shares, price, fee, cost}，cost 是含手續費的總支出；一股都買不起回 None。
    回測和模擬盤共用，確保兩邊算法一樣。
    """
    fees = FEES.get(market.upper(), FEES["TW"])
    rate, min_fee = fees["commission_rate"], fees["commission_min"]
    px = price * (1 + slippage)
    shares = int(cash / (px * (1 + rate)))
    while shares > 0 and shares * px + max(shares * px * rate, min_fee) > cash:
        shares -= 1
    if shares <= 0:
        return None
    fee = max(shares * px * rate, min_fee)
    return {"shares": shares, "price": px, "fee": fee, "cost": shares * px + fee}


def sell_fill(shares: int, price: float, market: str = "TW", slippage: float = 0.0) -> dict:
    """賣出 shares 股。回傳 {price, fee, tax, net}，net 是扣掉手續費和證交稅後拿回的錢。"""
    fees = FEES.get(market.upper(), FEES["TW"])
    px = price * (1 - slippage)
    gross = shares * px
    fee = max(gross * fees["commission_rate"], fees["commission_min"])
    tax = gross * fees["sell_tax_rate"]
    return {"price": px, "fee": fee, "tax": tax, "net": gross - fee - tax}


def simulate(df: pd.DataFrame, initial_capital: float = 1_000_000,
             market: str = "TW", slippage: float = 0.0) -> dict:
    """Long-only backtest.

    signal[i] 是用第 i 根 K 棒收盤後才知道的資料算出來的，
    所以成交放在第 i+1 根的開盤價；最後一根的訊號沒有下一根可成交，就不交易。
    """
    open_ = df["open"].values.astype(float)
    close = df["close"].values.astype(float)
    signal = df["signal"].values
    n = len(close)

    position = 0
    capital = float(initial_capital)
    trades = 0
    equity_curve = np.zeros(n)

    for i in range(n):
        sig = signal[i - 1] if i > 0 else 0
        price = open_[i]
        if not np.isfinite(price) or price <= 0:
            price = close[i]

        if sig == 1 and position == 0:
            fill = buy_fill(capital, price, market, slippage)
            if fill:
                capital -= fill["cost"]
                position = fill["shares"]
                trades += 1
        elif sig == -1 and position > 0:
            capital += sell_fill(position, price, market, slippage)["net"]
            position = 0
            trades += 1

        equity_curve[i] = capital + position * close[i]

    if n == 0:
        return {"total_return": 0.0, "sharpe": 0.0, "max_drawdown": 0.0, "trades": 0,
                "final_equity": initial_capital, "equity_curve": []}

    total_return = (equity_curve[-1] - initial_capital) / initial_capital
    if n > 1:
        returns = np.diff(equity_curve) / equity_curve[:-1]
        std = np.std(returns)
        sharpe = float(np.sqrt(252) * np.mean(returns) / std) if std > 0 else 0.0
    else:
        sharpe = 0.0
    peak = np.maximum.accumulate(equity_curve)
    max_dd = float(((equity_curve - peak) / peak).min())

    return {
        "total_return": float(total_return),
        "sharpe": sharpe,
        "max_drawdown": max_dd,
        "trades": trades,
        "final_equity": float(equity_curve[-1]),
        "equity_curve": equity_curve.tolist(),
    }
