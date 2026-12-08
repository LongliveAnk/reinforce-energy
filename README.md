# REINFORCE ENERGY���׸����ܼ������

A compact Windows desktop monitor for OKX public perpetual-swap market data. It uses public endpoints only; no trading API key or order functions are included.

## Run

1. Install Python 3.11 or newer.
2. Extract the complete project folder.
3. Double-click `����_REINFORCE_ENERGY.bat`. The launcher creates `.venv`, installs `requirements.txt`, and starts the app.
4. To build a Windows executable after verification, double-click `���ΪEXE.bat`.

Keep `main.py`, `engine.py`, `okx_worker.py`, `market_data.py`, and `requirements.txt` together. Do not launch a partial copy.

## Features

- Live BTC, ETH, and SOL USDT perpetual data from OKX public WebSocket channels.
- Best-level OFI from consecutive `books5` snapshots using the Cont�CKukanov�CStoikov event formula. OKX `books5` sampling is exchange-pushed and variable; it is not tick-by-tick trade reconstruction.
- Depth, OFI/depth, CVD, open interest, ATR, RVOL, experimental long/short energy scores, and configurable energy thresholds.
- Multi-timeframe trend badges: 15m, 4H, 1D, and 1W.
- Five-minute experimental-score history and a selectable live candlestick chart for 1m, 15m, 4H, 1D, and 1W.
- Volatility contraction uses current ATR(14) divided by the median ATR(14) over the preceding 60 candles. The panel displays heuristic up-break, down-break, and no-break estimates for the next 20 candles.
- Breakout estimates are an **uncalibrated experiment**, not measured probabilities or trading advice. They use only candle compression, volume expansion, and recent close direction. Historical candle and estimate records are saved for later validation.
- Always-on-top, opacity, drag-to-move, and Windows startup options.
- Reconnects automatically and displays `N/A` when real history or valid live data is unavailable.

## Model boundaries

Energy scores (0�C100), Fibonacci-style energy tiers, trend labels, and breakout estimates are experimental and have not been calibrated against out-of-sample outcomes. The breakout percentages are normalized heuristic weights, not statistically validated event frequencies. The application does not place orders.

OFI follows the best-quote event definition in Cont, Kukanov, and Stoikov, *The Price Impact of Order Book Events* (2014): https://arxiv.org/abs/1011.6402. The input is OKX's five-level order-book channel, sampled at the exchange's variable push frequency.

## Local data and tests

Raw messages, candles, derived metrics, trend labels, and confirmed-candle breakout estimates are written as JSONL under `%LOCALAPPDATA%/REINFORCE_ENERGY/data/`. This local data is excluded from the repository.

Run the unit suite from the project directory:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

No trading credentials are required. Keep local runtime data and virtual environments out of version control.
