"""Read-only public candle history fetches from the OKX API."""
from __future__ import annotations

import http.client
import json
import time
import urllib.parse
import urllib.request

REST_ENDPOINTS = (
    "https://www.okx.com/api/v5/market/candles",
    "https://www.okx.com/api/v5/market/history-candles",
)


def fetch_candles(instrument: str, bar: str = "1m", attempts: int = 3, retry_delay: float = 0.4) -> list[list[str]]:
    """Fetch newest candles; retry truncated responses before using history endpoint."""
    headers = {"User-Agent": "REINFORCE-ENERGY/0.1", "Accept": "application/json", "Connection": "close"}
    errors: list[str] = []
    for endpoint in REST_ENDPOINTS:
        query = urllib.parse.urlencode({"instId": instrument, "bar": bar, "limit": "100"})
        request = urllib.request.Request(f"{endpoint}?{query}", headers=headers)
        for attempt in range(1, max(1, attempts) + 1):
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("code") != "0":
                    errors.append(f"{endpoint.rsplit('/', 1)[-1]} code={payload.get('code')} msg={payload.get('msg')}")
                    break
                candles = payload.get("data") or []
                if candles:
                    return candles
                errors.append(f"{endpoint.rsplit('/', 1)[-1]} returned 0 bars for {bar}")
                break
            except (http.client.IncompleteRead, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                errors.append(f"{endpoint.rsplit('/', 1)[-1]} attempt {attempt}/{attempts}: {exc}")
                if attempt < max(1, attempts):
                    time.sleep(retry_delay * attempt)
    detail = " | ".join(errors[-4:])
    raise RuntimeError(detail or f"No {bar} candles returned")
