"""Pure calculations and JSONL persistence for REINFORCE ENERGY."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any

ENERGY_LEVELS = (1.000, 1.236, 1.382, 1.618, 2.000, 2.236, 2.618, 3.000, 3.618, 4.618)
DEFAULT_ENERGY_THRESHOLDS = (10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0)


def app_data_dir() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    path = root / "REINFORCE_ENERGY" / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


class JsonlStore:
    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or app_data_dir()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, kind: str, instrument: str, record: dict[str, Any]) -> None:
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = self.directory / f"{instrument}_{kind}_{day}.jsonl"
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self._lock, path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


@dataclass
class ModelConfig:
    ofi_weight: float = 0.45
    cvd_weight: float = 0.30
    depth_weight: float = 0.15
    oi_weight: float = 0.10
    energy_thresholds: list[float] = field(default_factory=lambda: list(DEFAULT_ENERGY_THRESHOLDS))
    normalization_cvd: float = 10.0

    def __post_init__(self) -> None:
        values = sorted(float(value) for value in self.energy_thresholds)
        if len(values) != len(ENERGY_LEVELS) - 1:
            values = list(DEFAULT_ENERGY_THRESHOLDS)
        values = [max(1.0, min(99.0, value)) for value in values]
        for index in range(1, len(values)):
            values[index] = max(values[index], values[index - 1] + 1.0)
        for index in range(len(values) - 2, -1, -1):
            values[index] = min(values[index], values[index + 1] - 1.0)
        self.energy_thresholds = values


@dataclass
class Metrics:
    timestamp: float
    instrument: str
    connected: bool
    valid: bool
    validity_reason: str
    price: float | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    best_bid_size: float | None = None
    best_ask_size: float | None = None
    ofi: float | None = None
    depth: float | None = None
    ofi_depth: float | None = None
    cvd: float | None = None
    oi: float | None = None
    atr: float | None = None
    rvol: float | None = None
    long_score: float | None = None
    short_score: float | None = None
    long_energy: float | None = None
    short_energy: float | None = None


def best_level_ofi(previous: dict[str, float] | None, current: dict[str, float]) -> float:
    """Cont-Kukanov-Stoikov best-quote OFI for consecutive snapshots.

    e = I(Pb >= Pb_prev) qb - I(Pb <= Pb_prev) qb_prev
        - I(Pa <= Pa_prev) qa + I(Pa >= Pa_prev) qa_prev
    """
    if previous is None:
        return 0.0
    pb, qb = previous["bid"], previous["bid_size"]
    pa, qa = previous["ask"], previous["ask_size"]
    nb, nqb = current["bid"], current["bid_size"]
    na, nqa = current["ask"], current["ask_size"]
    bid_flow = (nqb if nb >= pb else 0.0) - (qb if nb <= pb else 0.0)
    ask_flow = (nqa if na <= pa else 0.0) - (qa if na >= pa else 0.0)
    return bid_flow - ask_flow


def _safe_ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator > 0 and math.isfinite(denominator) else None


def direction_scores(
    ofi_depth: float | None,
    cvd: float | None,
    depth_imbalance: float | None,
    oi_change: float | None,
    config: ModelConfig,
) -> tuple[float | None, float | None, float | None, float | None]:
    """A transparent, uncalibrated, bounded 0-100 prototype score."""
    components: list[tuple[float, float]] = []
    if ofi_depth is not None and math.isfinite(ofi_depth):
        components.append((max(-1.0, min(1.0, ofi_depth)), config.ofi_weight))
    if cvd is not None and math.isfinite(cvd):
        components.append((max(-1.0, min(1.0, cvd / max(config.normalization_cvd, 1e-9))), config.cvd_weight))
    if depth_imbalance is not None and math.isfinite(depth_imbalance):
        components.append((max(-1.0, min(1.0, depth_imbalance)), config.depth_weight))
    if oi_change is not None and math.isfinite(oi_change):
        # OI is non-directional alone; only its recent expansion modestly amplifies directional flow.
        flow_sign = 0.0 if ofi_depth is None else math.copysign(1.0, ofi_depth) if ofi_depth else 0.0
        components.append((max(-1.0, min(1.0, oi_change * 100.0)) * flow_sign, config.oi_weight))
    if not components:
        return None, None, None, None
    weight = sum(max(0.0, w) for _, w in components)
    if weight <= 0:
        return None, None, None, None
    signal = sum(value * max(0.0, w) for value, w in components) / weight
    long_score = max(0.0, min(100.0, 50.0 + 50.0 * signal))
    short_score = 100.0 - long_score
    return long_score, short_score, energy_level(long_score, config), energy_level(short_score, config)


def energy_level(score: float, config: ModelConfig) -> float:
    index = sum(score >= threshold for threshold in config.energy_thresholds)
    return ENERGY_LEVELS[min(index, len(ENERGY_LEVELS) - 1)]


def trend_direction(closes: list[float], fast_period: int = 20, slow_period: int = 50, slope_lookback: int = 5) -> str | None:
    """Return an experimental nine-state trend label from genuine candle closes."""
    minimum = slow_period + slope_lookback
    if len(closes) < minimum:
        return None
    values = closes[-(slow_period + slope_lookback + 50):]
    if any(not math.isfinite(value) or value <= 0 for value in values):
        return None

    def ema_series(series: list[float], period: int) -> list[float]:
        alpha = 2.0 / (period + 1.0)
        result = [series[0]]
        for value in series[1:]:
            result.append(alpha * value + (1.0 - alpha) * result[-1])
        return result

    fast = ema_series(values, fast_period)
    slow = ema_series(values, slow_period)
    price = values[-1]
    fast_now = fast[-1]
    slow_now = slow[-1]
    fast_before = fast[-1 - slope_lookback]
    returns = [abs(values[i] / values[i - 1] - 1.0) for i in range(1, len(values))]
    noise = sum(returns[-slow_period:]) / min(len(returns), slow_period)
    if noise <= 1e-12:
        return "range"

    spread_strength = (fast_now - slow_now) / price / noise
    slope_strength = (fast_now - fast_before) / price / noise
    bullish = price > fast_now > slow_now and slope_strength > 0
    bearish = price < fast_now < slow_now and slope_strength < 0
    if bullish or bearish:
        strength = (abs(spread_strength) + abs(slope_strength)) / 2.0
        magnitude = "small" if strength < 1.5 else "medium" if strength < 3.5 else "large"
        return f"{magnitude}_{'bull' if bullish else 'bear'}"

    if abs(spread_strength) < 0.25 and abs(slope_strength) < 0.25:
        return "range"
    drift = 0.6 * slope_strength + 0.4 * spread_strength
    if abs(drift) < 0.35:
        return "range"
    return "chop_up" if drift > 0 else "chop_down"


def atr_from_candles(candles: list[dict[str, float]], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    ranges = [
        max(c["high"] - c["low"], abs(c["high"] - candles[i - 1]["close"]), abs(c["low"] - candles[i - 1]["close"]))
        for i, c in enumerate(candles) if i > 0
    ]
    if len(ranges) < period:
        return None
    value = sum(ranges[:period]) / period
    for current in ranges[period:]:
        value = ((period - 1) * value + current) / period
    return value


def rvol_from_candles(candles: list[dict[str, float]], period: int = 20) -> float | None:
    if len(candles) < period + 1:
        return None
    completed = candles[-(period + 1):-1]
    current = candles[-1]["volume"]
    mean = sum(c["volume"] for c in completed) / period
    return _safe_ratio(current, mean)


@dataclass(frozen=True)
class BreakoutEstimate:
    contraction_ratio: float
    contraction: str
    up_probability: float
    down_probability: float
    no_break_probability: float
    horizon_bars: int = 20


def breakout_estimate(
    candles: list[dict[str, float]], baseline: int = 60, period: int = 14,
    horizon_bars: int = 20,
) -> BreakoutEstimate | None:
    """Return an explicitly uncalibrated, candle-only breakout heuristic.

    Probabilities are normalized heuristic weights, not empirically calibrated
    event frequencies. A useful contraction comparison needs a full baseline.
    """
    if len(candles) < baseline + period + 1:
        return None
    if any(
        not math.isfinite(float(c.get(key, math.nan)))
        for c in candles[-(baseline + period + 1):]
        for key in ("high", "low", "close", "volume")
    ):
        return None

    recent = candles[-(baseline + period + 1):]
    true_ranges = []
    for index in range(1, len(recent)):
        candle, previous = recent[index], recent[index - 1]
        true_ranges.append(max(
            candle["high"] - candle["low"],
            abs(candle["high"] - previous["close"]),
            abs(candle["low"] - previous["close"]),
        ))
    atr_series = [
        sum(true_ranges[index - period:index]) / period
        for index in range(period, len(true_ranges) + 1)
    ]
    if len(atr_series) < baseline + 1:
        return None
    current_atr = atr_series[-1]
    prior_atrs = sorted(atr_series[-(baseline + 1):-1])
    median_atr = prior_atrs[len(prior_atrs) // 2]
    ratio = _safe_ratio(current_atr, median_atr)
    if ratio is None or ratio <= 0:
        return None

    label = "ǿ����" if ratio <= 0.65 else "������" if ratio <= 0.85 else "δ����"
    compression = max(0.0, min(1.0, (0.95 - ratio) / 0.50))
    previous_volumes = [c["volume"] for c in candles[-21:-1]]
    mean_volume = sum(previous_volumes) / len(previous_volumes) if previous_volumes else 0.0
    volume_ratio = _safe_ratio(candles[-1]["volume"], mean_volume) or 0.0
    volume_expansion = max(0.0, min(1.0, (volume_ratio - 1.0) / 2.0))

    breakout_probability = max(8.0, min(78.0, 12.0 + 52.0 * compression + 12.0 * volume_expansion))
    close = candles[-1]["close"]
    move = candles[-1]["close"] - candles[-6]["close"]
    directional_bias = math.tanh(move / max(current_atr * 2.0, 1e-12))
    up = breakout_probability * (0.5 + 0.25 * directional_bias)
    down = breakout_probability - up
    no_break = 100.0 - breakout_probability
    return BreakoutEstimate(
        contraction_ratio=ratio,
        contraction=label,
        up_probability=up,
        down_probability=down,
        no_break_probability=no_break,
        horizon_bars=horizon_bars,
    )


class MarketState:
    def __init__(self, instrument: str, config: ModelConfig | None = None) -> None:
        self.instrument = instrument
        self.config = config or ModelConfig()
        self.previous_book: dict[str, float] | None = None
        self.book_time = 0.0
        self.last_market_time = 0
        self.price: float | None = None
        self.bid: float | None = None
        self.ask: float | None = None
        self.bid_size: float | None = None
        self.ask_size: float | None = None
        self.oi: float | None = None
        self.previous_oi: float | None = None
        self.oi_time = 0.0
        self.cvd = 0.0
        self.cvd_events: deque[tuple[float, float]] = deque()
        self.ofi_events: deque[tuple[float, float]] = deque()
        self.candles: deque[dict[str, float]] = deque(maxlen=200)
        self.history: deque[Metrics] = deque(maxlen=300)
        self.connected = False
        self.store = JsonlStore()

    def add_book(self, data: dict[str, Any], received_at: float | None = None) -> None:
        bids = data.get("bids") or []
        asks = data.get("asks") or []
        if not bids or not asks:
            raise ValueError("empty book")
        bid = float(bids[0][0]); bid_size = float(bids[0][1])
        ask = float(asks[0][0]); ask_size = float(asks[0][1])
        ts = int(data["ts"])
        if bid <= 0 or ask <= 0 or bid >= ask or bid_size < 0 or ask_size < 0:
            raise ValueError("invalid or crossed book")
        if ts < self.last_market_time:
            raise ValueError("out-of-order book")
        current = {"bid": bid, "bid_size": bid_size, "ask": ask, "ask_size": ask_size}
        has_previous = self.previous_book is not None
        event_ofi = best_level_ofi(self.previous_book, current)
        now = received_at if received_at is not None else time.time()
        self.previous_book = current
        self.book_time = now
        self.last_market_time = ts
        self.bid, self.bid_size, self.ask, self.ask_size = bid, bid_size, ask, ask_size
        self.price = (bid + ask) / 2
        if has_previous:
            self.ofi_events.append((now, event_ofi))
        self._trim(now)

    def add_trade(self, data: dict[str, Any]) -> None:
        side = data.get("side")
        size = float(data.get("sz", 0))
        if side not in ("buy", "sell") or size < 0:
            raise ValueError("invalid trade")
        signed_size = size if side == "buy" else -size
        self.cvd += signed_size
        self.cvd_events.append((time.time(), signed_size))
        self.store.write("trades", self.instrument, {"received_ts": time.time(), "data": data})

    def add_oi(self, data: dict[str, Any]) -> None:
        value = float(data["oi"])
        if not math.isfinite(value) or value < 0:
            raise ValueError("invalid OI")
        self.previous_oi = self.oi
        self.oi = value
        self.oi_time = time.time()
        self.store.write("oi", self.instrument, {"received_ts": self.oi_time, "data": data})

    @staticmethod
    def _parse_candle_row(row: list[str]) -> dict[str, float]:
        if len(row) < 8:
            raise ValueError("incomplete candle")
        candle = {"ts": int(row[0]) / 1000, "open": float(row[1]), "high": float(row[2]), "low": float(row[3]), "close": float(row[4]), "volume": float(row[7]), "confirm": int(row[8]) if len(row) > 8 else 0}
        if candle["high"] < candle["low"] or min(candle["open"], candle["close"], candle["low"]) <= 0 or candle["volume"] < 0:
            raise ValueError("invalid candle")
        return candle

    def add_candle(self, row: list[str]) -> None:
        candle = self._parse_candle_row(row)
        if self.candles and self.candles[-1]["ts"] == candle["ts"]:
            self.candles[-1] = candle
        elif self.candles and self.candles[-1]["ts"] > candle["ts"]:
            return
        else:
            self.candles.append(candle)
        self.store.write("candles", self.instrument, {"received_ts": time.time(), "data": row})

    def preload_candles(self, rows: list[list[str]]) -> None:
        merged = {candle["ts"]: candle for candle in self.candles}
        known_timestamps = set(merged)
        for row in reversed(rows):
            candle = self._parse_candle_row(row)
            merged[candle["ts"]] = candle
            if candle["ts"] not in known_timestamps:
                self.store.write("candles", self.instrument, {"received_ts": time.time(), "source": "REST", "data": row})
        self.candles = deque(sorted(merged.values(), key=lambda candle: candle["ts"])[-200:], maxlen=200)

    def _trim(self, now: float) -> None:
        while self.ofi_events and self.ofi_events[0][0] < now - 1.0:
            self.ofi_events.popleft()
        while self.cvd_events and self.cvd_events[0][0] < now - 300.0:
            self.cvd_events.popleft()

    def snapshot(self, now: float | None = None) -> Metrics:
        now = now if now is not None else time.time()
        self._trim(now)
        valid = self.connected and self.bid is not None and now - self.book_time <= 3.0
        reason = "" if valid else ("δ����" if not self.connected else "�̿�ȱʧ���ѹ���")
        ofi = sum(value for _, value in self.ofi_events) if self.ofi_events else None
        depth = (self.bid_size + self.ask_size) if self.bid_size is not None and self.ask_size is not None else None
        ratio = _safe_ratio(ofi, depth) if ofi is not None and depth is not None else None
        oi_change = None
        if self.oi is not None and self.previous_oi is not None and self.previous_oi > 0 and now - self.oi_time <= 10:
            oi_change = (self.oi - self.previous_oi) / self.previous_oi
        cvd_5m = sum(value for _, value in self.cvd_events) if self.cvd_events else None
        depth_imbalance = _safe_ratio((self.bid_size - self.ask_size), depth) if self.bid_size is not None and self.ask_size is not None and depth is not None else None
        scores = direction_scores(ratio, cvd_5m if self.connected else None, depth_imbalance, oi_change, self.config) if valid else (None, None, None, None)
        item = Metrics(timestamp=now, instrument=self.instrument, connected=self.connected, valid=valid, validity_reason=reason,
                       price=self.price if valid else None, best_bid=self.bid if valid else None, best_ask=self.ask if valid else None,
                       best_bid_size=self.bid_size if valid else None, best_ask_size=self.ask_size if valid else None,
                       ofi=ofi if valid else None, depth=depth if valid else None, ofi_depth=ratio if valid else None,
                       cvd=cvd_5m if valid else None, oi=self.oi if self.oi_time and now - self.oi_time <= 10 else None,
                       atr=atr_from_candles(list(self.candles)), rvol=rvol_from_candles(list(self.candles)),
                       long_score=scores[0], short_score=scores[1], long_energy=scores[2], short_energy=scores[3])
        self.history.append(item)
        self.store.write("metrics", self.instrument, asdict(item))
        return item

    def raw(self, channel: str, message: dict[str, Any]) -> None:
        self.store.write("raw", self.instrument, {"received_ts": time.time(), "channel": channel, "message": message})
