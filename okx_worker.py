"""Public OKX WebSocket market data worker; no authenticated endpoints."""
from __future__ import annotations

from collections import deque

import asyncio
import json
import time
from PySide6.QtCore import QThread, Signal
import websockets

from dataclasses import asdict

from engine import MarketState, ModelConfig, breakout_estimate, trend_direction
from market_data import fetch_candles

WS_URL = "wss://ws.okx.com/ws/v5/public"
CANDLE_WS_URL = "wss://ws.okx.com/ws/v5/business"
class OkxWorker(QThread):
    metrics_ready = Signal(object)
    status = Signal(str)
    error = Signal(str)
    trend_ready = Signal(object)
    candle_status = Signal(str)
    candles_ready = Signal(object)

    def __init__(self, instrument: str, config: ModelConfig | None = None) -> None:
        super().__init__()
        self.instrument = instrument
        self.state = MarketState(instrument, config)
        self._stop_requested = False
        self.trend_candles = {frame: deque(maxlen=200) for frame in ("15m", "4H", "1D", "1W")}
        self.trend_values = {frame: None for frame in self.trend_candles}
        self._saved_breakouts: dict[str, int] = {}

    def stop(self) -> None:
        self._stop_requested = True

    def run(self) -> None:
        asyncio.run(self._run_loop())

    async def _run_loop(self) -> None:
        delay = 1.0
        candle_task = asyncio.create_task(self._run_candle_feed())
        while not self._stop_requested:
            try:
                self.status.emit("\u6b63\u5728\u8fde\u63a5 OKX \u516c\u5171\u884c\u60c5\u2026")
                async with websockets.connect(WS_URL, open_timeout=8, ping_interval=20, ping_timeout=20, close_timeout=1, max_size=4 * 1024 * 1024) as ws:
                    self.state.connected = True
                    self.status.emit("\u5df2\u8fde\u63a5 \xb7 \u7b49\u5f85\u76d8\u53e3\u5feb\u7167")
                    args = [
                        {"channel": "books5", "instId": self.instrument},
                        {"channel": "trades", "instId": self.instrument},
                        {"channel": "open-interest", "instId": self.instrument},
                    ]
                    request_channels = {}
                    for index, channel_arg in enumerate(args):
                        request_id = f"sub{index}"
                        request_channels[request_id] = channel_arg["channel"]
                        await ws.send(json.dumps({"id": request_id, "op": "subscribe", "args": [channel_arg]}))
                    received_any = False
                    last_snapshot = 0.0
                    while not self._stop_requested:
                        try:
                            message = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        except asyncio.TimeoutError:
                            now = time.time()
                            if now - last_snapshot >= 0.5:
                                self.metrics_ready.emit(self.state.snapshot(now))
                                last_snapshot = now
                            continue
                        if message == "pong":
                            continue
                        payload = json.loads(message)
                        if "event" in payload:
                            if payload["event"] == "error":
                                channel = payload.get("arg", {}).get("channel") or request_channels.get(str(payload.get("id")), "unknown")
                                detail = f"{channel} \u8ba2\u9605\u5931\u8d25 [{payload.get('code', 'unknown')}]: {payload.get('msg', 'unknown error')}"
                                self.state.raw("subscription_error", payload)
                                self.state.store.write("connection", self.instrument, {"ts": time.time(), "error": detail})
                                self.error.emit(detail)
                            elif payload["event"] == "subscribe":
                                channel = payload.get("arg", {}).get("channel", "channel")
                                self.status.emit(f"\u5df2\u8fde\u63a5 \xb7 {channel} \u8ba2\u9605\u786e\u8ba4")
                            continue
                        channel = payload.get("arg", {}).get("channel", "unknown")
                        self.state.raw(channel, payload)
                        if not received_any:
                            received_any = True
                            delay = 1.0
                        for data in payload.get("data", []):
                            try:
                                if channel == "books5":
                                    self.state.add_book(data)
                                elif channel == "trades":
                                    self.state.add_trade(data)
                                elif channel == "open-interest":
                                    self.state.add_oi(data)
                            except (KeyError, TypeError, ValueError, IndexError) as exc:
                                self.error.emit(f"\u5df2\u5ffd\u7565\u65e0\u6548\u884c\u60c5\u6570\u636e ({channel}): {exc}")
                        now = time.time()
                        if now - last_snapshot >= 0.5:
                            self.metrics_ready.emit(self.state.snapshot(now))
                            last_snapshot = now
            except Exception as exc:
                self.state.connected = False
                self.metrics_ready.emit(self.state.snapshot())
                if not self._stop_requested:
                    self.status.emit(f"\u8fde\u63a5\u4e2d\u65ad \xb7 {delay:.0f} \u79d2\u540e\u91cd\u8bd5")
                    self.error.emit(str(exc))
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30.0)
        candle_task.cancel()
        await asyncio.gather(candle_task, return_exceptions=True)
        self.state.connected = False
        self.metrics_ready.emit(self.state.snapshot())
        self.status.emit("\u5df2\u505c\u6b62")

    def _set_trend_candle(self, frame: str, row: list[str], emit: bool = True) -> None:
        candle = self.state._parse_candle_row(row)
        timestamp = candle["ts"]
        close = candle["close"]
        candles = self.trend_candles[frame]
        if candles and candles[-1]["ts"] == timestamp:
            candles[-1] = candle
        elif not candles or timestamp > candles[-1]["ts"]:
            candles.append(candle)
        else:
            return
        self.trend_values[frame] = trend_direction([item["close"] for item in candles])
        if emit:
            self.state.store.write("trends", self.instrument, {
                "received_ts": time.time(), "frame": frame, "candle_ts": timestamp / 1000,
                "close": close, "direction": self.trend_values[frame],
                "rule": "close_vs_ema20_ema50_and_ema20_slope_5",
            })
            self.trend_ready.emit(dict(self.trend_values))
            self._emit_candles()
        if candle.get("confirm") == 1 and self._saved_breakouts.get(frame) != int(timestamp):
            estimate = breakout_estimate(list(candles))
            if estimate is not None:
                self.state.store.write("breakout", self.instrument, {
                    "received_ts": time.time(), "frame": frame, "candle_ts": timestamp,
                    **asdict(estimate), "method": "uncalibrated_candle_heuristic_v1",
                })
                self._saved_breakouts[frame] = int(timestamp)

    def _candles_payload(self) -> dict[str, list[dict[str, float]]]:
        return {
            "1m": list(self.state.candles),
            **{frame: list(candles) for frame, candles in self.trend_candles.items()},
        }

    def _emit_candles(self) -> None:
        self.candles_ready.emit(self._candles_payload())

    async def _run_candle_feed(self) -> None:
        """Load real candles, stream them when available, and poll REST as fallback."""
        delay = 1.0
        frames = {"1m": "candle1m", "15m": "candle15m", "4H": "candle4H", "1D": "candle1D", "1W": "candle1W"}
        channel_to_frame = {channel: frame for frame, channel in frames.items()}
        while not self._stop_requested:
            loaded = {}
            failures = {}
            try:
                requested = list(frames)
                results = await asyncio.gather(
                    *(asyncio.to_thread(fetch_candles, self.instrument, frame) for frame in requested),
                    return_exceptions=True,
                )
                for frame, result in zip(requested, results):
                    if isinstance(result, Exception):
                        loaded[frame] = len(self.state.candles) if frame == "1m" else len(self.trend_candles[frame])
                        failures[frame] = str(result)
                        self.error.emit(f"K-line REST {frame} history failed: {result}")
                        if frame != "1m":
                            if not self.trend_candles[frame]:
                                self.trend_values[frame] = None
                        continue
                    if frame == "1m":
                        self.state.preload_candles(result)
                    else:
                        self.trend_candles[frame].clear()
                        for row in reversed(result):
                            try:
                                self._set_trend_candle(frame, row, emit=False)
                            except (KeyError, TypeError, ValueError, IndexError) as exc:
                                failures.setdefault(frame, str(exc))
                                self.error.emit(f"Ignored invalid {frame} candle: {exc}")
                    loaded[frame] = len(self.state.candles) if frame == "1m" else len(self.trend_candles[frame])
                self.trend_ready.emit(dict(self.trend_values))
                self._emit_candles()
                counts = " / ".join(f"{frame} {loaded.get(frame, 0)}" for frame in requested)
                summary = f"\u5df2\u52a0\u8f7dK\u7ebf (1m / 15m / 4H / 1D / 1W): {counts}"
                if failures:
                    summary += " \u00b7 " + " | ".join(f"{frame}: {reason[:90]}" for frame, reason in failures.items())
                self.candle_status.emit(summary)
                args = [{"channel": channel, "instId": self.instrument} for channel in frames.values()]
                async with websockets.connect(CANDLE_WS_URL, open_timeout=8, ping_interval=20, ping_timeout=20, close_timeout=1, max_size=4 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"op": "subscribe", "args": args}))
                    self.candle_status.emit(summary + " \u00b7 WebSocket \u5df2\u8ba2\u9605")
                    delay = 1.0
                    while not self._stop_requested:
                        try:
                            message = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if message == "pong":
                            continue
                        payload = json.loads(message)
                        if payload.get("event") == "error":
                            channel = payload.get("arg", {}).get("channel", "candle")
                            raise RuntimeError(f"{channel} [{payload.get('code', 'unknown')}]: {payload.get('msg', 'unknown error')}")
                        if payload.get("event") == "subscribe":
                            continue
                        channel = payload.get("arg", {}).get("channel", "")
                        frame = channel_to_frame.get(channel)
                        if frame is None:
                            continue
                        self.state.raw(channel, payload)
                        for row in payload.get("data", []):
                            try:
                                if frame == "1m":
                                    self.state.add_candle(row)
                                    candle = self.state._parse_candle_row(row)
                                    estimate = breakout_estimate(list(self.state.candles))
                                    if candle.get("confirm") == 1 and estimate is not None and self._saved_breakouts.get(frame) != int(candle["ts"]):
                                        self.state.store.write("breakout", self.instrument, {
                                            "received_ts": time.time(), "frame": frame, "candle_ts": candle["ts"],
                                            **asdict(estimate), "method": "uncalibrated_candle_heuristic_v1",
                                        })
                                        self._saved_breakouts[frame] = int(candle["ts"])
                                    self._emit_candles()
                                else:
                                    self._set_trend_candle(frame, row)
                            except (KeyError, TypeError, ValueError, IndexError) as exc:
                                self.error.emit(f"Ignored invalid {frame} candle: {exc}")
            except Exception as exc:
                if not self._stop_requested:
                    self.trend_ready.emit(dict(self.trend_values))
                    self.error.emit(f"K-line WebSocket failed; retrying with REST history: {exc}")
                    self.candle_status.emit(f"K-line WebSocket failed; REST fallback active: {exc}")
                    await asyncio.sleep(delay)
                    delay = min(max(delay * 2, 5.0), 30.0)
