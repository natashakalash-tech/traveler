import os
import time
from typing import Dict, Iterable, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

API_URL = "https://api.exchangerate.host/live"
_BASE_CURRENCY = "USD"
_CACHE_TTL_SECONDS = 60
_RATES_CACHE: dict[tuple[str, str], tuple[float, Dict[str, float]]] = {}


class ExchangeAPIError(Exception):
    """Raised when exchange API returns an error or invalid payload."""


def set_base_currency(currency_code: str) -> str:
    """Set default base currency for module operations."""
    global _BASE_CURRENCY
    normalized = _normalize_currency(currency_code)
    _BASE_CURRENCY = normalized
    return _BASE_CURRENCY


def get_base_currency() -> str:
    """Return current default base currency."""
    return _BASE_CURRENCY


def fetch_rates(
    base_currency: Optional[str] = None,
    symbols: Optional[Iterable[str]] = None,
    timeout: int = 15,
) -> Dict[str, float]:
    """
    Fetch exchange rates from exchangerate.host.

    Returns a dictionary like {"EUR": 0.92, "RUB": 90.12, ...} where values are
    rates relative to selected base currency.
    """
    access_key = os.getenv("API_KEY")
    if not access_key:
        raise ExchangeAPIError("API_KEY is missing in environment variables.")

    base = _normalize_currency(base_currency) if base_currency else _BASE_CURRENCY
    symbols_key = ""
    if symbols:
        symbols_key = ",".join(sorted(_normalize_currency(code) for code in symbols))

    cache_key = (base, symbols_key)
    now = time.time()
    cached = _RATES_CACHE.get(cache_key)
    if cached and now - cached[0] < _CACHE_TTL_SECONDS:
        return dict(cached[1])

    params = {
        "access_key": access_key,
        "source": base,
    }
    if symbols:
        selected = symbols_key
        # Different response formats use either "symbols" or "currencies".
        params["symbols"] = selected
        params["currencies"] = selected

    try:
        response = requests.get(API_URL, params=params, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ExchangeAPIError(f"HTTP request failed: {exc}") from exc

    payload = response.json()
    if payload.get("success") is False:
        error_info = payload.get("error", {})
        code = error_info.get("code", "unknown")
        info = error_info.get("info", "Unknown API error")
        raise ExchangeAPIError(f"API error [{code}]: {info}")

    # Some providers return {"rates": {...}} and others return {"quotes": {"USDEUR": ...}}
    if "rates" in payload and isinstance(payload["rates"], dict):
        normalized_rates = _normalize_rates_dict(payload["rates"])
        _RATES_CACHE[cache_key] = (now, dict(normalized_rates))
        return normalized_rates

    if "quotes" in payload and isinstance(payload["quotes"], dict):
        source = payload.get("source", base)
        normalized_rates = _quotes_to_rates(payload["quotes"], source)
        _RATES_CACHE[cache_key] = (now, dict(normalized_rates))
        return normalized_rates

    raise ExchangeAPIError("Unsupported API response format: no rates/quotes found.")


def list_currencies(base_currency: Optional[str] = None) -> list[str]:
    """Return sorted currency codes available for selected base currency."""
    rates = fetch_rates(base_currency=base_currency)
    currencies = set(rates.keys())
    currencies.add(_normalize_currency(base_currency) if base_currency else _BASE_CURRENCY)
    return sorted(currencies)


def get_rates_to_base(base_currency: Optional[str] = None) -> Dict[str, float]:
    """Get all rates relative to selected base currency."""
    return fetch_rates(base_currency=base_currency)


def convert_amount(
    amount: float,
    from_currency: str,
    to_currency: str,
    base_currency: Optional[str] = None,
) -> float:
    """Convert amount between currencies using latest rates."""
    if amount < 0:
        raise ValueError("Amount cannot be negative.")

    from_code = _normalize_currency(from_currency)
    to_code = _normalize_currency(to_currency)
    base = _normalize_currency(base_currency) if base_currency else _BASE_CURRENCY

    if from_code == to_code:
        return float(amount)

    rates = fetch_rates(base_currency=base)
    rates_with_base = {**rates, base: 1.0}

    if from_code not in rates_with_base:
        raise ExchangeAPIError(f"Unknown source currency: {from_code}")
    if to_code not in rates_with_base:
        raise ExchangeAPIError(f"Unknown target currency: {to_code}")

    # Convert via base: amount_in_base = amount / rate(from->base), then * rate(base->to)
    amount_in_base = amount / rates_with_base[from_code]
    converted = amount_in_base * rates_with_base[to_code]
    return round(converted, 6)


def _normalize_currency(code: str) -> str:
    if not code or not isinstance(code, str):
        raise ValueError("Currency code must be a non-empty string.")
    return code.strip().upper()


def _normalize_rates_dict(rates: Dict[str, float]) -> Dict[str, float]:
    normalized: Dict[str, float] = {}
    for code, value in rates.items():
        try:
            normalized[_normalize_currency(code)] = float(value)
        except (TypeError, ValueError):
            continue
    return normalized


def _quotes_to_rates(quotes: Dict[str, float], source: str) -> Dict[str, float]:
    source_code = _normalize_currency(source)
    normalized: Dict[str, float] = {}
    for pair, value in quotes.items():
        if not isinstance(pair, str) or len(pair) < 6:
            continue
        from_code = pair[:3].upper()
        to_code = pair[-3:].upper()
        if from_code != source_code:
            continue
        try:
            normalized[to_code] = float(value)
        except (TypeError, ValueError):
            continue
    return normalized
